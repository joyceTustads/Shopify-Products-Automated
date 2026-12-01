"""Store add/edit/disable, token encryption (never shown or logged), admin-only limit and mode, rules editor."""

from __future__ import annotations

import json
import logging
from html.parser import HTMLParser

import pytest
from sqlalchemy import select

from shopify_audit.config import rules_from_dict
from shopify_audit.web.models import AuditLog, Store
from shopify_audit.web.stores import store_config
from tests.web_support import ADMIN, csrf, login

TOKEN = "shpat_" + "f00dfeed" * 4             # token-shaped: mask() would hide it even if unknown
TOKEN2 = "shpat_" + "c0ffee11" * 4
ODD_TOKEN = "custom-token-without-prefix-777888999"  # not token-shaped: only remember() can hide it


def store_form(**over) -> dict:
    data = {
        "name": "Nordic Wear", "slug": "nordic-wear", "shop_domain": "nordic-wear.myshopify.com",
        "vendor_name": "Nordic Wear", "api_version": "2026-10", "token": TOKEN,
        "rules_template": "nb-clothing.json", "banned_word_languages": "en, no",
        "iq_good_min_side": "800", "iq_good_min_sharpness": "100", "iq_very_low_min_side": "300",
        "iq_very_low_sharpness": "15", "iq_very_low_contrast": "8",
        "brand_detector": "stub", "bd_logo_branded_score": "0.6", "bd_logo_unclear_score": "0.3",
        "bd_brand_watchlist": "Nike, Adidas", "daily_activation_limit": "10", "run_time": "06:30",
        "timezone": "Europe/Oslo",
    }
    data.update(over)
    return data


def create(client, **over):
    return client.post("/stores/new", data={"csrf_token": csrf(client, "/stores/new"), **store_form(**over)})


def edit(client, slug="nordic-wear", **over):
    data = store_form(**{"token": "", **over})
    data.pop("slug"), data.pop("rules_template")
    return client.post(f"/stores/{slug}/edit", data={"csrf_token": csrf(client, f"/stores/{slug}/edit"), **data})


def get_store(web_db, slug="nordic-wear") -> Store:
    with web_db() as s:
        return s.scalar(select(Store).where(Store.slug == slug))


def audit_actions(web_db):
    with web_db() as s:
        return [(a.action, a.details) for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]


def all_db_text(web_db) -> str:
    """Every column of every row, except the encrypted token itself."""
    with web_db() as s:
        rows = []
        for table in (Store, AuditLog):
            for obj in s.scalars(select(table)):
                rows.append({c.name: getattr(obj, c.name) for c in table.__table__.columns
                             if c.name != "token_encrypted"})
        return json.dumps(rows, default=str)


@pytest.fixture
def signed_in(client, google):
    login(client, google)
    return client


# ---------------------------------------------------------------------------------------------- create

def test_create_store_defaults_and_encrypted_token(signed_in, web_db, web_app):
    r = create(signed_in)
    assert r.status_code == 200 and r.url.path == "/stores/nordic-wear"
    st = get_store(web_db)
    assert st.mode == "approve" and st.enabled and st.daily_activation_limit == 10
    assert st.run_time == "06:30" and st.timezone == "Europe/Oslo"
    assert st.banned_word_languages == ["EN", "NO"]
    assert st.rules["body_keys"][0] == "Type" and "Jakke" in st.rules["product_types"]
    assert st.token_encrypted and TOKEN not in st.token_encrypted
    assert web_app.state.crypto.decrypt(st.token_encrypted) == TOKEN
    assert st.token_last4 == TOKEN[-4:]
    assert f"pasted token, ends in {TOKEN[-4:]}" in r.text
    assert TOKEN not in r.text
    actions = audit_actions(web_db)
    assert actions[-1][0] == "store_created" and actions[-1][1]["token"] == "saved"


