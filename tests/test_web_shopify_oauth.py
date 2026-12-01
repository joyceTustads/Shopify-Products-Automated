"""Connect with Shopify (OAuth): the employee's button, the install link, and every check on Shopify's answer.
No network: Shopify's token endpoint is an httpx.MockTransport and Shopify's redirects are signed here."""

from __future__ import annotations

import hashlib
import hmac as hmac_lib
import logging
import time
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from shopify_audit.web.logs import install_log_masking
from shopify_audit.web.models import AuditLog, Store
from shopify_audit.web.shopify_oauth import SCOPES, ShopifyOAuth, verify_hmac
from tests.test_web_shopify_connect import CLIENT_ID, CLIENT_SECRET, create
from tests.web_support import login

SHOP = "nordic-wear.myshopify.com"
ACCESS = "shpat_" + "acce55" * 6
REFRESH = "shprt_" + "refre5h" * 5


def sign(params: dict, secret: str = CLIENT_SECRET) -> dict:
    msg = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    return {**params, "hmac": hmac_lib.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()}


class FakeShopifyTokens:
    """Shopify's /admin/oauth/access_token, in memory."""

    def __init__(self):
        self.requests: list[dict] = []
        self.response = httpx.Response(200, json={
            "access_token": ACCESS, "scope": ",".join(SCOPES), "expires_in": 3600,
            "refresh_token": REFRESH, "refresh_token_expires_in": 7776000})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.requests.append({"url": str(request.url), **form})
        return self.response


@pytest.fixture
def shopify(web_app):
    fake = FakeShopifyTokens()
    oauth = ShopifyOAuth(httpx.Client(transport=httpx.MockTransport(fake)))
    web_app.state.shopify_oauth = web_app.state.runner.shopify_oauth = oauth
    web_app.state.runner.fixtures = None          # real-store mode (the token endpoint is still fake)
    return fake


@pytest.fixture
def employee(client, google, web_db, shopify):
    login(client, google)
    create(client)
    return client


def store(web_db) -> Store:
    with web_db() as s:
        return s.scalar(select(Store).where(Store.slug == "nordic-wear"))


def start_connect(client) -> str:
    r = client.get("/stores/nordic-wear/shopify/connect", follow_redirects=False)
    assert r.status_code == 303
    return r.headers["location"]


def state_of(location: str) -> str:
    return parse_qs(urlparse(location).query)["state"][0]


def callback(client, state, secret=CLIENT_SECRET, **over):
    params = {"code": "auth-code-123", "shop": SHOP, "state": state, "timestamp": str(int(time.time())),
              "host": "YWRtaW4uc2hvcGlmeS5jb20"}
    params.update(over)
    return client.get("/shopify/callback?" + urlencode(sign(params, secret)))


def test_connect_sends_the_employee_to_shopify(employee):
    url = urlparse(start_connect(employee))
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert (url.scheme, url.netloc, url.path) == ("https", SHOP, "/admin/oauth/authorize")
    assert q["client_id"] == CLIENT_ID and q["scope"] == ",".join(SCOPES)
    assert q["redirect_uri"] == "https://testserver/shopify/callback" and len(q["state"]) > 20
    assert "grant_options" not in url.query   # offline token, not tied to one person


def test_approval_connects_the_store(employee, web_db, web_app, shopify):
    r = callback(employee, state_of(start_connect(employee)))
    assert r.url.path == "/stores/nordic-wear" and "is connected with Shopify" in r.text
    (req,) = shopify.requests
    assert req["url"] == f"https://{SHOP}/admin/oauth/access_token"
    assert req["code"] == "auth-code-123" and req["client_id"] == CLIENT_ID and req["expiring"] == "1"
    st = store(web_db)
    crypto = web_app.state.crypto
    assert st.token_source == "shopify" and crypto.decrypt(st.token_encrypted) == ACCESS
    assert crypto.decrypt(st.refresh_token_encrypted) == REFRESH
    assert ACCESS not in st.token_encrypted and REFRESH not in st.refresh_token_encrypted
    assert st.token_expires_at is not None and st.refresh_expires_at is not None
    assert st.connected_by.endswith("@trustads.digital")
    page = employee.get("/stores/nordic-wear").text
    assert "connected" in page and ACCESS not in page and REFRESH not in page
    with web_db() as s:
        log = s.scalars(select(AuditLog).where(AuditLog.action == "shopify_connected")).one()
        assert log.details["missing_scopes"] == [] and ACCESS not in str(log.details)


