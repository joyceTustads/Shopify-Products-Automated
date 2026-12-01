"""Blocking people (admins only) and database migrations."""

from __future__ import annotations

import pytest
from sqlalchemy import inspect, select, text

from shopify_audit.web.db import init_db, make_engine
from shopify_audit.web.models import AuditLog, SchemaVersion, User
from tests.web_support import ADMIN, EMPLOYEE, csrf, login


def user_id(web_db, email):
    with web_db() as s:
        return s.scalar(select(User.id).where(User.email == email))


def set_blocked(client, uid, blocked):
    return client.post(f"/users/{uid}/blocked", data={"csrf_token": csrf(client, "/users"), "blocked": blocked})


@pytest.fixture
def two_people(web_app, google):
    """An employee and an admin, each with their own signed-in browser."""
    from fastapi.testclient import TestClient
    with TestClient(web_app, base_url="https://testserver") as emp, \
            TestClient(web_app, base_url="https://testserver") as adm:
        login(emp, google, EMPLOYEE)
        login(adm, google, ADMIN)
        yield emp, adm


def test_blocked_employee_is_signed_out_and_cannot_sign_in(two_people, google, web_db):
    emp, adm = two_people
    assert emp.get("/", follow_redirects=False).status_code == 200
    r = set_blocked(adm, user_id(web_db, EMPLOYEE), "1")
    assert "is blocked" in r.text
    r = emp.get("/")                                   # their open session ends on the next click
    assert r.url.path == "/login" and "access to this app was removed" in r.text
    r = login(emp, google, EMPLOYEE)                   # and they can't sign in again
    assert r.url.path == "/login" and "removed by an admin" in r.text
    with web_db() as s:
        actions = [(a.action, a.details) for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]
    assert ("user_blocked", {"email": EMPLOYEE}) in actions
    assert ("login_denied", {"reason": "blocked by an admin"}) in actions
    set_blocked(adm, user_id(web_db, EMPLOYEE), "0")
    assert login(emp, google, EMPLOYEE).url.path == "/"


def test_only_admins_can_see_people_or_block(two_people, web_db):
    emp, adm = two_people
    assert emp.get("/users").status_code == 403
    assert 'href="/users"' not in emp.get("/").text and 'href="/users"' in adm.get("/").text
    r = emp.post(f"/users/{user_id(web_db, ADMIN)}/blocked", data={"csrf_token": csrf(emp), "blocked": "1"})
    assert r.status_code == 403
    with web_db() as s:
        assert not s.scalar(select(User).where(User.email == ADMIN)).blocked


def test_admins_cannot_block_themselves_or_other_admins(two_people, web_db):
    _, adm = two_people
    r = set_blocked(adm, user_id(web_db, ADMIN), "1")
    assert r.status_code == 400
    with web_db() as s:
        assert not s.scalar(select(User).where(User.email == ADMIN)).blocked


# ------------------------------------------------------------------------------------------- migrations

def test_new_database_starts_at_the_latest_version(tmp_path):
    ran = []
    engine = make_engine(f"sqlite:///{tmp_path / 'new.db'}")
    init_db(engine, migrations=[lambda c: ran.append(1)])
    with engine.connect() as c:
        assert c.execute(select(SchemaVersion.version)).scalar() == 1
    assert ran == []  # create_all already built the current schema


def test_existing_database_runs_only_new_migrations_once(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'old.db'}")
    init_db(engine, migrations=[])                      # deployed with no migrations
    add_column = [lambda c: c.execute(text("ALTER TABLE stores ADD COLUMN notes TEXT DEFAULT ''"))]
    init_db(engine, migrations=add_column)              # next release adds one
    init_db(engine, migrations=add_column)              # restart: not run again
    assert "notes" in {col["name"] for col in inspect(engine).get_columns("stores")}
    with engine.connect() as c:
        assert c.execute(select(SchemaVersion.version)).scalar() == 1


def test_a_failed_migration_leaves_the_version_unchanged(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'bad.db'}")
    init_db(engine, migrations=[])

    def broken(c):
        raise RuntimeError("bad migration")
    with pytest.raises(RuntimeError):
        init_db(engine, migrations=[broken])
    with engine.connect() as c:
        assert c.execute(select(SchemaVersion.version)).scalar() == 0


def test_database_from_before_schema_version_gets_the_blocked_column(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'pre.db'}")
    with engine.begin() as c:  # the users table as the first deployed release made it
        c.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR(320) UNIQUE NOT NULL, "
                       "name VARCHAR(200) NOT NULL, created_at DATETIME NOT NULL, last_login_at DATETIME)"))
        c.execute(text("INSERT INTO users (email, name, created_at) VALUES ('a@x.y', '', '2026-11-30 00:00:00')"))
    init_db(engine)
    assert "blocked" in {col["name"] for col in inspect(engine).get_columns("users")}
    with engine.connect() as c:
        assert c.execute(select(User.blocked)).scalar() is False
    init_db(engine)  # restart: nothing runs again