def test_token_never_appears_in_pages_db_or_logs(signed_in, web_db, caplog):
    caplog.set_level(logging.DEBUG)
    pages = [create(signed_in, token=ODD_TOKEN).text]
    for path in ("/", "/stores/nordic-wear", "/stores/nordic-wear/edit", "/stores/nordic-wear/rules",
                 "/stores/nordic-wear/mode"):
        pages.append(signed_in.get(path).text)
    pages.append(edit(signed_in, token=TOKEN2).text)          # replace it
    pages.append(signed_in.get("/stores/nordic-wear/edit").text)
    for html in pages:
        assert ODD_TOKEN not in html and TOKEN2 not in html
    db_text = all_db_text(web_db)
    assert ODD_TOKEN not in db_text and TOKEN2 not in db_text
    logging.getLogger("shopify_audit.web").error("failed with %s and %s", ODD_TOKEN, TOKEN2)
    assert ODD_TOKEN not in caplog.text and TOKEN2 not in caplog.text


def test_typed_token_is_not_echoed_back_on_validation_error(signed_in, web_db):
    r = create(signed_in, token=ODD_TOKEN, shop_domain="not-a-shopify-domain.com")
    assert r.status_code == 400
    assert "Shop domain" in r.text and "Enter it again" in r.text
    assert ODD_TOKEN not in r.text
    assert get_store(web_db) is None


def test_store_without_token_can_be_saved(signed_in, web_db):
    r = create(signed_in, token="")
    assert r.status_code == 200
    assert get_store(web_db).token_encrypted is None
    assert "not connected" in r.text


@pytest.mark.parametrize("field,value,message", [
    ("slug", "Nordic Wear", "Slug"),
    ("shop_domain", "nordic-wear.com", "Shop domain"),
    ("vendor_name", "", "Vendor name"),
    ("timezone", "Mars/Olympus", "Time zone"),
    ("run_time", "25:00", "Daily run time"),
    ("token", "short", "Admin API token"),
    ("token", "shpat_has space inside 1234567890", "Admin API token"),
    ("banned_word_languages", "english!", "Banned-word languages"),
    ("iq_good_min_side", "abc", "enter a number"),
    ("iq_very_low_min_side", "900", "must not be larger"),
    ("bd_logo_unclear_score", "0.9", "must not be above"),
    ("brand_detector", "magic", "Brand detector"),
    ("rules_template", "../../secrets.json", "Rules"),
    ("api_version", "latest", "Admin API version"),
])
def test_validation(signed_in, web_db, field, value, message):
    r = create(signed_in, **{field: value})
    assert r.status_code == 400 and message in r.text
    assert get_store(web_db) is None


def test_duplicate_slug(signed_in, web_db):
    create(signed_in)
    r = create(signed_in, name="Other")
    assert r.status_code == 400 and "already used" in r.text


def test_create_needs_sign_in_and_csrf(client, google, web_db):
    r = client.post("/stores/new", data=store_form(), follow_redirects=False)
    assert r.status_code == 403  # no CSRF token: refused before anything else
    login(client, google)
    r = client.post("/stores/new", data=store_form(), follow_redirects=False)
    assert r.status_code == 403
    assert get_store(web_db) is None


# ------------------------------------------------------------------------------------------------ edit

def test_edit_keeps_token_when_left_empty(signed_in, web_db, web_app):
    create(signed_in)
    before = get_store(web_db).token_encrypted
    r = edit(signed_in, name="Nordic Wear AS", vendor_name="Nordic Wear AS")
    assert r.url.path == "/stores/nordic-wear"
    st = get_store(web_db)
    assert st.name == "Nordic Wear AS" and st.token_encrypted == before
    action, details = audit_actions(web_db)[-1]
    assert action == "store_updated" and details["name"] == {"from": "Nordic Wear", "to": "Nordic Wear AS"}
    assert "token" not in details


def test_edit_replaces_token(signed_in, web_db, web_app):
    create(signed_in)
    edit(signed_in, token=TOKEN2)
    st = get_store(web_db)
    assert web_app.state.crypto.decrypt(st.token_encrypted) == TOKEN2 and st.token_last4 == TOKEN2[-4:]
    assert audit_actions(web_db)[-1][1]["token"] == "replaced"


def test_slug_cannot_be_changed(signed_in, web_db):
    create(signed_in)
    data = {"csrf_token": csrf(signed_in, "/stores/nordic-wear/edit"), **store_form(token="", slug="renamed")}
    signed_in.post("/stores/nordic-wear/edit", data=data)
    assert get_store(web_db).slug == "nordic-wear" and get_store(web_db, "renamed") is None


