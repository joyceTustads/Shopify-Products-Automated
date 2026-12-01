"""Dry-run jobs: same pipeline as the CLI, one job per store at a time, reports and filters, Vision key."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from shopify_audit.checks.banned_words import BannedWordMatcher
from shopify_audit.checks.image_brand import StubBrandDetector
from shopify_audit.config import load_stores
from shopify_audit.context import AuditContext
from shopify_audit.pipeline import audit_store
from shopify_audit.reporting import build_report, render_markdown
from shopify_audit.shopify.gateway import FakeGateway
from shopify_audit.web.app import create_app
from shopify_audit.web.models import AuditLog, Run, Secret, Store
from shopify_audit.web.runner import JobRunner, StoreBusy, StoreNotReady
from tests.web_support import CONFIG_DIR, DEMO_STORE, add_store, csrf, login

FAKE_TOKEN = "shpat_" + "ab12cd34" * 4


@pytest.fixture
def signed_in(client, google):
    login(client, google)
    return client


def run_dry_run(client, slug="demo"):
    return client.post(f"/stores/{slug}/run", data={"csrf_token": csrf(client, f"/stores/{slug}")})


def get_run(web_db, run_id) -> Run:
    with web_db() as s:
        return s.get(Run, run_id)


def store_row(web_db, store_id) -> Store:
    with web_db() as s:
        return s.get(Store, store_id)


def cli_report() -> dict:
    """The CLI pipeline on the same demo store (config/stores.json + --fixtures)."""
    store = load_stores(CONFIG_DIR / "stores.json")[0]
    data = json.loads((DEMO_STORE / "store.json").read_text(encoding="utf-8"))
    ctx = AuditContext(store=store, gateway=FakeGateway.from_dir(DEMO_STORE),
                       matcher=BannedWordMatcher.from_file(store.banned_words_file),
                       brand_detector=StubBrandDetector(data.get("brand_results", {})))
    return build_report(store.name, store.slug, audit_store(ctx), mode="dry_run")


# ------------------------------------------------------------------------------------------ dry run

def test_run_dry_run_now(signed_in, web_db, fixture_stores):
    add_store(web_db)
    r = run_dry_run(signed_in)
    assert r.url.path.startswith("/runs/")
    run = get_run(web_db, int(r.url.path.rsplit("/", 1)[1]))
    assert run.status == "succeeded" and run.kind == "dry_run" and run.trigger == "manual"
    assert (run.audited, run.would_activate, run.blocked, run.flagged) == (9, 2, 3, 4)
    assert "DRY RUN (nothing was changed)" in r.text
    assert fixture_stores.gateways["demo"].writes == []           # a dry run never writes
    assert store_row(web_db, run.store_id).running_run_id is None   # lock released
    with web_db() as s:
        log = s.scalars(select(AuditLog).where(AuditLog.action == "dry_run_requested")).one()
        assert log.run_id == run.id and log.email.endswith("@trustads.digital")


def test_web_report_matches_the_cli_pipeline(signed_in, web_db):
    add_store(web_db)
    run = get_run(web_db, int(run_dry_run(signed_in).url.path.rsplit("/", 1)[1]))
    web, cli = run.report, cli_report()
    assert web["summary"] == cli["summary"]

    def per_product(rep):
        return {p["product_id"]: (p["outcome"], p["steps"]) for p in rep["products"]}
    assert per_product(web) == per_product(cli)


def test_report_page_and_filters(signed_in, web_db):
    add_store(web_db)
    url = run_dry_run(signed_in).url.path
    page = signed_in.get(url).text
    assert "Would activate (2)" in page and "Blocked (3)" in page and "Flagged (4)" in page
    run = get_run(web_db, int(url.rsplit("/", 1)[1]))
    titles = {o: [p["title"] for p in run.report["products"] if p["outcome"] == o]
              for o in ("would_activate", "blocked", "flagged")}
    for outcome, mine in titles.items():
        html = signed_in.get(f"{url}?outcome={outcome}").text
        for t in mine:
            assert f"<h3>{t}</h3>" in html
        for other, theirs in titles.items():
            if other != outcome:
                for t in theirs:
                    assert f"<h3>{t}</h3>" not in html


def test_downloads_are_the_cli_formats(signed_in, web_db):
    add_store(web_db)
    url = run_dry_run(signed_in).url.path
    run = get_run(web_db, int(url.rsplit("/", 1)[1]))
    md = signed_in.get(f"{url}/report.md")
    assert md.text == render_markdown(run.report) and "attachment" in md.headers["content-disposition"]
    assert signed_in.get(f"{url}/report.json").json() == run.report


def test_store_page_shows_latest_dry_run(signed_in, web_db):
    add_store(web_db)
    run_dry_run(signed_in)
    html = signed_in.get("/stores/demo").text
    assert "Latest dry run" in html and "?outcome=would_activate\">2</a>" in html
    assert "/stores/demo/reports" in html
    assert "dry run" in signed_in.get("/stores/demo/reports").text


def test_disabled_store_cannot_run(signed_in, web_db):
    add_store(web_db, enabled=False)
    r = signed_in.post("/stores/demo/run", data={"csrf_token": csrf(signed_in, "/stores/demo")})
    assert "is disabled" in r.text
    with web_db() as s:
        assert s.scalars(select(Run)).all() == []


def test_reports_need_sign_in(client, web_db):
    assert client.get("/runs/1", follow_redirects=False).status_code == 303


def test_unknown_run_is_404(signed_in):
    assert signed_in.get("/runs/999").status_code == 404


# ----------------------------------------------------------------------------- one job per store at a time

class BlockingStores:
    """Fixture stores whose product listing waits until released: a job stays 'running' meanwhile."""

    def __init__(self, fixtures):
        self.fixtures = fixtures
        self.release = threading.Event()
        self.started = threading.Semaphore(0)

    def gateway(self, store, token):
        gw = self.fixtures.gateway(store, token)
        outer = self

        class Gate(FakeGateway):
            def __init__(self):
                self.__dict__ = gw.__dict__

            def archived_products(self):
                outer.started.release()
                assert outer.release.wait(10), "test did not release the job"
                return gw.archived_products()
        return Gate()


@pytest.fixture
def blocking(web_app, fixture_stores):
    b = BlockingStores(fixture_stores)
    pool = ThreadPoolExecutor(max_workers=4)
    runner = JobRunner(web_app.state.db, web_app.state.crypto, fixtures=fixture_stores,
                       gateway_factory=b.gateway, executor=pool)
    yield b, runner
    b.release.set()
    pool.shutdown(wait=True)


def wait_for(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("timed out")


def test_no_second_job_while_one_runs(web_db, blocking):
    b, runner = blocking
    sid = add_store(web_db)
    first = runner.start(sid, "dry_run", "manual")
    assert b.started.acquire(timeout=10)
    assert get_run(web_db, first).status == "running"
    with pytest.raises(StoreBusy):
        runner.start(sid, "dry_run", "manual")
    with pytest.raises(StoreBusy):
        runner.start(sid, "dry_run", "schedule", record_busy=True)
    with web_db() as s:
        runs = s.scalars(select(Run).order_by(Run.id)).all()
        assert [r.status for r in runs] == ["running", "skipped_busy"]  # the manual retry left no row
        assert s.scalars(select(AuditLog).where(AuditLog.action == "run_skipped_busy")).one()
    b.release.set()
    wait_for(lambda: get_run(web_db, first).status == "succeeded")
    wait_for(lambda: store_row(web_db, sid).running_run_id is None)
    second = runner.start(sid, "dry_run", "manual")            # free again
    wait_for(lambda: get_run(web_db, second).status == "succeeded")


def test_simultaneous_starts_only_one_wins(web_db, blocking):
    b, runner = blocking
    sid = add_store(web_db)
    results: list[str] = []
    barrier = threading.Barrier(6)

    def go():
        barrier.wait()
        try:
            runner.start(sid, "dry_run", "manual")
            results.append("started")
        except StoreBusy:
            results.append("busy")
    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert sorted(results) == ["busy"] * 5 + ["started"]
    b.release.set()


def test_other_stores_run_at_the_same_time(web_db, blocking):
    b, runner = blocking
    a, c = add_store(web_db, "a"), add_store(web_db, "c")
    ra, rc = runner.start(a, "dry_run", "manual"), runner.start(c, "dry_run", "manual")
    assert b.started.acquire(timeout=10) and b.started.acquire(timeout=10)
    assert get_run(web_db, ra).status == get_run(web_db, rc).status == "running"
    b.release.set()
    wait_for(lambda: get_run(web_db, ra).status == get_run(web_db, rc).status == "succeeded")


def test_click_while_running_shows_message(signed_in, web_db, web_app, blocking):
    b, runner = blocking
    web_app.state.runner = runner
    sid = add_store(web_db)
    runner.start(sid, "dry_run", "manual")
    assert b.started.acquire(timeout=10)
    html = signed_in.get("/stores/demo").text
    assert "A job is running" in html and 'disabled title="A job is running"' in html
    r = run_dry_run(signed_in)
    assert "already running" in r.text
    b.release.set()


def test_restart_marks_interrupted_jobs_and_unlocks(web_app, web_db, web_settings, google):
    sid = add_store(web_db)
    with web_db() as s:
        run = Run(store_id=sid, kind="dry_run", trigger="schedule", status="running")
        s.add(run)
        s.flush()
        s.get(Store, sid).running_run_id = run.id
        s.commit()
        run_id = run.id
    create_app(web_settings, engine=web_app.state.engine, oauth_client=google)  # the app restarts
    assert get_run(web_db, run_id).status == "interrupted"
    assert store_row(web_db, sid).running_run_id is None


def test_failed_job_is_recorded_masked_and_unlocked(web_app, web_db, fixture_stores):
    sid = add_store(web_db)
    secret = "decrypted-store-token-XYZ123456"
    web_app.state.crypto.decrypt(web_app.state.crypto.encrypt(secret))  # registered as a secret

    def broken(store, token):
        raise ConnectionError(f"could not reach store with {secret}")
    runner = JobRunner(web_app.state.db, web_app.state.crypto, fixtures=fixture_stores, gateway_factory=broken,
                       executor=web_app.state.runner.executor)
    run_id = runner.start(sid, "dry_run", "manual")
    run = get_run(web_db, run_id)
    assert run.status == "failed" and "could not reach store" in run.error and secret not in run.error
    assert store_row(web_db, sid).running_run_id is None


# ------------------------------------------------------------------------------- tokens and Vision key

def test_real_mode_needs_a_token(web_app, web_db):
    sid = add_store(web_db)
    runner = JobRunner(web_app.state.db, web_app.state.crypto, executor=web_app.state.runner.executor)
    with pytest.raises(StoreNotReady, match="isn't connected with Shopify"):
        runner.start(sid, "dry_run", "manual")


def test_real_mode_decrypts_the_token_for_the_gateway(web_app, web_db, fixture_stores):
    crypto = web_app.state.crypto
    sid = add_store(web_db, token_encrypted=crypto.encrypt(FAKE_TOKEN), token_last4=FAKE_TOKEN[-4:])
    seen = []

    def gateway(store, token):
        seen.append(token())
        return fixture_stores.gateway(store, token)
    runner = JobRunner(web_app.state.db, crypto, gateway_factory=gateway,
                       detector_factory=fixture_stores.detector, executor=web_app.state.runner.executor)
    run_id = runner.start(sid, "dry_run", "manual")
    assert seen == [FAKE_TOKEN] and get_run(web_db, run_id).status == "succeeded"


def test_google_vision_store_needs_a_key(web_app, web_db, monkeypatch):
    monkeypatch.delenv("GOOGLE_VISION_API_KEY", raising=False)
    crypto = web_app.state.crypto
    sid = add_store(web_db, brand_detector="google_vision", token_encrypted=crypto.encrypt(FAKE_TOKEN))
    runner = JobRunner(web_app.state.db, crypto, executor=web_app.state.runner.executor)
    with pytest.raises(StoreNotReady, match="No Google Vision API key"):
        runner.start(sid, "dry_run", "manual")


VISION_KEY = "AIza" + "SyD-test-vision-key-0123456789"


def test_vision_key_saved_encrypted_and_never_shown(signed_in, web_db, web_app, monkeypatch):
    monkeypatch.delenv("GOOGLE_VISION_API_KEY", raising=False)
    assert "not set" in signed_in.get("/settings").text
    token = csrf(signed_in, "/settings")
    r = signed_in.post("/settings/vision-key", data={"csrf_token": token, "key": VISION_KEY, "action": "save"})
    assert "Google Vision key saved" in r.text and VISION_KEY not in r.text
    assert f"ends in {VISION_KEY[-4:]}" in r.text
    with web_db() as s:
        secret = s.scalars(select(Secret)).one()
        assert VISION_KEY not in secret.value_encrypted
        assert web_app.state.runner.vision_key(s) == VISION_KEY
        assert [a.action for a in s.scalars(select(AuditLog).where(AuditLog.action.like("vision%")))] == \
            ["vision_key_saved"]
    r = signed_in.post("/settings/vision-key", data={"csrf_token": token, "action": "remove"})
    assert "removed" in r.text
    with web_db() as s:
        assert s.scalars(select(Secret)).all() == []


def test_vision_key_env_fallback(web_app, web_db, monkeypatch):
    monkeypatch.setenv("GOOGLE_VISION_API_KEY", VISION_KEY)
    with web_db() as s:
        assert web_app.state.runner.vision_key(s) == VISION_KEY


def test_bad_vision_key_is_refused(signed_in, web_db):
    r = signed_in.post("/settings/vision-key", data={"csrf_token": csrf(signed_in, "/settings"),
                                                     "key": "short", "action": "save"})
    assert "Nothing was saved" in r.text
    with web_db() as s:
        assert s.scalars(select(Secret)).all() == []
