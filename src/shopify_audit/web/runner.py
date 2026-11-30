"""Runs dry runs (and, from step 6, applies) in background threads, one job per store at a time.

The per-store lock is the store row's running_run_id, taken with a single conditional UPDATE
(... WHERE running_run_id IS NULL), so it holds across threads and processes, on SQLite and Postgres.
The pipeline, report and apply code are the CLI's own: audit_store, build_report, apply_store.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from ..checks.image_brand import BrandDetector, GoogleVisionBrandDetector, StubBrandDetector, build_detector
from ..config import StoreConfig
from ..context import AuditContext
from ..pipeline import audit_store
from ..reporting import build_report
from ..shopify.client import ShopifyGraphQLClient
from ..shopify.gateway import FakeGateway, ShopifyGateway, StoreGateway
from ..tokens import mask, remember
from . import audit
from .banned_words import matcher_from_db
from .crypto import Crypto
from .models import (KIND_DRY_RUN, STATUS_FAILED, STATUS_INTERRUPTED, STATUS_QUEUED, STATUS_RUNNING,
                     STATUS_SKIPPED_BUSY, STATUS_SUCCEEDED, Run, Secret, Store, utcnow)
from .stores import store_config

log = logging.getLogger(__name__)

VISION_SECRET = "google_vision_api_key"
VISION_ENV = "GOOGLE_VISION_API_KEY"

# (store row, lazy token getter) -> gateway
GatewayFactory = Callable[[Store, Callable[[], str]], StoreGateway]
# (store row, its StoreConfig, lazy Vision key getter) -> brand detector
DetectorFactory = Callable[[Store, StoreConfig, Callable[[], str]], BrandDetector]


class StoreBusy(Exception):
    """Another job is running for this store."""


class StoreNotReady(Exception):
    """The store can't run (disabled, no token, ...). The message says why."""


# ------------------------------------------------------------------------------------ store connections

def shopify_gateway(store: Store, token: Callable[[], str]) -> StoreGateway:
    return ShopifyGateway(ShopifyGraphQLClient(store.shop_domain, token(), store.api_version))


def real_detector(store: Store, cfg: StoreConfig, vision_key: Callable[[], str]) -> BrandDetector:
    if cfg.brand_detector.type == "google_vision":
        return GoogleVisionBrandDetector(cfg.brand_detector, api_key=vision_key())
    return build_detector(cfg.brand_detector)


class FixtureStores:
    """APP_FIXTURES_DIR and tests: each store is an in-memory copy of a fixture store (like the CLI's
    --fixtures). Writes stay in memory for the life of the process; nothing touches the network."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        data = json.loads((self.directory / "store.json").read_text(encoding="utf-8"))
        self.brand_results: dict[str, Any] = data.get("brand_results", {})
        self.gateways: dict[str, FakeGateway] = {}
        self._lock = threading.Lock()

    def gateway(self, store: Store, token: Callable[[], str]) -> StoreGateway:
        with self._lock:
            if store.slug not in self.gateways:
                self.gateways[store.slug] = FakeGateway.from_dir(self.directory)
            return self.gateways[store.slug]

    def detector(self, store: Store, cfg: StoreConfig, vision_key: Callable[[], str]) -> BrandDetector:
        return StubBrandDetector(self.brand_results)


class InlineExecutor(Executor):
    """Runs a submitted job straight away in the caller's thread (tests)."""

    def submit(self, fn, /, *args, **kwargs):  # noqa: ANN001
        f: Future = Future()
        try:
            f.set_result(fn(*args, **kwargs))
        except BaseException as e:  # noqa: BLE001
            f.set_exception(e)
        return f


# ------------------------------------------------------------------------------------------- the runner

