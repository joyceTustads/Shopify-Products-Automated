"""Approve and apply: nothing is written without approval; the daily activation limit always holds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from shopify_audit.web.models import Activation, AuditLog, Run, Store
from tests.web_support import add_store, csrf, login

DAY1 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)  # 10:00 in Oslo


@pytest.fixture
def signed_in(client, google, web_app):
    web_app.state.runner.clock = lambda: DAY1
    login(client, google)
    return client


def set_clock(web_app, when):
    web_app.state.runner.clock = lambda: when


def dry_run(client, slug="demo") -> int:
    r = client.post(f"/stores/{slug}/run", data={"csrf_token": csrf(client, f"/stores/{slug}")})
    return int(r.url.path.rsplit("/", 1)[1])


def approve(client, run_id, slug="demo", confirm=None):
    token = csrf(client, f"/runs/{run_id}")
    return client.post(f"/runs/{run_id}/approve", data={"csrf_token": token, "confirm_slug": confirm or slug})


def gateway(fixture_stores, slug="demo"):
    return fixture_stores.gateways[slug]


def writes(fixture_stores, slug="demo"):
    gw = fixture_stores.gateways.get(slug)
    return gw.writes if gw else []


def get_run(web_db, run_id) -> Run:
    with web_db() as s:
        return s.get(Run, run_id)


def activations(web_db) -> int:
    with web_db() as s:
        return s.scalar(select(func.count(Activation.id)))


def would_activate_ids(web_db, run_id) -> list[str]:
    return sorted(p["product_id"] for p in get_run(web_db, run_id).report["products"]
                  if p["outcome"] == "would_activate")


def statuses(fixture_stores, slug="demo") -> dict[str, str]:
    return {pid: p.status for pid, p in gateway(fixture_stores, slug).products.items()}


# --------------------------------------------------------------------- approve mode never writes on its own

def test_nothing_is_written_without_approval(signed_in, web_db, fixture_stores):
    add_store(web_db)
    run_id = dry_run(signed_in)
    for path in (f"/runs/{run_id}", f"/runs/{run_id}?outcome=would_activate", f"/runs/{run_id}/approve",
                 f"/runs/{run_id}/report.md", "/stores/demo", "/"):
        assert signed_in.get(path).status_code == 200
    # an approval without the CSRF token, or with the wrong slug, changes nothing
    assert signed_in.post(f"/runs/{run_id}/approve", data={"confirm_slug": "demo"}).status_code == 403
    r = approve(signed_in, run_id, confirm="wrong")
    assert "Nothing was changed" in r.text
    assert writes(fixture_stores) == []
    assert get_run(web_db, run_id).approved_by_id is None
    with web_db() as s:
        assert s.scalars(select(Run).where(Run.kind == "apply")).all() == []
    assert set(statuses(fixture_stores).values()) == {"ARCHIVED"}


def test_approve_applies_only_would_activate_products(signed_in, web_db, fixture_stores):
    add_store(web_db)
    run_id = dry_run(signed_in)
    wanted = would_activate_ids(web_db, run_id)
    assert len(wanted) == 2
    page = signed_in.get(f"/runs/{run_id}/approve").text
    assert "Up to 2</strong>" in page and "Type the store slug" in page
    r = approve(signed_in, run_id)
    apply_id = int(r.url.path.rsplit("/", 1)[1])
    apply = get_run(web_db, apply_id)
    assert apply.kind == "apply" and apply.status == "succeeded" and apply.activated == 2
    assert apply.source_run_id == run_id and apply.trigger == "manual"
    now = statuses(fixture_stores)
    assert {pid for pid, st in now.items() if st == "ACTIVE"} == set(wanted)   # blocked/flagged untouched
    assert activations(web_db) == 2
    src = get_run(web_db, run_id)
    assert src.approved_by_id is not None and src.approved_at is not None
    assert "Apply results" in r.text and "activate: <strong>applied</strong>" in r.text
    with web_db() as s:
        log = s.scalars(select(AuditLog).where(AuditLog.action == "apply_approved")).one()
        assert log.details["dry_run"] == run_id and log.run_id == apply_id


def test_a_report_is_applied_only_once(signed_in, web_db, fixture_stores):
    add_store(web_db)
    run_id = dry_run(signed_in)
    approve(signed_in, run_id)
    n = len(writes(fixture_stores))
    r = approve(signed_in, run_id)
    assert r.status_code == 409 and "already approved" in r.text
    assert len(writes(fixture_stores)) == n


def test_only_the_latest_report_can_be_approved(signed_in, web_db, fixture_stores):
    add_store(web_db)
    old = dry_run(signed_in)
    dry_run(signed_in)
    r = approve(signed_in, old)
    assert r.status_code == 409 and "newer dry-run report" in r.text
    assert writes(fixture_stores) == []


def test_reports_older_than_7_days_are_refused(signed_in, web_db, web_app, fixture_stores):
    add_store(web_db)
    run_id = dry_run(signed_in)
    set_clock(web_app, DAY1 + timedelta(days=8))
    r = approve(signed_in, run_id)
    assert r.status_code == 409 and "more than 7 days old" in r.text
    assert writes(fixture_stores) == []


def test_disabled_store_cannot_be_applied(signed_in, web_db, fixture_stores):
    sid = add_store(web_db)
    run_id = dry_run(signed_in)
    with web_db() as s:
        s.get(Store, sid).enabled = False
        s.commit()
    assert approve(signed_in, run_id).status_code == 409
    assert writes(fixture_stores) == []


def test_busy_store_refuses_and_releases_the_approval(signed_in, web_db, fixture_stores):
    sid = add_store(web_db)
    run_id = dry_run(signed_in)
    with web_db() as s:
        s.get(Store, sid).running_run_id = 999_999  # some other job holds the lock
        s.commit()
    r = approve(signed_in, run_id)
    assert "already running" in r.text and "Nothing was changed" in r.text
    assert get_run(web_db, run_id).approved_by_id is None
    assert writes(fixture_stores) == []


def test_fresh_re_audit_skips_a_product_that_changed(signed_in, web_db, fixture_stores):
    add_store(web_db)
    run_id = dry_run(signed_in)
    first, second = would_activate_ids(web_db, run_id)
    gateway(fixture_stores).products[first].title += " premium"   # now has a banned word
    approve(signed_in, run_id)
    now = statuses(fixture_stores)
    assert now[first] == "ARCHIVED" and now[second] == "ACTIVE"
    assert activations(web_db) == 1


# --------------------------------------------------------------------------------------- the daily limit

def test_daily_limit_caps_an_apply(signed_in, web_db, fixture_stores):
    add_store(web_db, daily_activation_limit=1)
    run_id = dry_run(signed_in)
    first, second = would_activate_ids(web_db, run_id)
    assert "Up to 1</strong>" in signed_in.get(f"/runs/{run_id}/approve").text
    r = approve(signed_in, run_id)
    apply = get_run(web_db, int(r.url.path.rsplit("/", 1)[1]))
    assert apply.activated == 1 and activations(web_db) == 1
    assert statuses(fixture_stores)[first] == "ACTIVE" and statuses(fixture_stores)[second] == "ARCHIVED"
    assert [p["product_id"] for p in apply.report["not_applied"]] == [second]
    assert "daily activation limit reached" in r.text
    # the second product was not touched at all
    assert not [w for w in writes(fixture_stores) if second in str(w[1])]


def test_limit_holds_across_applies_the_same_day(signed_in, web_db, web_app, fixture_stores):
    add_store(web_db, daily_activation_limit=1)
    approve(signed_in, dry_run(signed_in))
    run2 = dry_run(signed_in)                       # same day: one product still would activate
    assert get_run(web_db, run2).would_activate == 1
    r = approve(signed_in, run2)
    assert r.status_code == 409 and "limit (1) is used up" in r.text
    assert activations(web_db) == 1
    set_clock(web_app, DAY1 + timedelta(days=1))  # next day in Oslo
    run3 = dry_run(signed_in)
    approve(signed_in, run3)
    assert activations(web_db) == 2
    assert set(statuses(fixture_stores).values()) >= {"ACTIVE"}


def test_day_boundary_uses_the_store_time_zone(signed_in, web_db, web_app):
    add_store(web_db, daily_activation_limit=1, timezone="Pacific/Auckland")
    set_clock(web_app, datetime(2026, 11, 30, 10, 30, tzinfo=UTC))  # 23:30 in Auckland
    approve(signed_in, dry_run(signed_in))
    set_clock(web_app, datetime(2026, 11, 30, 11, 30, tzinfo=UTC))  # 00:30 next day in Auckland
    run2 = dry_run(signed_in)
    approve(signed_in, run2)
    assert activations(web_db) == 2
    with web_db() as s:
        assert sorted(str(a.local_date) for a in s.scalars(select(Activation))) == ["2026-11-30", "2026-12-01"]


def test_limit_zero_means_nothing_is_applied(signed_in, web_db, fixture_stores):
    add_store(web_db, daily_activation_limit=0)
    run_id = dry_run(signed_in)
    r = approve(signed_in, run_id)
    assert r.status_code == 409 and "used up" in r.text
    assert writes(fixture_stores) == []


def test_dashboard_shows_waiting_and_activated(signed_in, web_db):
    add_store(web_db)
    run_id = dry_run(signed_in)
    html = signed_in.get("/").text
    assert "waiting for approval" in html and "0 / 10" in html
    approve(signed_in, run_id)
    html = signed_in.get("/").text
    assert "waiting for approval" not in html and "2 / 10" in html
