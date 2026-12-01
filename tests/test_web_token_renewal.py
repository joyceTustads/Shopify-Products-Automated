"""Expiring Shopify tokens are renewed automatically (also in the middle of a long run). No network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest

from shopify_audit.shopify.client import ShopifyGraphQLClient, WriteError
from shopify_audit.web.models import Run, Store
from shopify_audit.web.runner import JobRunner, StoreNotReady
from shopify_audit.web.shopify_oauth import SCOPES, ShopifyOAuth
from shopify_audit.web.store_tokens import ConnectionLapsed, StoreTokens
from tests.web_support import add_store

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
OLD, NEW = "shpat_" + "01d" * 10, "shpat_" + "9e9" * 10
OLD_REFRESH, NEW_REFRESH = "shprt_" + "01dr" * 8, "shprt_" + "9e9r" * 8
SECRET = "shpss_" + "5ecret" * 6


class FakeRefresh:
    def __init__(self):
        self.calls: list[dict] = []
        self.response = httpx.Response(200, json={
            "access_token": NEW, "scope": ",".join(SCOPES), "expires_in": 3600,
            "refresh_token": NEW_REFRESH, "refresh_token_expires_in": 7776000})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        return self.response


@pytest.fixture
def refresh():
    return FakeRefresh()


@pytest.fixture
def oauth(refresh):
    return ShopifyOAuth(httpx.Client(transport=httpx.MockTransport(refresh)))


def connected_store(web_db, crypto, *, expires_in=timedelta(minutes=30), refresh_left=timedelta(days=60)) -> int:
    return add_store(web_db, token_source="shopify", token_encrypted=crypto.encrypt(OLD), token_last4=OLD[-4:],
                     refresh_token_encrypted=crypto.encrypt(OLD_REFRESH), token_expires_at=NOW + expires_in,
                     refresh_expires_at=NOW + refresh_left, shopify_client_id="c" * 32,
                     client_secret_encrypted=crypto.encrypt(SECRET), granted_scopes=",".join(SCOPES))


def store(web_db, sid) -> Store:
    with web_db() as s:
        return s.get(Store, sid)


# ------------------------------------------------------------------------------------- StoreTokens

def test_valid_token_is_used_without_renewal(web_app, web_db, oauth, refresh):
    sid = connected_store(web_db, web_app.state.crypto)
    tokens = StoreTokens(web_db, web_app.state.crypto, oauth, sid, clock=lambda: NOW)
    assert tokens() == OLD and tokens() == OLD
    assert refresh.calls == []


def test_expiring_token_is_renewed_and_saved(web_app, web_db, oauth, refresh):
    crypto = web_app.state.crypto
    sid = connected_store(web_db, crypto, expires_in=timedelta(minutes=2))   # inside the 5-minute margin
    tokens = StoreTokens(web_db, crypto, oauth, sid, clock=lambda: NOW)
    assert tokens() == NEW
    (call,) = refresh.calls
    assert call["grant_type"] == "refresh_token" and call["refresh_token"] == OLD_REFRESH
    assert call["client_secret"] == SECRET
    st = store(web_db, sid)
    assert crypto.decrypt(st.token_encrypted) == NEW and crypto.decrypt(st.refresh_token_encrypted) == NEW_REFRESH
    assert st.token_expires_at == NOW + timedelta(hours=1) and st.refresh_expires_at == NOW + timedelta(days=90)
    assert tokens() == NEW and len(refresh.calls) == 1   # cached until it nears expiry again


def test_renewal_happens_in_the_middle_of_a_long_run(web_app, web_db, oauth, refresh):
    sid = connected_store(web_db, web_app.state.crypto, expires_in=timedelta(minutes=30))
    now = [NOW]
    tokens = StoreTokens(web_db, web_app.state.crypto, oauth, sid, clock=lambda: now[0])
    assert tokens() == OLD
    now[0] = NOW + timedelta(minutes=50)   # the run is still going
    assert tokens() == NEW and len(refresh.calls) == 1


def test_lapsed_refresh_token_asks_to_connect_again(web_app, web_db, oauth, refresh):
    sid = connected_store(web_db, web_app.state.crypto, expires_in=-timedelta(minutes=1),
                          refresh_left=-timedelta(days=1))
    with pytest.raises(ConnectionLapsed, match="Connect with Shopify"):
        StoreTokens(web_db, web_app.state.crypto, oauth, sid, clock=lambda: NOW)()
    assert refresh.calls == []


def test_refused_renewal_asks_to_connect_again_without_secrets(web_app, web_db, oauth, refresh):
    refresh.response = httpx.Response(401, text=f"invalid refresh token {OLD_REFRESH}")
    sid = connected_store(web_db, web_app.state.crypto, expires_in=timedelta(0))
    with pytest.raises(ConnectionLapsed) as e:
        StoreTokens(web_db, web_app.state.crypto, oauth, sid, clock=lambda: NOW)()
    assert "Connect with Shopify" in str(e.value) and OLD_REFRESH not in str(e.value) and SECRET not in str(e.value)


def test_pasted_token_is_used_as_is(web_app, web_db, oauth, refresh):
    crypto = web_app.state.crypto
    sid = add_store(web_db, token_source="manual", token_encrypted=crypto.encrypt(OLD))
    assert StoreTokens(web_db, crypto, oauth, sid, clock=lambda: NOW)() == OLD and refresh.calls == []


# --------------------------------------------------------------------------------------- the client

def test_client_asks_for_the_token_before_every_call():
    seen, tokens = [], iter(["tok-1-aaaaaaaa", "tok-2-bbbbbbbb"])

    def handler(request):
        seen.append(request.headers["X-Shopify-Access-Token"])
        return httpx.Response(200, json={"data": {"shop": {"name": "x"}}})
    c = ShopifyGraphQLClient("t.myshopify.com", lambda: next(tokens), "2026-10",
                             transport=httpx.MockTransport(handler))
    c.read("{ shop { name } }")
    c.read("{ shop { name } }")
    assert seen == ["tok-1-aaaaaaaa", "tok-2-bbbbbbbb"]


def test_write_is_not_sent_without_a_token():
    sent = []

    def no_token():
        raise ConnectionLapsed("Shopify access lapsed")
    c = ShopifyGraphQLClient("t.myshopify.com", no_token, "2026-10",
                             transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200)))
    with pytest.raises(WriteError, match="not sent"):
        c.write("mutation { x }", {}, "x")
    assert sent == []


# ------------------------------------------------------------------------------------------ runner

def test_dry_run_renews_an_expired_token(web_app, web_db, oauth, refresh, fixture_stores):
    crypto = web_app.state.crypto
    sid = connected_store(web_db, crypto, expires_in=-timedelta(minutes=10))
    seen = []

    def gateway(store, token):
        seen.append(token())
        return fixture_stores.gateway(store, token)
    runner = JobRunner(web_app.state.db, crypto, gateway_factory=gateway, detector_factory=fixture_stores.detector,
                       executor=web_app.state.runner.executor, shopify_oauth=oauth)
    runner.clock = lambda: NOW
    run_id = runner.start(sid, "dry_run", "manual")
    with web_db() as s:
        assert s.get(Run, run_id).status == "succeeded"
    assert seen == [NEW] and crypto.decrypt(store(web_db, sid).token_encrypted) == NEW


def test_lapsed_connection_stops_the_run_with_a_clear_message(web_app, web_db, oauth):
    sid = connected_store(web_db, web_app.state.crypto, expires_in=-timedelta(hours=1),
                          refresh_left=-timedelta(days=2))
    runner = JobRunner(web_app.state.db, web_app.state.crypto, executor=web_app.state.runner.executor,
                       shopify_oauth=oauth)
    runner.clock = lambda: NOW
    with pytest.raises(StoreNotReady, match="has lapsed"):
        runner.start(sid, "dry_run", "manual")
