"""Database engine and sessions. SQLite by default, Postgres (psycopg 3) in production.

Never log the database URL: a Postgres URL holds a password.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import Connection, Engine, create_engine, event, insert, inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from .models import Base, SchemaVersion

log = logging.getLogger(__name__)


def normalize_database_url(url: str) -> str:
    """Render and Heroku hand out postgres:// URLs; SQLAlchemy needs postgresql+psycopg://."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def make_engine(url: str) -> Engine:
    url = normalize_database_url(url)
    if not url.startswith("sqlite"):
        return create_engine(url, pool_pre_ping=True)

    database = make_url(url).database
    in_memory = not database or database == ":memory:"
    if in_memory:
        # one shared connection, so every session and thread sees the same in-memory database
        engine = create_engine(url, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    else:
        Path(database).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        if not in_memory:
            cur.execute("PRAGMA journal_mode=WAL")  # readers don't block the background jobs' writes
            cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

    return engine


# Changes to tables that already exist in a deployed database, in order. create_all() creates new tables
# (with all their columns) by itself; anything else (add a column to an existing table, add an index, change
# data) gets a function here that receives a Connection, e.g.
#     lambda c: c.execute(text("ALTER TABLE stores ADD COLUMN notes TEXT DEFAULT ''"))
# Append only: never edit, reorder or remove a migration that has shipped. Also add the change to models.py.
def _add_users_blocked(conn: Connection) -> None:
    # users existed before `blocked` (and before schema_version); a database made by the first release
    # with schema_version already has the column
    if "blocked" not in {c["name"] for c in inspect(conn).get_columns("users")}:
        conn.execute(text("ALTER TABLE users ADD COLUMN blocked BOOLEAN NOT NULL DEFAULT FALSE"))


def add_missing_columns(conn: Connection, table: str, names: list[str]) -> None:
    """Add model columns that an existing table lacks (nullable, with the model's simple default as the
    database default so existing rows get it too). Works on SQLite and Postgres."""
    existing = {c["name"] for c in inspect(conn).get_columns(table)}
    model = Base.metadata.tables[table]
    for name in names:
        if name in existing:
            continue
        col = model.columns[name]
        sql = f"ALTER TABLE {table} ADD COLUMN {name} {col.type.compile(dialect=conn.dialect)}"
        default = getattr(col.default, "arg", None)
        if isinstance(default, bool):
            sql += f" DEFAULT {'TRUE' if default else 'FALSE'}"
        elif isinstance(default, (int, float)):
            sql += f" DEFAULT {default}"
        elif isinstance(default, str):
            sql += " DEFAULT '" + default.replace("'", "''") + "'"
        conn.execute(text(sql))


def _add_shopify_connection(conn: Connection) -> None:
    add_missing_columns(conn, "stores", [
        "token_source", "shopify_client_id", "client_secret_encrypted", "client_secret_last4",
        "refresh_token_encrypted", "token_expires_at", "refresh_expires_at", "granted_scopes", "connected_at",
        "connected_by"])
    # tokens saved before this release were pasted by hand
    conn.execute(text("UPDATE stores SET token_source = 'manual' "
                      "WHERE token_encrypted IS NOT NULL AND (token_source IS NULL OR token_source = '')"))


MIGRATIONS: list[Callable[[Connection], None]] = [_add_users_blocked, _add_shopify_connection]


def init_db(engine: Engine, migrations: list[Callable[[Connection], None]] | None = None) -> None:
    """Create missing tables, then run the migrations this database hasn't had yet."""
    migrations = MIGRATIONS if migrations is None else migrations
    # a database deployed before schema_version existed has tables but no version row: it starts at 0
    existed = inspect(engine).has_table("users")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        current = conn.execute(select(SchemaVersion.version).where(SchemaVersion.id == 1)).scalar()
        if current is None:
            # a new database: create_all just built the latest schema
            current = 0 if existed else len(migrations)
            conn.execute(insert(SchemaVersion).values(id=1, version=current))
    for number in range(current, len(migrations)):
        with engine.begin() as conn:  # one transaction per migration, together with its version bump
            migrations[number](conn)
            conn.execute(update(SchemaVersion).where(SchemaVersion.id == 1).values(version=number + 1))
        log.info("database migration %d of %d applied", number + 1, len(migrations))


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)