class JobRunner:
    def __init__(self, db: sessionmaker[Session], crypto: Crypto, *, fixtures: FixtureStores | None = None,
                 gateway_factory: GatewayFactory | None = None, detector_factory: DetectorFactory | None = None,
                 executor: Executor | None = None):
        self.db = db
        self.crypto = crypto
        self.fixtures = fixtures
        self.gateway_factory = gateway_factory or (fixtures.gateway if fixtures else shopify_gateway)
        self.detector_factory = detector_factory or (fixtures.detector if fixtures else real_detector)
        self.executor = executor or ThreadPoolExecutor(max_workers=4, thread_name_prefix="audit-job")

    # ------------------------------------------------------------------------------------- starting jobs

    def check_ready(self, store: Store) -> None:
        if not store.enabled:
            raise StoreNotReady(f"Store '{store.name}' is disabled.")
        if self.fixtures is None and not store.token_encrypted:
            raise StoreNotReady(f"Store '{store.name}' has no Admin API token. Add it under Edit.")

    def start(self, store_id: int, kind: str, trigger: str, *, user_id: int | None = None,
              source_run_id: int | None = None, wait: bool = False, record_busy: bool = False) -> int:
        """Create the run, take the store's lock and run the job (in the background unless wait=True).
        Returns the run id. Raises StoreBusy or StoreNotReady; with record_busy=True a busy store is
        recorded as a 'skipped_busy' run (scheduled jobs) before StoreBusy is raised."""
        with self.db() as s:
            store = s.get(Store, store_id)
            if store is None:
                raise StoreNotReady("store not found")
            self.check_ready(store)
            if store.brand_detector == "google_vision" and self.fixtures is None:
                self.vision_key(s)  # fail now with a clear message rather than in the background
            run = Run(store_id=store_id, kind=kind, trigger=trigger, status=STATUS_QUEUED,
                      requested_by_id=user_id, source_run_id=source_run_id)
            s.add(run)
            s.flush()
            if not self._lock(s, store_id, run.id):
                if record_busy:
                    run.status = STATUS_SKIPPED_BUSY
                    run.finished_at = utcnow()
                    run.error = "another job was running for this store"
                    audit.record(s, "run_skipped_busy", store_id=store_id, run_id=run.id,
                                 details={"kind": kind, "trigger": trigger})
                    s.commit()
                else:
                    s.rollback()
                raise StoreBusy(f"A job is already running for '{store.name}'. Try again when it has finished.")
            s.commit()
            run_id = run.id
        if wait:
            self.execute(run_id)
        else:
            self.executor.submit(self.execute, run_id)
        return run_id

    @staticmethod
    def _lock(s: Session, store_id: int, run_id: int) -> bool:
        res = s.execute(update(Store).where(Store.id == store_id, Store.running_run_id.is_(None))
                        .values(running_run_id=run_id))
        return res.rowcount == 1

    def _unlock(self, store_id: int, run_id: int) -> None:
        with self.db() as s:
            s.execute(update(Store).where(Store.id == store_id, Store.running_run_id == run_id)
                      .values(running_run_id=None))
            s.commit()

    def recover(self) -> int:
        """On start-up: jobs that were running when the app stopped are marked interrupted and their stores
        unlocked. (One app instance runs jobs, so nothing else can be running them.)"""
        with self.db() as s:
            runs = s.scalars(select(Run).where(Run.status.in_([STATUS_QUEUED, STATUS_RUNNING]))).all()
            for r in runs:
                r.status = STATUS_INTERRUPTED
                r.finished_at = utcnow()
                r.error = "the app stopped while this job was running; nothing after that point was done"
            s.execute(update(Store).values(running_run_id=None))
            s.commit()
            return len(runs)

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)

    # -------------------------------------------------------------------------------------- running jobs

    def vision_key(self, s: Session) -> str:
        secret = s.scalar(select(Secret).where(Secret.name == VISION_SECRET))
        if secret is not None:
            return self.crypto.decrypt(secret.value_encrypted)
        key = os.environ.get(VISION_ENV, "").strip()
        if key:
            remember(key)
            return key
        raise StoreNotReady("No Google Vision API key: save one on the Settings page (or set "
                            f"{VISION_ENV}), or switch the store's brand detector to stub.")

    def build_context(self, s: Session, store: Store) -> AuditContext:
        cfg = store_config(store)
        matcher = matcher_from_db(s, store.banned_word_languages)

        def token() -> str:
            if not store.token_encrypted:
                raise StoreNotReady(f"Store '{store.name}' has no Admin API token.")
            return self.crypto.decrypt(store.token_encrypted)

        gateway = self.gateway_factory(store, token)
        detector = self.detector_factory(store, cfg, lambda: self.vision_key(s))
        return AuditContext(store=cfg, gateway=gateway, matcher=matcher, brand_detector=detector)

    def execute(self, run_id: int) -> None:
        """Run a job that start() created and locked. Always unlocks the store."""
        store_id = None
        try:
            with self.db() as s:
                run = s.get(Run, run_id)
                store = s.get(Store, run.store_id)
                store_id = store.id
                run.status = STATUS_RUNNING
                run.started_at = utcnow()
                s.commit()
                ctx = self.build_context(s, store)
                name, slug, kind = store.name, store.slug, run.kind
            # no database transaction is open while the pipeline talks to the store
            if kind == KIND_DRY_RUN:
                self._dry_run(run_id, ctx, name, slug)
            else:
                raise ValueError(f"unknown job kind {kind}")
        except Exception as e:  # noqa: BLE001 - recorded on the run, never re-raised into the thread pool
            log.exception("job %s failed", run_id)
            self._finish(run_id, STATUS_FAILED, error=mask(f"{type(e).__name__}: {e}")[:2000])
        finally:
            if store_id is not None:
                self._unlock(store_id, run_id)

    def _dry_run(self, run_id: int, ctx: AuditContext, name: str, slug: str) -> None:
        audits = audit_store(ctx)
        report = build_report(name, slug, audits, mode="dry_run")
        self._finish(run_id, STATUS_SUCCEEDED, report=report)
        s_ = report["summary"]
        log.info("%s: dry run %s done: audited %s, would activate %s, blocked %s, flagged %s",
                 slug, run_id, s_["audited"], s_["would_activate"], s_["blocked"], s_["flagged"])

    def _finish(self, run_id: int, status: str, *, report: dict[str, Any] | None = None, error: str = "",
                activated: int | None = None) -> None:
        with self.db() as s:
            run = s.get(Run, run_id)
            run.status = status
            run.finished_at = utcnow()
            run.error = error
            if report is not None:
                run.report = report
                summary = report.get("summary", {})
                run.audited = summary.get("audited")
                run.would_activate = summary.get("would_activate")
                run.blocked = summary.get("blocked")
                run.flagged = summary.get("flagged")
            if activated is not None:
                run.activated = activated
            s.commit()
