"""Google sign-in. Only Google accounts whose email address is at ALLOWED_EMAIL_DOMAIN and verified by Google
get a session. If Google reports a Workspace domain ('hd' claim) it must be the same domain; with
REQUIRE_GOOGLE_WORKSPACE=true the account must be a Workspace account of that domain. Every sign-in, denial and
sign-out is audit-logged."""

from __future__ import annotations

from typing import Any

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit
from .deps import csrf_token, flash, get_db, safe_next
from .models import User, utcnow
from .settings import Settings
from .templating import render

GOOGLE_DISCOVERY_URL = "https://accounts.google.com/.well-known/openid-configuration"

router = APIRouter()


def google_client(settings: Settings) -> Any:
    """Authlib's Google OpenID Connect client. It validates the ID token (signature, issuer, audience,
    expiry, nonce) and returns its claims as token['userinfo']."""
    oauth = OAuth()
    oauth.register(
        name="google",
        server_metadata_url=GOOGLE_DISCOVERY_URL,
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        client_kwargs={"scope": "openid email profile"},
    )
    return oauth.create_client("google")


def identity_problem(info: dict[str, Any], domain: str, require_workspace: bool = False) -> str | None:
    """None if this Google identity may sign in, otherwise the reason (for the audit log)."""
    email = str(info.get("email") or "").strip().lower()
    if not email:
        return "Google did not return an email address"
    if info.get("email_verified") not in (True, "true"):
        return "email address is not verified by Google"
    local, at, email_domain = email.rpartition("@")
    if not at or not local or email_domain != domain:
        return f"email is not an @{domain} address"
    hd = str(info.get("hd") or "").strip().lower()
    if hd and hd != domain:
        return f"Google account belongs to the Workspace of another domain (hd claim is '{hd}')"
    if require_workspace and hd != domain:
        return f"not a Google Workspace account of {domain} (REQUIRE_GOOGLE_WORKSPACE is on; hd claim is '{hd}')"
    return None


@router.get("/login")
def login_page(request: Request):
    if isinstance(request.session.get("user_id"), int):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html")


@router.get("/auth/google")
async def auth_google(request: Request):
    settings: Settings = request.app.state.settings
    redirect_uri = str(request.url_for("auth_callback"))
    extra = {"prompt": "select_account"}
    if settings.require_google_workspace:
        # hd only pre-selects the right account in Google's chooser; the real check is in the callback
        extra["hd"] = settings.allowed_email_domain
    return await request.app.state.oauth.authorize_redirect(request, redirect_uri, **extra)


@router.get("/auth/callback", name="auth_callback")
async def auth_callback(request: Request, db: Session = Depends(get_db)):
    settings: Settings = request.app.state.settings
    domain = settings.allowed_email_domain
    try:
        token = await request.app.state.oauth.authorize_access_token(request)
    except OAuthError as e:
        audit.record(db, "login_failed", details={"reason": f"Google sign-in error: {e.error}"}, request=request)
        db.commit()
        flash(request, "Google sign-in did not complete. Please try again.", "error")
        return RedirectResponse("/login", status_code=303)

    info = token.get("userinfo") or {}
    email = str(info.get("email") or "").strip().lower()
    problem = identity_problem(info, domain, settings.require_google_workspace)
    if problem:
        audit.record(db, "login_denied", email=email, details={"reason": problem}, request=request)
        db.commit()
        request.session.pop("user_id", None)
        flash(request, f"Only Google accounts with a verified @{domain} email address can sign in."
                       + (f" You signed in as {email}." if email else ""), "error")
        return RedirectResponse("/login", status_code=303)

    user = db.scalar(select(User).where(User.email == email))
    if user is not None and user.blocked:
        audit.record(db, "login_denied", email=email, details={"reason": "blocked by an admin"}, request=request)
        db.commit()
        request.session.pop("user_id", None)
        flash(request, "Your access to this app was removed by an admin.", "error")
        return RedirectResponse("/login", status_code=303)
    if user is None:
        user = User(email=email)
        db.add(user)
    user.name = str(info.get("name") or "")[:200]
    user.last_login_at = utcnow()
    db.flush()
    audit.record(db, "login", user=user, request=request)
    db.commit()

    next_url = safe_next(request.session.get("next"))
    request.session.clear()  # new session on sign-in (no session fixation)
    request.session["user_id"] = user.id
    csrf_token(request)
    return RedirectResponse(next_url or "/", status_code=303)


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    uid = request.session.get("user_id")
    user = db.get(User, uid) if isinstance(uid, int) else None
    if user is not None:
        audit.record(db, "logout", user=user, request=request)
        db.commit()
    request.session.clear()
    flash(request, "You are signed out.")
    return RedirectResponse("/login", status_code=303)
