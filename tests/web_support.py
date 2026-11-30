"""Helpers and fixtures for the web app tests. No network: Google sign-in is faked."""

from __future__ import annotations

import re
import warnings
from pathlib import Path
from typing import Any

import pytest

with warnings.catch_warnings():
    # Authlib suggests the httpx2 package at import time; httpx works and is the approved dependency.
    # authlib.deprecate installs an "always" filter on import, so ours must come after it.
    import authlib.deprecate  # noqa: F401
    warnings.filterwarnings("ignore", message="The httpx module is deprecated")
    from authlib.integrations.starlette_client import OAuthError
from cryptography.fernet import Fernet
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient

from shopify_audit.web.app import create_app
from shopify_audit.web.db import make_engine
from shopify_audit.web.settings import Settings

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
DOMAIN = "trustads.digital"
ADMIN = f"boss@{DOMAIN}"
EMPLOYEE = f"ana@{DOMAIN}"


def make_settings(**env: str) -> Settings:
    base = {
        "APP_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "SESSION_SECRET": "test-session-secret-" + "x" * 32,
        "GOOGLE_CLIENT_ID": "test-client.apps.googleusercontent.com",
        "GOOGLE_CLIENT_SECRET": "test-client-secret",
        "ALLOWED_EMAIL_DOMAIN": DOMAIN,
        "ADMIN_EMAILS": ADMIN,
        "APP_CONFIG_DIR": str(CONFIG_DIR),
    }
    base.update(env)
    return Settings.from_env(base)


class FakeGoogle:
    """Stands in for Authlib's Google client. Set `userinfo` (the ID-token claims) before signing in."""

    def __init__(self) -> None:
        self.userinfo: dict[str, Any] = {}
        self.error: str | None = None
        self.redirect_kwargs: dict[str, Any] = {}

    async def authorize_redirect(self, request, redirect_uri, **kwargs):  # noqa: ANN001
        self.redirect_kwargs = kwargs
        request.session["_fake_oauth_state"] = "state123"
        return RedirectResponse(f"{redirect_uri}?state=state123&code=fake-code", status_code=302)

    async def authorize_access_token(self, request):  # noqa: ANN001
        if self.error:
            raise OAuthError(error=self.error)
        if request.query_params.get("state") != request.session.pop("_fake_oauth_state", None):
            raise OAuthError(error="mismatching_state")
        return {"access_token": "fake-access-token", "userinfo": dict(self.userinfo)}


def claims(email: str = EMPLOYEE, **over: Any) -> dict[str, Any]:
    domain = email.rpartition("@")[2].lower()
    c = {"email": email, "email_verified": True, "hd": domain, "name": email.split("@")[0].title()}
    c.update(over)
    return c


def login(client: TestClient, google: FakeGoogle, email: str = EMPLOYEE, **over: Any):
    google.userinfo = claims(email, **over)
    return client.get("/auth/google")


_CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def csrf_from(html: str) -> str:
    m = _CSRF_RE.search(html)
    assert m, "no CSRF token in page"
    return m.group(1)


def csrf(client: TestClient, path: str = "/") -> str:
    return csrf_from(client.get(path).text)


@pytest.fixture
def google() -> FakeGoogle:
    return FakeGoogle()


@pytest.fixture
def web_settings() -> Settings:
    return make_settings()


@pytest.fixture
def web_app(web_settings, google):
    engine = make_engine("sqlite://")
    app = create_app(web_settings, engine=engine, oauth_client=google)
    yield app
    engine.dispose()


@pytest.fixture
def client(web_app):
    with TestClient(web_app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def web_db(web_app):
    """Session factory for the app's database."""
    return web_app.state.db
