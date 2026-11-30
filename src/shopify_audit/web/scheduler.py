"""The daily schedule: APScheduler runs JobRunner.run_daily for every enabled store at its run time,
in its time zone. Jobs live in memory and are rebuilt from the database on start and whenever a store
changes; the database stays the only source of truth.

Run one app instance (one uvicorn worker). Even if two ever ran, the per-store lock would stop the
second run (it is recorded as skipped_busy)."""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .models import Store, utcnow
from .runner import JobRunner

log = logging.getLogger(__name__)


JOB_PREFIX = "daily-store-"


def job_id(store_id: int) -> str:
    return f"{JOB_PREFIX}{store_id}"


def daily_trigger(run_time: str, tz: str) -> CronTrigger:
    hour, minute = (int(x) for x in run_time.split(":"))
    return CronTrigger(hour=hour, minute=minute, timezone=ZoneInfo(tz))


class DailyScheduler:
    def __init__(self, runner: JobRunner, db: sessionmaker[Session], scheduler: BackgroundScheduler | None = None):
        self.runner = runner
        self.db = db
        self.scheduler = scheduler or BackgroundScheduler(
            timezone="UTC",
            job_defaults={"coalesce": True,            # a backlog of missed runs fires once
                          "max_instances": 1,          # never two runs of the same store's job
                          "misfire_grace_time": 3600},  # run up to an hour late (e.g. after a restart)
        )
        self.triggers: dict[int, CronTrigger] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        self.sync()
        self.scheduler.start()
        log.info("scheduler started with %d daily job(s)", len(self.triggers))

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    def sync(self) -> None:
        """Make the jobs match the stores: one per enabled store, at its run time and time zone."""
        with self._lock, self.db() as s:
            stores = s.scalars(select(Store)).all()
            wanted = {job_id(st.id): (st.id, daily_trigger(st.run_time, st.timezone)) for st in stores if st.enabled}
            existing = {j.id: j for j in self.scheduler.get_jobs() if j.id.startswith(JOB_PREFIX)}
            for jid in existing.keys() - wanted.keys():
                self.scheduler.remove_job(jid)
            for jid, (store_id, trigger) in wanted.items():
                job = existing.get(jid)
                if job is not None and repr(job.trigger) == repr(trigger):
                    continue  # unchanged: keep it (and its next run time)
                if job is not None:
                    # remove first: before start() APScheduler only queues jobs and would keep both
                    self.scheduler.remove_job(jid)
                self.scheduler.add_job(self.run_store, trigger, args=[store_id], id=jid,
                                       name=f"daily dry run, store {store_id}")
            self.triggers = {store_id: trigger for store_id, trigger in wanted.values()}

    def run_store(self, store_id: int) -> list[int]:
        """What fires at a store's run time (also called directly by tests)."""
        try:
            return self.runner.run_daily(store_id)
        except Exception:  # noqa: BLE001 - never let one store's error stop the scheduler thread
            log.exception("daily run for store %s failed", store_id)
            return []

    def next_runs(self, now: datetime | None = None) -> dict[int, datetime]:
        now = now or utcnow()
        out = {}
        for store_id, trigger in self.triggers.items():
            nxt = trigger.get_next_fire_time(None, now)
            if nxt is not None:
                out[store_id] = nxt
        return out
