"""Connect a store with Shopify (OAuth authorization code grant, offline access).

Each client store has its own app in Trustads' Shopify Dev Dashboard (custom distribution for that store;
Shopify only allows custom apps on stores of one organization). The store's row keeps that app's Client ID
and encrypted Client secret; this module turns an approval in Shopify into an encrypted access token.

Two ways in, both ending at /shopify/callback:
- an employee clicks "Connect with Shopify" on the store page (/stores/<slug>/shopify/connect);
- someone opens the app's install link from the Dev Dashboard; Shopify sends them to /shopify/install.
Every request from Shopify is checked with the app's HMAC signature, and the callback must carry the one-time
`state` this browser was given. The person approving in Shopify needs no account in this app.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..tokens import mask, remember
from . import audit
from .crypto import Crypto, last4
from .deps import current_user, flash, get_db
from .models import Store, User, utcnow
from .templating import render

# Admin API access the pipeline needs: products, sales channels (publications), URL redirects
SCOPES = ["read_products", "write_products", "read_publications", "write_publications",
          "read_online_store_navigation", "write_online_store_navigation"]
INSTALL_PATH = "/shopify/install"    # the app's "App URL" in the Dev Dashboard
CALLBACK_PATH = "/shopify/callback"  # the app's "Allowed redirection URL"
SHOP_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-]*\.myshopify\.com$")
STATE_TTL = 15 * 60          # seconds between leaving for Shopify and coming back
MAX_SIGNED_AGE = 24 * 3600   # a signed request from Shopify older than this is refused
VIA_INSTALL_LINK = "Shopify install link"

router = APIRouter()


def missing_scopes(granted: str) -> list[str]:
    have = {s.strip() for s in granted.split(",") if s.strip()}
    # write_x implies read_x on Shopify
    have |= {"read_" + s[len("write_"):] for s in have if s.startswith("write_")}
    return [s for s in SCOPES if s not in have]


def valid_shop(shop: str) -> bool:
    return bool(SHOP_RE.match(shop or ""))


def verify_hmac(params: list[tuple[str, str]], secret: str) -> bool:
    """Shopify signs its redirects: HMAC-SHA256 (hex) over the other query parameters, sorted, joined with &."""
    given = next((v for k, v in params if k == "hmac"), "")
    message = "&".join(f"{k}={v}" for k, v in sorted((k, v) for k, v in params if k not in ("hmac", "signature")))
    expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return bool(given) and hmac.compare_digest(expected, given)


def signed_recently(params: dict[str, str], now: float | None = None) -> bool:
    try:
        ts = int(params.get("timestamp", ""))
    except ValueError:
        return False
    return abs((now or time.time()) - ts) <= MAX_SIGNED_AGE


def authorize_url(shop: str, client_id: str, redirect_uri: str, state: str) -> str:
    # no grant_options[]=per-user: an offline token that isn't tied to the person who approves
    query = urlencode({"client_id": client_id, "scope": ",".join(SCOPES), "redirect_uri": redirect_uri,
                       "state": state})
    return f"https://{shop}/admin/oauth/authorize?{query}"


# ------------------------------------------------------------------------------------- token endpoint

class ShopifyOAuthError(RuntimeError):
    """Shopify refused or couldn't be reached. The message never holds a secret."""


@dataclass
class TokenSet:
    access_token: str
    scope: str = ""
    expires_in: int | None = None                # seconds; None = the token doesn't expire
    refresh_token: str | None = None
    refresh_token_expires_in: int | None = None


