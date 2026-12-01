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
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from ..apply import apply_store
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
from .crypto import Crypto, CryptoError
from .models import (KIND_APPLY, KIND_DRY_RUN, MODE_AUTOMATIC, STATUS_FAILED, STATUS_INTERRUPTED, STATUS_QUEUED,
                     STATUS_RUNNING, STATUS_SKIPPED_BUSY, STATUS_SUCCEEDED, TRIGGER_AUTO, TRIGGER_SCHEDULE,
                     Activation, Run, Secret, Store, utcnow)
from .shopify_oauth import ShopifyOAuth
from .store_tokens import StoreTokens, connection_problem
from .stores import store_config

log = logging.getLogger(__name__)

# apply.py outcomes that mean "this write is now in the store"
ACTIVATED = ("applied", "applied_confirmed_after_error")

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
    # the client asks `token` before every call, so an expiring token is renewed even mid-run
    return ShopifyGateway(ShopifyGraphQLClient(store.shop_domain, token, store.api_version))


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
                 executor: Executor | None = None, shopify_oauth: ShopifyOAuth | None = None):
        self.db = db
        self.crypto = crypto
        self.shopify_oauth = shopify_oauth or ShopifyOAuth()
        self.fixtures = fixtures
        self.gateway_factory = gateway_factory or (fixtures.gateway if fixtures else shopify_gateway)
        self.detector_factory = detector_factory or (fixtures.detector if fixtures else real_detector)
        self.executor = executor or ThreadPoolExecutor(max_workers=4, thread_name_prefix="audit-job")
        self.clock: Callable[[], datetime] = utcnow  # tests move the clock to another day

    # ------------------------------------------------------------------------------------- starting jobs

    def check_ready(self, store: Store) -> None:
        if not store.enabled:
            raise StoreNotReady(f"Store '{store.name}' is disabled.")
        if self.fixtures is None:
            problem = connection_problem(store, self.clock())
            if problem:
                raise StoreNotReady(problem)

    def start(self, store_id: int, kind: str, trigger: str, *, user_id: int | None = None,
              source_run_id: int | None = None, wait: bool = False, record_busy: bool = False) -> int:
        """Create the run, take the store's lock and run the job (in the background unless wait=True).
        Returns the run id. Raises StoreBusy or StoreNotReady; with record_busy=True a busy store is
        recorded as a 'skipped_busy' run (scheduled jobs) before StoreBusy is raised."""
        run_id = self._claim(store_id, kind, trigger, user_id=user_id, source_run_id=source_run_id,
                             record_busy=record_busy)
        if wait:
            self.execute(run_id)
        else:
            try:
                self.executor.submit(self.execute, run_id)
            except BaseException:
                # never leave the store locked by a job that will not run
                self._finish(run_id, STATUS_FAILED, error="the job could not be started")
                self._unlock(store_id, run_id)
                raise
        return run_id

    def run_daily(self, store_id: int) -> list[int]:
        """The scheduled job: a dry run; in automatic mode, then an apply of that report's would-activate
        products (up to the daily limit). Both run under one store lock, handed from the dry run to the
        apply, so no other job can start in between. Returns the run ids."""
        with self.db() as s:
            store = s.get(Store, store_id)
            if store is None or not store.enabled:
                return []
        try:
            dry_id = self._claim(store_id, KIND_DRY_RUN, TRIGGER_SCHEDULE, record_busy=True)
        except StoreBusy:
            log.warning("store %s: daily run skipped, another job is running", store_id)
            return []
        except StoreNotReady as e:
            with self.db() as s:
                run = Run(store_id=store_id, kind=KIND_DRY_RUN, trigger=TRIGGER_SCHEDULE, status=STATUS_FAILED,
                          finished_at=utcnow(), error=mask(str(e)))
                s.add(run)
                s.flush()
                audit.record(s, "scheduled_run_failed", store_id=store_id, run_id=run.id,
                             details={"reason": mask(str(e))})
                s.commit()
                return [run.id]
        ids, holder = [dry_id], dry_id
        try:
            with self.db() as s:
                audit.record(s, "scheduled_dry_run", store_id=store_id, run_id=dry_id)
                s.commit()
            self._run_locked(dry_id)
            apply_id = self._hand_over_to_auto_apply(store_id, dry_id)
            if apply_id is not None:
                holder = apply_id
                ids.append(apply_id)
                self._run_locked(apply_id)
        finally:
            self._unlock(store_id, holder)
        return ids

    def _hand_over_to_auto_apply(self, store_id: int, dry_id: int) -> int | None:
        with self.db() as s:
            store = s.get(Store, store_id)
            dry = s.get(Run, dry_id)
            # the mode is read now, after the dry run: switching to approve meanwhile stops the apply
            if not (store.mode == MODE_AUTOMATIC and store.enabled and dry.status == STATUS_SUCCEEDED
                    and (dry.would_activate or 0) > 0):
                return None
            apply = Run(store_id=store_id, kind=KIND_APPLY, trigger=TRIGGER_AUTO, status=STATUS_QUEUED,
                        source_run_id=dry_id)
            s.add(apply)
            s.flush()
            moved = s.execute(update(Store).where(Store.id == store_id, Store.running_run_id == dry_id)
                              .values(running_run_id=apply.id)).rowcount == 1
            if not moved:
                s.rollback()
                return None
            audit.record(s, "auto_apply", store_id=store_id, run_id=apply.id,
                         details={"dry_run": dry_id, "would_activate": dry.would_activate,
                                  "daily_limit": store.daily_activation_limit})
            s.commit()
            return apply.id

    def _claim(self, store_id: int, kind: str, trigger: str, *, user_id: int | None = None,
               source_run_id: int | None = None, record_busy: bool = False) -> int:
        """Create a queued run and take the store's lock for it."""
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
            return run.id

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
            try:
                return self.crypto.decrypt(secret.value_encrypted)
            except CryptoError as e:
                raise StoreNotReady(f"The saved Google Vision API key can't be used: {e}") from None
        key = os.environ.get(VISION_ENV, "").strip()
        if key:
            remember(key)
            return key
        raise StoreNotReady("No Google Vision API key: save one on the Settings page (or set "
                            f"{VISION_ENV}), or switch the store's brand detector to stub.")

    def build_context(self, s: Session, store: Store) -> AuditContext:
        cfg = store_config(store)
        matcher = matcher_from_db(s, store.banned_word_languages)

        token = StoreTokens(self.db, self.crypto, self.shopify_oauth, store.id, clock=self.clock)
        gateway = self.gateway_factory(store, token)
        detector = self.detector_factory(store, cfg, lambda: self.vision_key(s))
        return AuditContext(store=cfg, gateway=gateway, matcher=matcher, brand_detector=detector)

    def execute(self, run_id: int) -> None:
        """Run a job that start() created and locked, then unlock the store."""
        try:
            self._run_locked(run_id)
        finally:
            with self.db() as s:
                store_id = s.get(Run, run_id).store_id
            self._unlock(store_id, run_id)

    def _run_locked(self, run_id: int) -> None:
        """Run one job while its store is locked. Failures are recorded on the run, never raised."""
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
                if kind == KIND_APPLY:
                    source = s.get(Run, run.source_run_id) if run.source_run_id else None
                    if source is None or not source.report or source.kind != KIND_DRY_RUN:
                        raise ValueError("an apply needs the approved dry-run report")
                    approved, tz, limit = source.report, store.timezone, store.daily_activation_limit
            # no database transaction is open while the pipeline talks to the store
            if kind == KIND_DRY_RUN:
                self._dry_run(run_id, ctx, name, slug)
            elif kind == KIND_APPLY:
                self._apply(run_id, ctx, name, slug, store_id, approved, tz, limit)
            else:
                raise ValueError(f"unknown job kind {kind}")
        except Exception as e:  # noqa: BLE001 - recorded on the run, never re-raised into the thread pool
            log.exception("job %s failed", run_id)
            self._finish(run_id, STATUS_FAILED, error=mask(f"{type(e).__name__}: {e}")[:2000])

    def _dry_run(self, run_id: int, ctx: AuditContext, name: str, slug: str) -> None:
        audits = audit_store(ctx)
        report = build_report(name, slug, audits, mode="dry_run", when=self.clock())
        self._finish(run_id, STATUS_SUCCEEDED, report=report)
        s_ = report["summary"]
        log.info("%s: dry run %s done: audited %s, would activate %s, blocked %s, flagged %s",
                 slug, run_id, s_["audited"], s_["would_activate"], s_["blocked"], s_["flagged"])

    # ---------------------------------------------------------------------------------------- applying

    def local_today(self, tz: str) -> date:
        return self.clock().astimezone(ZoneInfo(tz)).date()

    def activations_today(self, s: Session, store_id: int, tz: str) -> int:
        return s.scalar(select(func.count(Activation.id)).where(
            Activation.store_id == store_id, Activation.local_date == self.local_today(tz))) or 0

    def _apply(self, run_id: int, ctx: AuditContext, name: str, slug: str, store_id: int,
               approved: dict[str, Any], tz: str, limit: int) -> None:
        """Apply the approved report's would-activate products with apply.py's apply_store (fresh re-audit,
        read-before-write, no blind retries), one product at a time so the daily limit is never passed."""
        with self.db() as s:
            remaining = max(limit - self.activations_today(s, store_id, tz), 0)
        wanted = sorted((p for p in approved.get("products", []) if p.get("outcome") == "would_activate"),
                        key=lambda p: p["product_id"])
        audits: list[Any] = []
        results: dict[str, list[dict[str, str]]] = {}
        not_applied: list[dict[str, str]] = []
        activated = 0
        for p in wanted:
            if activated >= remaining:
                reason = (f"daily activation limit reached ({limit} per day); it can be activated from a later "
                          "dry run")
                not_applied.append({"product_id": p["product_id"], "title": p.get("title", ""), "reason": reason})
                continue
            sub_audits, sub_results = apply_store(ctx, {"products": [p]})
            audits += sub_audits
            outcome = sub_results.get(p["product_id"], [])
            results[p["product_id"]] = outcome
            if not sub_audits:  # skipped before re-audit (deleted, or no longer archived)
                not_applied.append({"product_id": p["product_id"], "title": p.get("title", ""),
                                    "reason": "; ".join(o["detail"] for o in outcome) or "skipped"})
            if any(o["kind"] == "activate" and o["result"] in ACTIVATED for o in outcome):
                activated += 1
                self._record_activation(store_id, run_id, p["product_id"], p.get("title", ""), tz)
        report = build_report(name, slug, audits, mode="apply", apply_results=results, when=self.clock())
        report["approved_report_generated_at"] = approved.get("generated_at")
        report["daily_limit"] = {"limit": limit, "available_at_start": remaining, "activated": activated}
        report["not_applied"] = not_applied
        self._finish(run_id, STATUS_SUCCEEDED, report=report, activated=activated)
        log.info("%s: apply %s done: activated %s of %s approved (limit %s, %s left at start)",
                 slug, run_id, activated, len(wanted), limit, remaining)

    def _record_activation(self, store_id: int, run_id: int, product_id: str, title: str, tz: str) -> None:
        with self.db() as s:  # committed per product: the day's count survives a crash mid-run
            s.add(Activation(store_id=store_id, run_id=run_id, product_id=product_id, product_title=title[:500],
                             activated_at=self.clock(), local_date=self.local_today(tz)))
            s.commit()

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
