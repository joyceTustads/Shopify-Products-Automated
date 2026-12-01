"""Google sign-in: only verified @trustads.digital Workspace accounts; sessions, CSRF, audit log, headers."""

from __future__ import annotations

import logging
import socket

import httpx
import pytest
from sqlalchemy import select

from shopify_audit.web.auth import identity_problem
from shopify_audit.web.logs import install_log_masking
from shopify_audit.web.models import AuditLog, User
from tests.web_support import ADMIN, DOMAIN, EMPLOYEE, claims, csrf, login


def audit_rows(web_db, action=None):
    with web_db() as s:
        q = select(AuditLog).order_by(AuditLog.id)
        if action:
            q = q.where(AuditLog.action == action)
        return s.scalars(q).all()


def signed_in(client) -> bool:
    r = client.get("/", follow_redirects=False)
    return r.status_code == 200


# --------------------------------------------------------------------------------- domain restriction

def test_allowed_account_signs_in(client, google, web_db):
    r = login(client, google)
    assert r.status_code == 200 and r.url.path == "/"
    assert EMPLOYEE in r.text
    with web_db() as s:
        user = s.scalar(select(User).where(User.email == EMPLOYEE))
        assert user is not None and user.last_login_at is not None
    rows = audit_rows(web_db, "login")
    assert len(rows) == 1 and rows[0].email == EMPLOYEE and rows[0].user_id == user.id


@pytest.mark.parametrize("email,over,reason_part", [
    ("someone@gmail.com", {"hd": None}, "not an @trustads.digital"),
    ("someone@gmail.com", {"hd": DOMAIN}, "not an @trustads.digital"),
    (f"x@{DOMAIN}.evil.com", {}, "not an @trustads.digital"),
    (f"x@evil{DOMAIN}", {}, "not an @trustads.digital"),
    (f"x@sub.{DOMAIN}", {"hd": DOMAIN}, "not an @trustads.digital"),
    (f"x@{DOMAIN}", {"hd": "other.com"}, "Workspace of another domain"),
    (f"x@{DOMAIN}", {"email_verified": False}, "not verified"),
    (f"x@{DOMAIN}", {"email_verified": None}, "not verified"),
    ("", {"hd": DOMAIN}, "did not return an email"),
])
def test_other_accounts_are_denied(client, google, web_db, email, over, reason_part):
    over = {k: v for k, v in over.items()}
    google.userinfo = claims(email or f"x@{DOMAIN}", **over)
    if not email:
        google.userinfo["email"] = ""
    for k, v in over.items():
        if v is None:
            google.userinfo.pop(k, None)
    r = client.get("/auth/google")
    assert r.url.path == "/login"
    assert f"Only Google accounts with a verified @{DOMAIN} email address can sign in" in r.text
    assert not signed_in(client)
    with web_db() as s:
        assert s.scalars(select(User)).all() == []
    denied = audit_rows(web_db, "login_denied")
    assert len(denied) == 1 and reason_part in denied[0].details["reason"]
    assert denied[0].email == email.lower()
    assert audit_rows(web_db, "login") == []


def test_email_case_is_normalized(client, google, web_db):
    r = login(client, google, "Ana@TrustAds.Digital", hd="trustads.digital")
    assert r.url.path == "/"
    with web_db() as s:
        assert s.scalar(select(User)).email == EMPLOYEE


def test_identity_problem_accepts_string_true():
    assert identity_problem(claims(EMPLOYEE, email_verified="true"), DOMAIN) is None


def test_personal_google_account_with_a_company_address_signs_in(client, google, web_db):
    """trustads.digital isn't on Google Workspace: Google sends no hd claim, a verified email is enough."""
    r = login(client, google, EMPLOYEE, hd=None)
    assert r.url.path == "/" and EMPLOYEE in r.text
    assert "hd" not in google.redirect_kwargs


def test_old_workspace_setting_is_ignored(web_settings, google, tmp_path, monkeypatch, caplog):
    """A leftover REQUIRE_GOOGLE_WORKSPACE line in .env must not lock anyone out."""
    import logging
    from fastapi.testclient import TestClient
    from shopify_audit.web.app import create_app
    from shopify_audit.web.db import make_engine
    monkeypatch.setenv("REQUIRE_GOOGLE_WORKSPACE", "true")
    with caplog.at_level(logging.WARNING):
        app = create_app(web_settings, engine=make_engine(f"sqlite:///{tmp_path / 's.db'}"), oauth_client=google,
                         start_scheduler=False)
    assert "REQUIRE_GOOGLE_WORKSPACE is no longer used" in caplog.text
    with TestClient(app, base_url="https://testserver") as c:
        assert login(c, google, EMPLOYEE, hd=None).url.path == "/"


def test_callback_code_is_not_in_the_access_log(caplog):
    import logging
    install_log_masking()
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET",
                                                 "/auth/callback?state=abc&code=4%2F0AUn6Hsecretcode", "1.1", 303)
    assert "secretcode" not in caplog.text and "state=abc" not in caplog.text
    assert "/auth/callback?(hidden)" in caplog.text


