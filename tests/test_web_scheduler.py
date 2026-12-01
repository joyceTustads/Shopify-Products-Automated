"""The daily schedule on FakeGateway: approve mode only saves reports; automatic mode applies right after
the dry run, never past the daily limit; no overlapping runs; jobs follow the stores' settings."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func, select

from shopify_audit.web.approve import approval_problem
from shopify_audit.web.models import Activation, AuditLog, Run, Store
from shopify_audit.web.runner import JobRunner
from shopify_audit.web.scheduler import DailyScheduler, job_id
from shopify_audit.web.store_pages import latest_dry_run
from tests.web_support import ADMIN, add_store, csrf, login

DAY1 = datetime(2026, 11, 30, 5, 30, tzinfo=UTC)  # 06:30 in Oslo


@pytest.fixture
def sched(web_app) -> DailyScheduler:
    web_app.state.runner.clock = lambda: DAY1
    return web_app.state.scheduler


def runs(web_db, store_id=None) -> list[Run]:
    with web_db() as s:
        q = select(Run).order_by(Run.id)
        if store_id:
            q = q.where(Run.store_id == store_id)
        return s.scalars(q).all()


def activations(web_db) -> int:
    with web_db() as s:
        return s.scalar(select(func.count(Activation.id)))


def writes(fixture_stores, slug="demo"):
    gw = fixture_stores.gateways.get(slug)
    return gw.writes if gw else []


def set_store(web_db, store_id, **values):
    with web_db() as s:
        st = s.get(Store, store_id)
        for k, v in values.items():
            setattr(st, k, v)
        s.commit()


def actions(web_db) -> list[str]:
    with web_db() as s:
        return [a.action for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]


# ------------------------------------------------------------------------------------------- jobs

def test_one_job_per_enabled_store_at_its_time(web_db, sched):
    a = add_store(web_db, "a", run_time="06:30", timezone="Europe/Oslo")
    b = add_store(web_db, "b", run_time="23:05", timezone="America/New_York")
    c = add_store(web_db, "c", enabled=False)
    sched.sync()
    jobs = {j.id: j for j in sched.scheduler.get_jobs()}
    assert set(jobs) == {job_id(a), job_id(b)} and job_id(c) not in jobs
    fields = {f.name: str(f) for f in jobs[job_id(b)].trigger.fields}
    assert fields["hour"] == "23" and fields["minute"] == "5"
    assert str(jobs[job_id(b)].trigger.timezone) == "America/New_York"
    nxt = sched.next_runs(now=datetime(2026, 11, 30, 9, 0, tzinfo=UTC))
    assert nxt[a] == datetime(2026, 12, 1, 5, 30, tzinfo=UTC)   # 06:30 Oslo tomorrow
    assert nxt[b] == datetime(2026, 12, 1, 4, 5, tzinfo=UTC)    # 23:05 New York tonight


def test_web_changes_resync_the_schedule(client, google, web_db, sched):
    login(client, google)
    sid = add_store(web_db)
    sched.sync()
    data = {"csrf_token": csrf(client, "/stores/demo/edit"), "name": "Demo", "shop_domain": "demo.myshopify.com",
            "vendor_name": "Example Store", "api_version": "2026-10", "iq_good_min_side": "800",
            "iq_good_min_sharpness": "100", "iq_very_low_min_side": "300", "iq_very_low_sharpness": "15",
            "iq_very_low_contrast": "8", "brand_detector": "stub", "bd_logo_branded_score": "0.6",
            "bd_logo_unclear_score": "0.3", "daily_activation_limit": "10", "run_time": "21:15",
            "timezone": "Europe/Oslo"}
    r = client.post("/stores/demo/edit", data=data)
    assert r.status_code == 200, r.text[r.text.find("errors"):][:600]
    fields = {f.name: str(f) for f in sched.scheduler.get_job(job_id(sid)).trigger.fields}
    assert (fields["hour"], fields["minute"]) == ("21", "15")
    sched.sync()
    sched.sync()
    assert [j.id for j in sched.scheduler.get_jobs()] == [job_id(sid)]  # never duplicated
    assert "next on" in client.get("/stores/demo").text
    client.post("/stores/demo/enabled", data={"csrf_token": csrf(client, "/stores/demo"), "enabled": "0"})
    assert sched.scheduler.get_job(job_id(sid)) is None


# --------------------------------------------------------------------------------------- approve mode

def test_approve_mode_only_saves_the_report(web_db, sched, fixture_stores, web_app):
    sid = add_store(web_db)
    for _ in range(3):
        ids = sched.run_store(sid)
        assert len(ids) == 1
    rs = runs(web_db)
    assert [(r.kind, r.trigger, r.status) for r in rs] == [("dry_run", "schedule", "succeeded")] * 3
    assert writes(fixture_stores) == [] and activations(web_db) == 0
    assert actions(web_db).count("scheduled_dry_run") == 3
    with web_db() as s:
        store = s.get(Store, sid)
        latest = latest_dry_run(s, sid)
        assert approval_problem(s, web_app.state.runner, latest, store) is None  # waiting for a person
        assert store.running_run_id is None


def test_disabled_store_is_not_run(web_db, sched, fixture_stores):
    sid = add_store(web_db, enabled=False)
    assert sched.run_store(sid) == []
    assert runs(web_db) == [] and writes(fixture_stores) == []


# ------------------------------------------------------------------------------------- automatic mode

def test_automatic_mode_applies_right_after_the_dry_run(web_db, sched, fixture_stores, web_app):
    sid = add_store(web_db, mode="automatic")
    dry_id, apply_id = sched.run_store(sid)
    dry, apply = runs(web_db)
    assert (dry.id, dry.kind, dry.trigger) == (dry_id, "dry_run", "schedule")
    assert (apply.id, apply.kind, apply.trigger, apply.source_run_id) == (apply_id, "apply", "auto_after_schedule", dry_id)
    assert apply.status == "succeeded" and apply.activated == 2 and activations(web_db) == 2
    wanted = {p["product_id"] for p in dry.report["products"] if p["outcome"] == "would_activate"}
    active = {pid for pid, p in fixture_stores.gateways["demo"].products.items() if p.status == "ACTIVE"}
    assert active == wanted
    with web_db() as s:
        log = s.scalars(select(AuditLog).where(AuditLog.action == "auto_apply")).one()
        assert log.user_id is None and log.details["dry_run"] == dry_id and log.run_id == apply_id
        assert s.get(Store, sid).running_run_id is None
        # the automatically applied report can't be approved by hand as well
        assert "already applied" in approval_problem(s, web_app.state.runner, s.get(Run, dry_id), s.get(Store, sid))


def test_automatic_mode_respects_the_daily_limit(web_db, sched, fixture_stores, web_app):
    sid = add_store(web_db, mode="automatic", daily_activation_limit=1)
    sched.run_store(sid)
    assert activations(web_db) == 1
    _, apply2 = sched.run_store(sid)                 # same day again: limit used up
    second = [r for r in runs(web_db) if r.id == apply2][0]
    assert second.activated == 0 and second.report["daily_limit"]["available_at_start"] == 0
    assert "daily activation limit reached" in second.report["not_applied"][0]["reason"]
    assert activations(web_db) == 1
    web_app.state.runner.clock = lambda: DAY1 + timedelta(days=1)
    sched.run_store(sid)                             # next day: one more
    assert activations(web_db) == 2


def test_manual_dry_run_never_auto_applies(client, google, web_db, fixture_stores):
    login(client, google)
    add_store(web_db, mode="automatic")
    client.post("/stores/demo/run", data={"csrf_token": csrf(client, "/stores/demo")})
    assert [(r.kind, r.trigger) for r in runs(web_db)] == [("dry_run", "manual")]
    assert writes(fixture_stores) == []


def test_switching_to_approve_during_the_dry_run_stops_the_apply(web_db, web_app, fixture_stores):
    sid = add_store(web_db, mode="automatic")

    def gateway(store, token):
        set_store(web_db, sid, mode="approve")   # someone switches back while the dry run is running
        return fixture_stores.gateway(store, token)
    runner = JobRunner(web_app.state.db, web_app.state.crypto, fixtures=fixture_stores, gateway_factory=gateway,
                       executor=web_app.state.runner.executor)
    assert len(runner.run_daily(sid)) == 1
    assert [r.kind for r in runs(web_db)] == ["dry_run"] and writes(fixture_stores) == []


def test_admin_switch_then_schedule(client, google, web_db, sched, fixture_stores):
    login(client, google, ADMIN)
    sid = add_store(web_db)
    client.post("/stores/demo/mode", data={"csrf_token": csrf(client, "/stores/demo/mode"), "mode": "automatic",
                                           "confirm_slug": "demo"})
    sched.run_store(sid)
    assert [r.kind for r in runs(web_db)] == ["dry_run", "apply"]
    page = client.get(f"/runs/{runs(web_db)[1].id}").text
    assert "automatic mode, after the daily dry run" in page and "Apply results" in page


# ---------------------------------------------------------------------------------------- overlapping

def test_scheduled_run_is_skipped_while_another_job_runs(web_db, sched, fixture_stores):
    sid = add_store(web_db, mode="automatic")
    set_store(web_db, sid, running_run_id=424242)     # e.g. an apply someone started is still running
    assert sched.run_store(sid) == []
    assert [(r.kind, r.status) for r in runs(web_db)] == [("dry_run", "skipped_busy")]
    assert writes(fixture_stores) == []
    assert "run_skipped_busy" in actions(web_db)
    with web_db() as s:
        assert s.get(Store, sid).running_run_id == 424242  # the other job's lock is untouched


def test_scheduled_run_without_a_token_is_recorded_as_failed(web_db, web_app):
    sid = add_store(web_db)
    runner = JobRunner(web_app.state.db, web_app.state.crypto, executor=web_app.state.runner.executor)
    DailyScheduler(runner, web_app.state.db).run_store(sid)
    (run,) = runs(web_db)
    assert run.status == "failed" and "isn't connected with Shopify" in run.error
    assert "scheduled_run_failed" in actions(web_db)


# ------------------------------------------------------------------------------- real APScheduler thread

def test_apscheduler_fires_the_daily_job_on_fake_gateway(web_db, web_app, fixture_stores):
    sid = add_store(web_db, mode="automatic", daily_activation_limit=1)
    sched = DailyScheduler(web_app.state.runner, web_app.state.db,
                           BackgroundScheduler(timezone="UTC", job_defaults={"max_instances": 1, "coalesce": True}))
    sched.start()
    try:
        sched.scheduler.modify_job(job_id(sid), next_run_time=datetime.now(UTC))  # "it's 06:00 now"
        end = time.time() + 15
        while time.time() < end and not any(r.kind == "apply" and r.status == "succeeded" for r in runs(web_db)):
            time.sleep(0.05)
    finally:
        sched.shutdown()
    kinds = [(r.kind, r.trigger, r.status) for r in runs(web_db)]
    assert kinds == [("dry_run", "schedule", "succeeded"), ("apply", "auto_after_schedule", "succeeded")]
    assert activations(web_db) == 1                 # the limit held
    assert len([w for w in writes(fixture_stores) if w[0] == "update_product" and w[1].get("status") == "ACTIVE"]) == 1