def test_disable_and_enable(signed_in, web_db):
    create(signed_in)
    token = csrf(signed_in, "/stores/nordic-wear")
    signed_in.post("/stores/nordic-wear/enabled", data={"csrf_token": token, "enabled": "0"})
    assert get_store(web_db).enabled is False
    signed_in.post("/stores/nordic-wear/enabled", data={"csrf_token": token, "enabled": "1"})
    assert get_store(web_db).enabled is True
    assert [a for a, _ in audit_actions(web_db)][-2:] == ["store_disabled", "store_enabled"]


def test_unknown_store_is_404(signed_in):
    assert signed_in.get("/stores/nope").status_code == 404


# ------------------------------------------------------------------------------ admin-only: daily limit

def test_employee_cannot_set_a_different_limit_on_create(signed_in, web_db):
    r = create(signed_in, daily_activation_limit="50")
    assert r.status_code == 400 and "only admins can change it" in r.text
    assert get_store(web_db) is None


def test_employee_cannot_change_limit_on_edit(signed_in, web_db):
    create(signed_in)
    r = edit(signed_in, daily_activation_limit="99")
    assert r.status_code == 400 and "only admins can change it" in r.text
    assert get_store(web_db).daily_activation_limit == 10
    assert "readonly" in signed_in.get("/stores/nordic-wear/edit").text


def test_admin_can_change_limit(client, google, web_db):
    login(client, google, ADMIN)
    create(client, daily_activation_limit="25")
    assert get_store(web_db).daily_activation_limit == 25
    edit(client, daily_activation_limit="40")
    assert get_store(web_db).daily_activation_limit == 40
    assert audit_actions(web_db)[-1][1]["daily_activation_limit"] == {"from": 25, "to": 40}


# ------------------------------------------------------------------------------------- admin-only: mode

def switch(client, mode, confirm=None, slug="nordic-wear"):
    data = {"csrf_token": csrf(client, f"/stores/{slug}/mode"), "mode": mode}
    if confirm is not None:
        data["confirm_slug"] = confirm
    return client.post(f"/stores/{slug}/mode", data=data)


def test_employee_cannot_switch_to_automatic(signed_in, web_db):
    create(signed_in)
    assert "Only admins can switch" in signed_in.get("/stores/nordic-wear/mode").text
    r = switch(signed_in, "automatic", "nordic-wear")
    assert r.status_code == 403
    assert get_store(web_db).mode == "approve"
    assert audit_actions(web_db)[-1][0] == "mode_change_refused"


def test_admin_switches_to_automatic_with_typed_slug(client, google, web_db):
    login(client, google, ADMIN)
    create(client)
    page = client.get("/stores/nordic-wear/mode").text
    assert "Warning:" in page and "with nobody reviewing the report first" in page
    r = switch(client, "automatic", "wrong")
    assert r.status_code == 400 and get_store(web_db).mode == "approve"
    r = switch(client, "automatic", "nordic-wear")
    assert r.url.path == "/stores/nordic-wear" and "Automatic mode is on" in r.text
    assert get_store(web_db).mode == "automatic"
    assert audit_actions(web_db)[-1] == ("mode_changed", {"from": "approve", "to": "automatic"})


def test_anyone_can_switch_back_to_approve(client, google, web_db):
    login(client, google, ADMIN)
    create(client)
    switch(client, "automatic", "nordic-wear")
    client.post("/logout", data={"csrf_token": csrf(client)})
    login(client, google)  # an employee
    r = switch(client, "approve")
    assert r.status_code == 200 and get_store(web_db).mode == "approve"


# ------------------------------------------------------------------------------------------------ rules