def test_google_error_is_logged_and_shown(client, google, web_db):
    google.error = "access_denied"
    r = client.get("/auth/google")
    assert r.url.path == "/login" and "did not complete" in r.text
    assert not signed_in(client)
    assert "access_denied" in audit_rows(web_db, "login_failed")[0].details["reason"]


def test_callback_without_matching_state_is_refused(client, google, web_db):
    google.userinfo = claims()
    r = client.get("/auth/callback?state=forged&code=x")
    assert r.url.path == "/login"
    assert not signed_in(client)


def test_session_is_dropped_if_email_no_longer_allowed(client, google, web_db):
    login(client, google)
    assert signed_in(client)
    with web_db() as s:
        s.scalar(select(User)).email = "ana@gmail.com"
        s.commit()
    assert not signed_in(client)


# ------------------------------------------------------------------------------------- session & pages

def test_pages_need_sign_in_and_return_after_login(client, google):
    r = client.get("/?tab=x", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = login(client, google)
    assert r.url.path == "/" and r.url.query == b"tab=x"


@pytest.mark.parametrize("value,expected", [
    ("/stores/demo?x=1", "/stores/demo?x=1"),
    ("//evil.com/path", None),
    ("/\\evil.com", None),
    ("https://evil.com/", None),
    ("evil.com", None),
    (None, None),
    (5, None),
])
def test_post_login_redirect_must_be_local(value, expected):
    from shopify_audit.web.deps import safe_next
    assert safe_next(value) == expected


def test_login_page_redirects_when_signed_in(client, google):
    login(client, google)
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_session_cookie_flags(client, google):
    r = client.get("/auth/google", follow_redirects=False)
    google.userinfo = claims()
    r = client.get(r.headers["location"], follow_redirects=False)
    cookie = r.headers["set-cookie"].lower()
    assert "audit_session=" in cookie
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie


def test_admin_badge_only_for_admins(client, google):
    r = login(client, google)
    assert 'class="badge admin"' not in r.text
    client.post("/logout", data={"csrf_token": csrf(client)})
    r = login(client, google, ADMIN)
    assert 'class="badge admin"' in r.text


def test_logout_needs_csrf_and_is_logged(client, google, web_db):
    login(client, google)
    r = client.post("/logout", data={}, follow_redirects=False)
    assert r.status_code == 403
    assert signed_in(client)
    r = client.post("/logout", data={"csrf_token": csrf(client)})
    assert r.url.path == "/login" and "signed out" in r.text
    assert not signed_in(client)
    assert len(audit_rows(web_db, "logout")) == 1


def test_csrf_token_from_another_session_is_refused(web_app, google):
    from fastapi.testclient import TestClient
    with TestClient(web_app, base_url="https://testserver") as a, TestClient(web_app, base_url="https://testserver") as b:
        login(a, google)
        login(b, google)
        token_a = csrf(a)
        r = b.post("/logout", data={"csrf_token": token_a}, follow_redirects=False)
        assert r.status_code == 403


def test_security_headers(client):
    r = client.get("/login")
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"
    assert "max-age" in r.headers["strict-transport-security"]


def test_real_google_client_is_built_without_network(web_settings):
    from shopify_audit.web.app import create_app
    from shopify_audit.web.db import make_engine
    app = create_app(web_settings, engine=make_engine("sqlite://"))  # the socket guard would fail any fetch
    assert app.state.oauth.client_id == web_settings.google_client_id


def test_healthz_and_no_api_docs(client):
    assert client.get("/healthz").text == "ok"
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_unknown_page_is_404_page(client, google):
    login(client, google)
    r = client.get("/nope")
    assert r.status_code == 404 and "Not found" in r.text


# ------------------------------------------------------------------------------------- safety nets

def test_network_guard_still_blocks_external_connections():
    with pytest.raises(RuntimeError, match="disabled"):
        socket.create_connection(("accounts.google.com", 443))
    s = socket.socket()
    try:
        with pytest.raises(RuntimeError, match="disabled"):
            s.connect(("127.0.0.1", 5432))
        with pytest.raises(RuntimeError, match="disabled"):
            s.connect_ex(("10.0.0.1", 443))
    finally:
        s.close()
    with pytest.raises(Exception):
        httpx.get("https://accounts.google.com")


def test_log_masking_covers_args_and_tracebacks(caplog):
    from shopify_audit import tokens
    secret = "decrypted-secret-value-4242"
    tokens.remember(secret)
    install_log_masking()
    log = logging.getLogger("uvicorn.error")
    with caplog.at_level(logging.INFO):
        log.info("token %s for %s (%d)", secret, "store", 3)
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET", "/x", "1.1", 200)
        try:
            raise ValueError(f"bad {secret}")
        except ValueError:
            log.exception("crash")
    assert secret not in caplog.text
    access = [r for r in caplog.records if r.name == "uvicorn.access"][0]
    assert len(access.args) == 5 and access.args[4] == 200  # uvicorn's formatter unpacks these
