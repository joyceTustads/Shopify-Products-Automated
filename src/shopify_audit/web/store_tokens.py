"""The current Admin API token for one store, renewed automatically.

Shopify's expiring offline tokens (apps created from December 2026) last 1 hour; their refresh token lasts
90 days and is replaced at each renewal. StoreTokens is handed to the GraphQL client as its token function:
it is asked before every Admin API call, renews the token when less than RENEW_MARGIN is left, and saves the
new tokens (encrypted) at once. Only one job runs per store at a time, so renewals never race.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from .crypto import Crypto
from .models import Store, utcnow
from .shopify_oauth import ShopifyOAuth, ShopifyOAuthError, save_tokens

log = logging.getLogger(__name__)

RENEW_MARGIN = timedelta(minutes=5)


class ConnectionLapsed(RuntimeError):
    """The store must be connected with Shopify again. The message says so in plain words."""


def connection_problem(store: Store, now: datetime | None = None) -> str | None:
    """Why this store's Shopify access can't be used (None = fine)."""
    now = now or utcnow()
    if not store.token_encrypted:
        return f"Store '{store.name}' isn't connected with Shopify yet. Click Connect with Shopify on the store page."
    if store.token_source == "shopify" and store.token_expires_at and store.token_expires_at - RENEW_MARGIN <= now:
        if not store.refresh_token_encrypted or (store.refresh_expires_at and store.refresh_expires_at <= now):
            return (f"Shopify access for '{store.name}' has lapsed (Shopify ends it after 90 days without use). "
                    "Click Connect with Shopify on the store page.")
    return None


class StoreTokens:
    def __init__(self, db: sessionmaker[Session], crypto: Crypto, oauth: ShopifyOAuth, store_id: int,
                 clock: Callable[[], datetime] = utcnow):
        self.db, self.crypto, self.oauth, self.store_id, self.clock = db, crypto, oauth, store_id, clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at: datetime | None = None

    def __call__(self) -> str:
        with self._lock:
            now = self.clock()
            if self._token and (self._expires_at is None or self._expires_at - RENEW_MARGIN > now):
                return self._token
            with self.db() as s:
                store = s.get(Store, self.store_id)
                problem = connection_problem(store, now)
                if problem:
                    raise ConnectionLapsed(problem)
                if (store.token_source == "shopify" and store.token_expires_at
                        and store.token_expires_at - RENEW_MARGIN <= now):
                    self._renew(s, store, now)
                self._token = self.crypto.decrypt(store.token_encrypted)
                self._expires_at = store.token_expires_at if store.token_source == "shopify" else None
                return self._token

    def _renew(self, s: Session, store: Store, now: datetime) -> None:
        secret = self.crypto.decrypt(store.client_secret_encrypted) if store.client_secret_encrypted else ""
        refresh = self.crypto.decrypt(store.refresh_token_encrypted)
        try:
            tokens = self.oauth.refresh(store.shop_domain, store.shopify_client_id, secret, refresh)
        except ShopifyOAuthError as e:
            raise ConnectionLapsed(f"Could not renew Shopify access for '{store.name}': {e}. "
                                   "Click Connect with Shopify on the store page.") from None
        save_tokens(store, tokens, self.crypto, now)
        s.commit()
        log.info("%s: Shopify access renewed", store.slug)