class _FormReader(HTMLParser):
    """Collects what a browser would submit for the page's POST form."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.data: dict[str, str] = {}
        self._select: str | None = None
        self._textarea: str | None = None

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        a = dict(attrs)
        name = a.get("name")
        if tag == "input" and name and a.get("type") != "checkbox":
            self.data[name] = a.get("value") or ""
        elif tag == "input" and name and "checked" in a:
            self.data[name] = a.get("value") or "on"
        elif tag == "select":
            self._select = name
            self.data.setdefault(name, "")
        elif tag == "option" and self._select and "selected" in a:
            self.data[self._select] = a.get("value") or ""
        elif tag == "textarea" and name:
            self._textarea = name
            self.data[name] = ""

    def handle_endtag(self, tag):  # noqa: ANN001
        if tag == "select":
            self._select = None
        elif tag == "textarea":
            self._textarea = None

    def handle_data(self, data):  # noqa: ANN001
        if self._textarea:
            self.data[self._textarea] += data


def rules_form(client, slug="nordic-wear") -> dict:
    """The rules editor's current values, as the browser would submit them."""
    html = client.get(f"/stores/{slug}/rules").text
    form_html = html[html.index('<form method="post" class="card"'):]
    reader = _FormReader()
    reader.feed(form_html)
    return reader.data


def test_rules_round_trip_unchanged(signed_in, web_db):
    create(signed_in)
    before = get_store(web_db).rules
    r = signed_in.post("/stores/nordic-wear/rules", data=rules_form(signed_in))
    assert "Nothing changed" in r.text
    assert get_store(web_db).rules == before


def test_edit_rules(signed_in, web_db):
    create(signed_in)
    data = rules_form(signed_in)
    data["body_keys"] = "Type\nFarge\nMateriale"
    n = int(data["pt_count"]) - 3      # first empty row
    data.update({f"pt_name_{n}": "Skjorte", f"pt_options_{n}": "Farge, Størrelse", f"pt_kind_{n}": "gendered",
                 f"pt_collection_{n}": "Skjorter", f"pt_clothing_{n}": "1"})
    data["pt_name_0"] = ""             # delete the first type
    data["g_words_0"] = data["g_words_0"] + ", mann"
    r = signed_in.post("/stores/nordic-wear/rules", data=data)
    assert "Rules saved" in r.text
    rules = get_store(web_db).rules
    assert rules["body_keys"] == ["Type", "Farge", "Materiale"]
    assert rules["product_types"]["Skjorte"] == {"clothing": True, "options": ["Farge", "Størrelse"],
                                                 "collection": {"kind": "gendered", "name": "Skjorter"}}
    assert "Jakke" not in rules["product_types"]
    assert "mann" in rules["gender_terms"]["menn"]
    rules_from_dict(rules)  # valid for the pipeline
    assert audit_actions(web_db)[-1][0] == "rules_updated"


@pytest.mark.parametrize("change,message", [
    ({"pt_kind_0": ""}, "choose a collection kind"),
    ({"pt_collection_0": ""}, "collection name is required"),
    ({"gendered_collection_template": "{name}"}, "must contain {name} and {gender}"),
    ({"gendered_collection_template": "{name} {gender} {x}"}, "only {name} and {gender}"),
    ({"advanced": "{not json"}, "valid JSON object"),
    ({"advanced": '{"surprise": 1}'}, "unknown key"),
    ({"advanced": '{"plural_suffixes": "s"}'}, "list of text values"),
    ({"g_words_0": ""}, "at least one word"),
])
def test_rules_validation(signed_in, web_db, change, message):
    create(signed_in)
    before = get_store(web_db).rules
    data = rules_form(signed_in)
    data.update(change)
    r = signed_in.post("/stores/nordic-wear/rules", data=data)
    assert r.status_code == 400 and message in r.text
    assert get_store(web_db).rules == before


# ------------------------------------------------------------------------------- pipeline StoreConfig

def test_store_config_for_the_pipeline(signed_in, web_db):
    create(signed_in)
    cfg = store_config(get_store(web_db))
    assert cfg.name == "Nordic Wear"           # vendor name: step 3 compares the vendor to it
    assert cfg.slug == "nordic-wear" and cfg.banned_word_languages == ["EN", "NO"]
    assert cfg.image_quality.good_min_side == 800 and cfg.brand_detector.type == "stub"
    assert cfg.brand_detector.brand_watchlist == ["Nike", "Adidas"]
    assert "Jakke" in cfg.rules.product_types
