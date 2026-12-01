"""Database tables for the web app.

Secrets are stored only encrypted (see crypto.py) plus their last 4 characters for display.
Reports are stored as the same JSON dict that reporting.build_report() returns; the Markdown
version is rendered from it with reporting.render_markdown() when someone downloads it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, TypeDecorator,
                        UniqueConstraint)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

MODE_APPROVE = "approve"
MODE_AUTOMATIC = "automatic"
MODES = (MODE_APPROVE, MODE_AUTOMATIC)

KIND_DRY_RUN = "dry_run"
KIND_APPLY = "apply"

TRIGGER_MANUAL = "manual"            # an employee clicked "Run dry run now" or "Approve and apply"
TRIGGER_SCHEDULE = "schedule"        # the daily dry run
TRIGGER_AUTO = "auto_after_schedule"  # automatic mode: apply right after the daily dry run

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_SKIPPED_BUSY = "skipped_busy"  # another job was running for the same store
STATUS_INTERRUPTED = "interrupted"    # the app stopped while the job was running

DEFAULT_DAILY_LIMIT = 10
DEFAULT_RUN_TIME = "06:00"
DEFAULT_TIMEZONE = "Europe/Oslo"
DEFAULT_API_VERSION = "2026-10"


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """Stores UTC; always returns timezone-aware UTC datetimes (SQLite would otherwise drop the zone)."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:  # noqa: ANN001
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime; use utcnow() or an aware datetime")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:  # noqa: ANN001
        return value.replace(tzinfo=UTC) if value is not None else None


class Base(DeclarativeBase):
    type_annotation_map = {datetime: UTCDateTime(), dict[str, Any]: JSON, list[Any]: JSON}


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    last_login_at: Mapped[datetime | None]
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)  # set by an admin: no sign-in, session ends


class SchemaVersion(Base):
    """How many of db.MIGRATIONS this database has had (one row)."""

    __tablename__ = "schema_version"

    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(Integer)


class Store(Base):
    __tablename__ = "stores"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)  # cannot be changed after creation
    name: Mapped[str] = mapped_column(String(200))                # display name (report heading)
    shop_domain: Mapped[str] = mapped_column(String(255))
    vendor_name: Mapped[str] = mapped_column(String(200))         # exact vendor products must have (step 3)
    api_version: Mapped[str] = mapped_column(String(16), default=DEFAULT_API_VERSION)

    # Admin API access token: from "Connect with Shopify" (token_source "shopify") or pasted by hand ("manual")
    token_encrypted: Mapped[str | None] = mapped_column(Text)
    token_last4: Mapped[str] = mapped_column(String(4), default="")
    token_source: Mapped[str] = mapped_column(String(16), default="")
    # the store's app in Trustads' Shopify Dev Dashboard (custom distribution for this store)
    shopify_client_id: Mapped[str] = mapped_column(String(100), default="")
    client_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    client_secret_last4: Mapped[str] = mapped_column(String(4), default="")
    # expiring offline tokens (apps created from December 2026): 1 h access token, 90-day refresh token
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None]
    refresh_expires_at: Mapped[datetime | None]
    granted_scopes: Mapped[str] = mapped_column(String(500), default="")
    connected_at: Mapped[datetime | None]
    connected_by: Mapped[str] = mapped_column(String(320), default="")  # email, or "Shopify install link"

    rules: Mapped[dict[str, Any]] = mapped_column(default=dict)   # same shape as config/rules/*.json
    rules_template: Mapped[str] = mapped_column(String(200), default="")  # file the rules were copied from
    banned_word_languages: Mapped[list[Any] | None]               # None = every language
    image_quality: Mapped[dict[str, Any]] = mapped_column(default=dict)   # ImageQualityConfig fields
    brand_detector: Mapped[str] = mapped_column(String(32), default="stub")  # stub | google_vision
    brand_settings: Mapped[dict[str, Any]] = mapped_column(default=dict)  # logo scores, watchlist

    daily_activation_limit: Mapped[int] = mapped_column(Integer, default=DEFAULT_DAILY_LIMIT)
    run_time: Mapped[str] = mapped_column(String(5), default=DEFAULT_RUN_TIME)  # HH:MM in `timezone`
    timezone: Mapped[str] = mapped_column(String(64), default=DEFAULT_TIMEZONE)
    mode: Mapped[str] = mapped_column(String(16), default=MODE_APPROVE)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    # Per-store job lock: set atomically (UPDATE ... WHERE running_run_id IS NULL) by the job runner.
    running_run_id: Mapped[int | None] = mapped_column(Integer)

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))


class Run(Base):
    """One job (a dry run or an apply) and the report it produced."""

    __tablename__ = "runs"
    __table_args__ = (Index("ix_runs_store_created", "store_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"))
    kind: Mapped[str] = mapped_column(String(16))      # dry_run | apply
    trigger: Mapped[str] = mapped_column(String(32))   # manual | schedule | auto_after_schedule
    status: Mapped[str] = mapped_column(String(16), default=STATUS_QUEUED)
    requested_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))  # None = scheduler
    source_run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"))     # apply: the dry run it applied

    report: Mapped[dict[str, Any] | None]
    audited: Mapped[int | None]
    would_activate: Mapped[int | None]
    blocked: Mapped[int | None]
    flagged: Mapped[int | None]
    activated: Mapped[int | None]  # apply runs: products set ACTIVE

    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))  # dry runs: who approved it
    approved_at: Mapped[datetime | None]

    error: Mapped[str] = mapped_column(Text, default="")  # always passed through tokens.mask()
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class Activation(Base):
    """One product set ACTIVE by the app. Counted per store per local day for the daily limit."""

    __tablename__ = "activations"
    __table_args__ = (Index("ix_activations_store_day", "store_id", "local_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"))
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"))
    product_id: Mapped[str] = mapped_column(String(255))
    product_title: Mapped[str] = mapped_column(String(500), default="")
    activated_at: Mapped[datetime] = mapped_column(default=utcnow)
    local_date: Mapped[date] = mapped_column(Date)  # the day in the store's time zone


class BannedWord(Base):
    __tablename__ = "banned_words"
    __table_args__ = (UniqueConstraint("language", "term", name="uq_banned_word"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    language: Mapped[str] = mapped_column(String(16))
    term: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))


class Secret(Base):
    """App-wide encrypted secrets. For now only the Google Vision API key."""

    __tablename__ = "secrets"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    value_encrypted: Mapped[str] = mapped_column(Text)
    last4: Mapped[str] = mapped_column(String(4), default="")
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))


class AuditLog(Base):
    """Who did what. `details` never holds a secret (a token change is logged as 'token replaced')."""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_at", "at"), Index("ix_audit_store", "store_id"))

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(default=utcnow)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))  # None = scheduler / not signed in
    email: Mapped[str] = mapped_column(String(320), default="")         # also kept for denied sign-ins
    action: Mapped[str] = mapped_column(String(64))
    store_id: Mapped[int | None] = mapped_column(ForeignKey("stores.id"))
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"))
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)
    ip: Mapped[str] = mapped_column(String(64), default="")
