"""Request dependencies: database session, signed-in user, admin check, CSRF protection, flash messages."""

from __future__ import annotations

import secrets
from collections.abc import Iterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from .models import User
from .settings import Settings

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


class LoginRequired(Exception):
    """Raised when a page needs a signed-in user; the app redirects to /login."""


def get_db(request: Request) -> Iterator[Session]:
    with request.app.state.db() as session:
        yield session


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get("user_id")
    user = db.get(User, uid) if isinstance(uid, int) else None
    domain = request.app.state.settings.allowed_email_domain
    if user is None or user.blocked or not user.email.endswith("@" + domain):
        request.session.pop("user_id", None)
        if user is not None and user.blocked:
            flash(request, "Your access to this app was removed by an admin.", "error")
        raise LoginRequired()
    request.state.user = user
    return user


def is_admin(request: Request, user: User | None) -> bool:
    return bool(user) and request.app.state.settings.is_admin(user.email)


def require_admin(request: Request, user: User = Depends(current_user)) -> User:
    if not is_admin(request, user):
        raise HTTPException(403, "Only admins can do this.")
    return user


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


async def csrf_protect(request: Request) -> None:
    """Installed on the whole app: every POST must carry the session's CSRF token."""
    if request.method in SAFE_METHODS:
        return
    expected = request.session.get("csrf")
    sent = request.headers.get("x-csrf-token")
    if sent is None and request.headers.get("content-type", "").startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")):
        sent = (await request.form()).get("csrf_token")
    if not expected or not isinstance(sent, str) or not secrets.compare_digest(sent, expected):
        raise HTTPException(403, "This form has expired. Go back, reload the page and try again.")


def flash(request: Request, message: str, level: str = "info") -> None:
    messages = list(request.session.get("flash") or [])
    messages.append([level, message])
    request.session["flash"] = messages[-5:]


def pop_flashes(request: Request) -> list[list[str]]:
    return request.session.pop("flash", None) or []


def safe_next(value: object) -> str | None:
    """Only local paths may be used as a post-login redirect."""
    if isinstance(value, str) and value.startswith("/") and not value.startswith(("//", "/\\")):
        return value
    return None