@pytest.mark.parametrize("change,reason", [
    ({"secret": "wrong-secret-0123456789"}, "valid signature"),
    ({"state": "forged-state"}, "expired or didn&#39;t start here"),
    ({"shop": "other-store.myshopify.com"}, "different store"),
    ({"timestamp": str(int(time.time()) - 3 * 24 * 3600)}, "valid signature"),
])
def test_bad_callbacks_save_nothing(employee, web_db, shopify, change, reason):
    state = state_of(start_connect(employee))
    secret = change.pop("secret", CLIENT_SECRET)
    state = change.pop("state", state)
    r = callback(employee, state, secret, **change)
    assert r.status_code == 400 and reason in r.text
    assert shopify.requests == [] and store(web_db).token_encrypted is None


def test_state_is_single_use_and_expires(employee, web_db, shopify, monkeypatch):
    state = state_of(start_connect(employee))
    callback(employee, state)
    assert callback(employee, state).status_code == 400          # replay
    state = state_of(start_connect(employee))
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3600)      # an hour later
    assert callback(employee, state).status_code == 400


def test_declined_in_shopify(employee, web_db, shopify):
    state = state_of(start_connect(employee))
    params = {"error": "access_denied", "shop": SHOP, "state": state, "timestamp": str(int(time.time()))}
    r = employee.get("/shopify/callback?" + urlencode(sign(params)))
    assert "not approved" in r.text and store(web_db).token_encrypted is None and shopify.requests == []


def test_token_endpoint_refusal_is_reported_without_secrets(employee, web_db, shopify):
    shopify.response = httpx.Response(400, json={"error": "invalid_request", "echo": CLIENT_SECRET})
    r = callback(employee, state_of(start_connect(employee)))
    assert "give an access token" in r.text and CLIENT_SECRET not in r.text
    assert store(web_db).token_encrypted is None
    with web_db() as s:
        log = s.scalars(select(AuditLog).where(AuditLog.action == "shopify_connect_failed")).one()
        assert CLIENT_SECRET not in str(log.details)


def test_missing_scopes_are_flagged(employee, web_db, shopify):
    shopify.response = httpx.Response(200, json={"access_token": ACCESS, "scope": "read_products,write_products"})
    r = callback(employee, state_of(start_connect(employee)))
    assert "did not grant" in r.text and "write_publications" in r.text
    assert store(web_db).token_expires_at is None                 # an older, non-expiring token


def test_install_link_connects_without_an_account_here(web_app, employee, web_db, shopify):
    with TestClient(web_app, base_url="https://testserver") as owner:   # the store owner's browser
        params = sign({"shop": SHOP, "timestamp": str(int(time.time())), "host": "YWRtaW4"})
        r = owner.get("/shopify/install?" + urlencode(params), follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith(f"https://{SHOP}/admin/oauth/authorize")
        r = callback(owner, state_of(r.headers["location"]))
        assert r.status_code == 200 and "is connected with Shopify" in r.text and "close this page" in r.text
    st = store(web_db)
    assert st.token_source == "shopify" and st.connected_by == "Shopify install link"


def test_install_requests_are_checked(web_app, employee, web_db, shopify):
    with TestClient(web_app, base_url="https://testserver") as anyone:
        unknown = sign({"shop": "unknown.myshopify.com", "timestamp": str(int(time.time()))})
        assert anyone.get("/shopify/install?" + urlencode(unknown)).status_code == 404
        forged = sign({"shop": SHOP, "timestamp": str(int(time.time()))}, "not-the-secret-0123456")
        assert anyone.get("/shopify/install?" + urlencode(forged), follow_redirects=False).status_code == 400
        assert anyone.get("/shopify/install?shop=evil.com").status_code == 400
    with web_db() as s:
        assert s.scalars(select(AuditLog).where(AuditLog.action == "shopify_connect_refused")).all()


def test_connect_needs_sign_in_and_credentials(client, google, web_db, shopify):
    assert client.get("/stores/nordic-wear/shopify/connect", follow_redirects=False).headers["location"] == "/login"
    login(client, google)
    create(client, shopify_client_id="", shopify_client_secret="")
    assert "Client ID and Client secret" in client.get("/stores/nordic-wear/shopify/connect").text


def test_hmac_check():
    params = [("code", "0907a61c0c8d55e99db179b68161bc00"), ("shop", "some-shop.myshopify.com"),
              ("state", "0.6784241404160823"), ("timestamp", "1337178173")]
    msg = "&".join(f"{k}={v}" for k, v in params)
    good = hmac_lib.new(b"hush", msg.encode(), hashlib.sha256).hexdigest()
    assert verify_hmac([*params, ("hmac", good)], "hush")
    assert verify_hmac([*reversed(params), ("hmac", good)], "hush")   # order in the URL doesn't matter
    assert not verify_hmac([*params, ("hmac", good)], "other")
    assert not verify_hmac(params, "hush")


def test_shopify_query_strings_are_hidden_in_the_access_log(caplog):
    install_log_masking()
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:1", "GET",
                                                 "/shopify/callback?code=secret-code&hmac=abc", "1.1", 303)
    assert "secret-code" not in caplog.text and "/shopify/callback?(hidden)" in caplog.text