class ShopifyOAuth:
    """Shopify's token endpoint (https://{shop}/admin/oauth/access_token). Tests pass an httpx client with a
    MockTransport; nothing else in the app talks to it."""

    def __init__(self, http: httpx.Client | None = None):
        self.http = http or httpx.Client(timeout=30)

    def exchange_code(self, shop: str, client_id: str, client_secret: str, code: str) -> TokenSet:
        # expiring=1: apps created from December 2026 must use expiring offline tokens (1 h, 90-day refresh)
        return self._token(shop, {"client_id": client_id, "client_secret": client_secret, "code": code,
                                  "expiring": "1"})

    def refresh(self, shop: str, client_id: str, client_secret: str, refresh_token: str) -> TokenSet:
        return self._token(shop, {"client_id": client_id, "client_secret": client_secret,
                                  "grant_type": "refresh_token", "refresh_token": refresh_token})

    def _token(self, shop: str, form: dict[str, str]) -> TokenSet:
        if not valid_shop(shop):
            raise ShopifyOAuthError("not a *.myshopify.com domain")
        remember(form["client_secret"])
        try:
            r = self.http.post(f"https://{shop}/admin/oauth/access_token", data=form,
                               headers={"Accept": "application/json"})
        except httpx.HTTPError as e:
            raise ShopifyOAuthError(f"could not reach Shopify ({type(e).__name__})") from None
        if r.status_code != 200:
            raise ShopifyOAuthError(mask(f"Shopify refused the token request (HTTP {r.status_code}): {r.text[:200]}"))
        try:
            body: dict[str, Any] = r.json()
        except ValueError:
            raise ShopifyOAuthError("Shopify's answer was not JSON") from None
        token = str(body.get("access_token") or "")
        if not token:
            raise ShopifyOAuthError("Shopify's answer had no access token")
        remember(token)
        refresh = body.get("refresh_token") or None
        if refresh:
            remember(str(refresh))
        return TokenSet(access_token=token, scope=str(body.get("scope") or ""),
                        expires_in=_int_or_none(body.get("expires_in")), refresh_token=refresh,
                        refresh_token_expires_in=_int_or_none(body.get("refresh_token_expires_in")))


