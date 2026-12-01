"""Connecting a store with Shopify: app credentials, the connection panel, OAuth, token renewal. No network:
Shopify's token endpoint is an httpx.MockTransport."""

from __future__ import annotations

from sqlalchemy import select, text

from shopify_audit.web.db import MIGRATIONS, init_db, make_engine
from shopify_audit.web.models import AuditLog, SchemaVersion, Store
from tests.test_web_stores import store_form
from tests.web_support import add_store, csrf, login

CLIENT_ID = "0123456789abcdef0123456789abcdef"
CLIENT_SECRET = "shpss_" + "5ecret" * 6


def create(client, **over):
    fields = {"token": "", "shopify_client_id": CLIENT_ID, "shopify_client_secret": CLIENT_SECRET, **over}
    data = {"csrf_token": csrf(client, "/stores/new"), **store_form(**fields)}
    return client.post("/stores/new", data=data)


def store(web_db, slug="nordic-wear") -> Store:
    with web_db() as s:
        return s.scalar(select(Store).where(Store.slug == slug))


# ------------------------------------------------------------------------------- app credentials & panel

def test_client_secret_is_encrypted_and_never_shown(client, google, web_db, web_app):
    login(client, google)
    r = create(client)
    st = store(web_db)
    assert st.shopify_client_id == CLIENT_ID
    assert CLIENT_SECRET not in (st.client_secret_encrypted or "")
    assert web_app.state.crypto.decrypt(st.client_secret_encrypted) == CLIENT_SECRET
    for page in (r.text, client.get("/stores/nordic-wear/edit").text, client.get("/stores/nordic-wear").text):
        assert CLIENT_SECRET not in page
    assert f"ends in {CLIENT_SECRET[-4:]}" in client.get("/stores/nordic-wear/edit").text
    with web_db() as s:
        log = s.scalars(select(AuditLog).where(AuditLog.action == "store_created")).one()
        assert log.details["client_secret"] == "saved" and CLIENT_SECRET not in str(log.details)


def test_two_stores_cannot_share_a_domain(client, google, web_db):
    login(client, google)
    create(client)
    r = create(client, slug="other", name="Other")
    assert r.status_code == 400 and "already used by another store" in r.text


def test_bad_client_id_is_refused(client, google, web_db):
    login(client, google)
    r = create(client, shopify_client_id="not valid!")
    assert r.status_code == 400 and "Client ID" in r.text


def test_panel_shows_the_dev_dashboard_values(client, google, web_db, web_app):
    web_app.state.runner.fixtures = None  # outside demo mode
    login(client, google)
    create(client)
    html = client.get("/stores/nordic-wear").text
    assert "https://testserver/shopify/install" in html and "https://testserver/shopify/callback" in html
    assert "write_products" in html and "write_online_store_navigation" in html
    assert 'href="/stores/nordic-wear/shopify/connect"' in html
    assert "not connected" in html


def test_panel_without_credentials_asks_for_them(client, google, web_db, web_app):
    web_app.state.runner.fixtures = None
    login(client, google)
    create(client, shopify_client_id="", shopify_client_secret="")
    html = client.get("/stores/nordic-wear").text
    assert "/shopify/connect" not in html and "Client ID and Client secret" in html


def test_demo_mode_needs_no_connection(client, google, web_db):
    login(client, google)
    add_store(web_db)
    assert "Demo mode" in client.get("/stores/demo").text


def test_changing_the_app_drops_the_old_connection(client, google, web_db, web_app):
    login(client, google)
    create(client)
    with web_db() as s:
        st = s.scalar(select(Store))
        st.token_source, st.token_encrypted = "shopify", web_app.state.crypto.encrypt("shpat_" + "a1" * 16)
        s.commit()
    data = {"csrf_token": csrf(client, "/stores/nordic-wear/edit"),
            **store_form(token="", shopify_client_id="f" * 32)}
    data.pop("slug"), data.pop("rules_template")
    client.post("/stores/nordic-wear/edit", data=data)
    st = store(web_db)
    assert st.shopify_client_id == "f" * 32 and st.token_encrypted is None and st.token_source == ""
    with web_db() as s:
        log = s.scalars(select(AuditLog).where(AuditLog.action == "store_updated")).all()[-1]
        assert "connect with Shopify again" in log.details["shopify_connection"]


# ------------------------------------------------------------------------------------------ migration

def test_existing_database_gets_the_new_columns(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'old.db'}")
    init_db(engine, migrations=MIGRATIONS[:1])                        # the previous release
    new_cols = ["token_source", "shopify_client_id", "client_secret_encrypted", "client_secret_last4",
                "refresh_token_encrypted", "token_expires_at", "refresh_expires_at", "granted_scopes",
                "connected_at", "connected_by"]
    with engine.begin() as c:
        for col in new_cols:
            c.execute(text(f"ALTER TABLE stores DROP COLUMN {col}"))
        c.execute(text("INSERT INTO stores (slug, name, shop_domain, vendor_name, api_version, token_encrypted, "
                       "token_last4, rules, rules_template, image_quality, brand_detector, brand_settings, "
                       "daily_activation_limit, run_time, timezone, mode, enabled, created_at, updated_at) VALUES "
                       "('old', 'Old', 'old.myshopify.com', 'Old', '2026-10', 'gAAAA-encrypted', 'abcd', '{}', '', "
                       "'{}', 'stub', '{}', 10, '06:00', 'Europe/Oslo', 'approve', 1, '2026-11-30 10:00:00', "
                       "'2026-11-30 10:00:00')"))
    init_db(engine)                                                   # this release
    with engine.connect() as c:
        row = c.execute(text("SELECT token_source, shopify_client_id, granted_scopes FROM stores")).one()
        assert tuple(row) == ("manual", "", "")
        assert c.execute(select(SchemaVersion.version)).scalar() == len(MIGRATIONS)