def _int_or_none(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def save_tokens(store: Store, tokens: TokenSet, crypto: Crypto, now=None) -> None:  # noqa: ANN001
    """Store a token set (from connecting or from a refresh) encrypted on the store row."""
    now = now or utcnow()
    store.token_encrypted = crypto.encrypt(tokens.access_token)
    store.token_last4 = last4(tokens.access_token)
    store.token_source = "shopify"
    store.token_expires_at = now + timedelta(seconds=tokens.expires_in) if tokens.expires_in else None
    if tokens.refresh_token:
        store.refresh_token_encrypted = crypto.encrypt(tokens.refresh_token)
        store.refresh_expires_at = (now + timedelta(seconds=tokens.refresh_token_expires_in)
                                    if tokens.refresh_token_expires_in else None)
    elif tokens.expires_in is None:  # a non-expiring token: nothing to refresh
        store.refresh_token_encrypted = None
        store.refresh_expires_at = None
    if tokens.scope:
        store.granted_scopes = tokens.scope


# --------------------------------------------------------------------------------------------- routes

def _callback_url(request: Request) -> str:
    return str(request.base_url).rstrip("/") + CALLBACK_PATH


def _start(request: Request, store: Store, by: str) -> RedirectResponse:
    state = secrets.token_urlsafe(24)
    request.session["shopify_oauth"] = {"state": state, "store_id": store.id, "at": int(time.time()), "by": by}
    return RedirectResponse(authorize_url(store.shop_domain, store.shopify_client_id, _callback_url(request), state),
                            status_code=303)


def _ready_to_connect(request: Request, store: Store) -> str | None:
    if request.app.state.runner.fixtures is not None:
        return "Demo mode (APP_FIXTURES_DIR): stores use the offline demo store and aren't connected to Shopify."
    if not (store.shopify_client_id and store.client_secret_encrypted):
        return "Add the Shopify app's Client ID and Client secret to this store first (Edit)."
    return None


@router.get("/stores/{slug}/shopify/connect")
def connect(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = db.scalar(select(Store).where(Store.slug == slug))
    if store is None:
        raise HTTPException(404, f"No store '{slug}'.")
    problem = _ready_to_connect(request, store)
    if problem:
        flash(request, problem, "error")
        return RedirectResponse(f"/stores/{slug}", status_code=303)
    return _start(request, store, user.email)


@router.get(INSTALL_PATH)
def install(request: Request, db: Session = Depends(get_db)):
    """Shopify sends people here after they open the app's install link (the app's "App URL")."""
    params = list(request.query_params.multi_items())
    shop = request.query_params.get("shop", "")
    if not valid_shop(shop):
        raise HTTPException(400, "This page is opened by Shopify when the app is installed.")
    store = db.scalar(select(Store).where(Store.shop_domain == shop.lower()))
    if store is None or not store.client_secret_encrypted:
        raise HTTPException(404, f"{shop} isn't set up in the listing audit app yet. Add the store there with its "
                                 "Shopify app's Client ID and Client secret, then open the install link again.")
    secret = request.app.state.crypto.decrypt(store.client_secret_encrypted)
    if not verify_hmac(params, secret) or not signed_recently(dict(params)):
        audit.record(db, "shopify_connect_refused", store_id=store.id, request=request,
                     details={"reason": "install request without a valid Shopify signature"})
        db.commit()
        raise HTTPException(400, "This request doesn't carry a valid Shopify signature. Open the install link again.")
    problem = _ready_to_connect(request, store)
    if problem:
        raise HTTPException(409, problem)
    user = db.get(User, request.session.get("user_id")) if isinstance(request.session.get("user_id"), int) else None
    return _start(request, store, user.email if user else VIA_INSTALL_LINK)


@router.get(CALLBACK_PATH)
def callback(request: Request, db: Session = Depends(get_db)):
    params = list(request.query_params.multi_items())
    q = dict(params)
    pending = request.session.pop("shopify_oauth", None) or {}
    if (not pending or not secrets.compare_digest(str(pending.get("state", "")), q.get("state", ""))
            or time.time() - int(pending.get("at", 0)) > STATE_TTL):
        raise HTTPException(400, "This connection attempt expired or didn't start here. Start again from the "
                                 "store page (Connect with Shopify) or open the install link again.")
    store = db.get(Store, pending.get("store_id"))
    if store is None or q.get("shop", "").lower() != store.shop_domain or not store.client_secret_encrypted:
        raise HTTPException(400, "Shopify answered for a different store than the one being connected.")
    crypto: Crypto = request.app.state.crypto
    secret = crypto.decrypt(store.client_secret_encrypted)
    by = str(pending.get("by") or "")
    signed_in = isinstance(request.session.get("user_id"), int)
    if not verify_hmac(params, secret) or not signed_recently(q):
        audit.record(db, "shopify_connect_refused", store_id=store.id, email=by, request=request,
                     details={"reason": "callback without a valid Shopify signature"})
        db.commit()
        raise HTTPException(400, "Shopify's answer didn't carry a valid signature. Nothing was saved.")
    if "error" in q or not q.get("code"):
        audit.record(db, "shopify_connect_failed", store_id=store.id, email=by, request=request,
                     details={"reason": q.get("error_description") or q.get("error") or "no code"})
        db.commit()
        return _finish(request, store, signed_in, ok=False, message="The connection was not approved in Shopify.")
    try:
        tokens = request.app.state.shopify_oauth.exchange_code(store.shop_domain, store.shopify_client_id, secret,
                                                               q["code"])
    except ShopifyOAuthError as e:
        audit.record(db, "shopify_connect_failed", store_id=store.id, email=by, request=request,
                     details={"reason": str(e)})
        db.commit()
        return _finish(request, store, signed_in, ok=False, message=f"Shopify didn't give an access token: {e}")
    save_tokens(store, tokens, crypto)
    store.connected_at = utcnow()
    store.connected_by = by
    missing = missing_scopes(store.granted_scopes)
    audit.record(db, "shopify_connected", store_id=store.id, email=by, request=request,
                 details={"scopes": store.granted_scopes, "missing_scopes": missing,
                          "expiring_token": tokens.expires_in is not None})
    db.commit()
    message = f"{store.name} is connected with Shopify."
    if missing:
        message += f" Shopify did not grant {', '.join(missing)}: add these scopes to the app and connect again."
    return _finish(request, store, signed_in, ok=not missing, message=message)


def _finish(request: Request, store: Store, signed_in: bool, ok: bool, message: str):
    if signed_in:
        flash(request, message, "ok" if ok else "error")
        return RedirectResponse(f"/stores/{store.slug}", status_code=303)
    # the store owner approved from the install link and has no account in this app
    return render(request, "error.html", status_code=200 if ok else 400,
                  title="Connected" if ok else "Not connected", message=message + " You can close this page.")
