"""Web app foundation: settings from env, encryption of saved secrets, database models."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from shopify_audit import tokens
from shopify_audit.web.crypto import Crypto, CryptoError, last4
from shopify_audit.web.db import init_db, make_engine, make_session_factory, normalize_database_url
from shopify_audit.web.models import (MODE_APPROVE, Activation, AuditLog, BannedWord, Run, Store, User)
from shopify_audit.web.settings import DEFAULT_DATABASE_URL, Settings, SettingsError

FAKE_TOKEN = "shpat_" + "0123456789abcdef" * 2


def env(**over):
    base = {
        "APP_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "SESSION_SECRET": "s" * 40,
        "GOOGLE_CLIENT_ID": "client-id.apps.googleusercontent.com",
        "GOOGLE_CLIENT_SECRET": "client-secret-value",
        "ALLOWED_EMAIL_DOMAIN": "trustads.digital",
    }
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


# ------------------------------------------------------------------------------------------ settings

def test_settings_from_env_defaults():
    s = Settings.from_env(env())
    assert s.allowed_email_domain == "trustads.digital"
    assert s.database_url == DEFAULT_DATABASE_URL
    assert s.admin_emails == frozenset()
    assert s.session_https_only is True
    assert s.fixtures_dir is None


def test_settings_missing_vars_are_named_without_values():
    with pytest.raises(SettingsError) as e:
        Settings.from_env(env(SESSION_SECRET=None, GOOGLE_CLIENT_SECRET=""))
    assert "SESSION_SECRET" in str(e.value) and "GOOGLE_CLIENT_SECRET" in str(e.value)
    assert "client-id" not in str(e.value)


def test_settings_domain_is_normalized_and_validated():
    assert Settings.from_env(env(ALLOWED_EMAIL_DOMAIN=" @TrustAds.Digital ")).allowed_email_domain == "trustads.digital"
    for bad in ("trustads", "trustads.digital/evil", "*.digital", "a b.com"):
        with pytest.raises(SettingsError):
            Settings.from_env(env(ALLOWED_EMAIL_DOMAIN=bad))


def test_settings_admin_emails():
    s = Settings.from_env(env(ADMIN_EMAILS=" Boss@trustads.digital, ops@trustads.digital ,"))
    assert s.admin_emails == {"boss@trustads.digital", "ops@trustads.digital"}
    assert s.is_admin("BOSS@trustads.digital")
    assert not s.is_admin("someone@trustads.digital")
    with pytest.raises(SettingsError, match="outside"):
        Settings.from_env(env(ADMIN_EMAILS="boss@trustads.digital,x@gmail.com"))


def test_settings_bad_encryption_key_is_not_echoed():
    with pytest.raises(SettingsError) as e:
        Settings.from_env(env(APP_ENCRYPTION_KEY="not-a-real-key-123456"))
    assert "not-a-real-key" not in str(e.value)


def test_settings_repr_hides_secrets():
    e = env(DATABASE_URL="postgresql://app:dbpassword123@db.internal/app")
    text = repr(Settings.from_env(e))
    for secret in (e["APP_ENCRYPTION_KEY"], e["SESSION_SECRET"], e["GOOGLE_CLIENT_SECRET"], "dbpassword123"):
        assert secret not in text


def test_settings_https_only_can_be_disabled_for_localhost():
    assert Settings.from_env(env(SESSION_HTTPS_ONLY="false")).session_https_only is False


# -------------------------------------------------------------------------------------------- crypto

def test_encrypt_round_trip_and_ciphertext_hides_token():
    c = Crypto(Fernet.generate_key().decode())
    ct = c.encrypt(FAKE_TOKEN)
    assert FAKE_TOKEN not in ct and "0123456789abcdef" not in ct
    assert c.decrypt(ct) == FAKE_TOKEN


def test_decrypt_with_wrong_key_fails_without_leaking():
    ct = Crypto(Fernet.generate_key().decode()).encrypt(FAKE_TOKEN)
    with pytest.raises(CryptoError) as e:
        Crypto(Fernet.generate_key().decode()).decrypt(ct)
    assert FAKE_TOKEN not in str(e.value)


def test_key_rotation_with_comma_separated_keys():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    ct_old = Crypto(old).encrypt(FAKE_TOKEN)
    both = Crypto(f"{new},{old}")
    assert both.decrypt(ct_old) == FAKE_TOKEN
    rotated = both.rotate(ct_old)
    assert Crypto(new).decrypt(rotated) == FAKE_TOKEN
    with pytest.raises(CryptoError):
        Crypto(old).decrypt(rotated)


def test_decrypted_secret_is_masked_everywhere(caplog):
    secret = "custom-secret-without-token-shape-9876"
    c = Crypto(Fernet.generate_key().decode())
    c.decrypt(c.encrypt(secret))
    assert secret not in tokens.mask(f"error talking to store with {secret}")
    logger = logging.getLogger("shopify_audit.test")
    logger.addFilter(tokens.MaskingFilter())
    try:
        with caplog.at_level(logging.INFO):
            logger.info("using %s", secret)
            try:
                raise RuntimeError(f"boom {secret}")
            except RuntimeError:
                logger.exception("failed")
    finally:
        logger.filters.clear()
    assert secret not in caplog.text
    for record in caplog.records:
        assert secret not in record.getMessage()
        assert secret not in (record.exc_text or "")


def test_last4():
    assert last4(FAKE_TOKEN) == "cdef"
    assert last4("short") == ""


# ---------------------------------------------------------------------------------------- database

def test_normalize_database_url():
    assert normalize_database_url("postgres://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_database_url("postgresql://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_database_url("postgresql+psycopg://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_database_url("sqlite:///data/app.db") == "sqlite:///data/app.db"


@pytest.fixture
def db(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'sub' / 'app.db'}")
    init_db(engine)
    yield make_session_factory(engine)
    engine.dispose()


def test_tables_and_defaults(db):
    with db() as s:
        u = User(email="a@trustads.digital", name="A")
        s.add(u)
        s.flush()
        store = Store(slug="demo", name="Demo", shop_domain="demo.myshopify.com", vendor_name="Demo",
                      created_by_id=u.id)
        s.add(store)
        s.commit()
        store = s.scalar(select(Store).where(Store.slug == "demo"))
        assert store.mode == MODE_APPROVE
        assert store.daily_activation_limit == 10
        assert store.timezone == "Europe/Oslo"
        assert store.enabled is True
        assert store.running_run_id is None
        assert store.created_at.tzinfo is not None


def test_datetimes_come_back_as_utc(db):
    oslo = timezone(timedelta(hours=1))
    with db() as s:
        store = Store(slug="demo", name="Demo", shop_domain="demo.myshopify.com", vendor_name="Demo")
        s.add(store)
        s.flush()
        run = Run(store_id=store.id, kind="dry_run", trigger="manual",
                  started_at=datetime(2026, 11, 30, 7, 0, tzinfo=oslo), report={"summary": {"audited": 1}})
        s.add(run)
        s.commit()
        run_id = run.id
    with db() as s:
        run = s.get(Run, run_id)
        assert run.started_at == datetime(2026, 11, 30, 6, 0, tzinfo=UTC)
        assert run.report == {"summary": {"audited": 1}}


def test_naive_datetimes_are_refused(db):
    with db() as s:
        s.add(AuditLog(action="x", at=datetime(2026, 1, 1)))
        with pytest.raises(Exception, match="naive"):
            s.commit()


def test_unique_slug_and_banned_word(db):
    with db() as s:
        s.add_all([Store(slug="demo", name="A", shop_domain="a.myshopify.com", vendor_name="A"),
                   Store(slug="demo", name="B", shop_domain="b.myshopify.com", vendor_name="B")])
        with pytest.raises(IntegrityError):
            s.commit()
    with db() as s:
        s.add_all([BannedWord(language="EN", term="luxury"), BannedWord(language="EN", term="luxury")])
        with pytest.raises(IntegrityError):
            s.commit()


def test_activation_rows(db):
    with db() as s:
        store = Store(slug="demo", name="Demo", shop_domain="demo.myshopify.com", vendor_name="Demo")
        s.add(store)
        s.flush()
        run = Run(store_id=store.id, kind="apply", trigger="manual")
        s.add(run)
        s.flush()
        s.add(Activation(store_id=store.id, run_id=run.id, product_id="gid://shopify/Product/1",
                         local_date=date(2026, 11, 30)))
        s.commit()
        assert s.scalar(select(Activation)).local_date == date(2026, 11, 30)


def test_in_memory_database_is_shared_between_sessions():
    engine = make_engine("sqlite://")
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        s.add(User(email="a@trustads.digital"))
        s.commit()
    with factory() as s:
        assert s.scalar(select(User)).email == "a@trustads.digital"


@pytest.mark.parametrize("value,reason", [
    ("replace_me", "still the placeholder"),
    ("<" + "A" * 42 + ">", "remove the < >"),
    ("too-short-value-1234567890", "has 26 characters"),
    ("x" * 64, "has 64 characters"),
])
def test_bad_key_message_says_why_without_the_key(value, reason):
    with pytest.raises(CryptoError) as e:
        Crypto(value)
    assert reason in str(e.value) and "Fernet.generate_key()" in str(e.value)
    assert value not in str(e.value)


def test_bad_second_key_is_named():
    with pytest.raises(CryptoError, match=r"key 2 of 2"):
        Crypto(Fernet.generate_key().decode() + ",replace_me")


def test_env_file_duplicates_are_reported_by_name_only(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("APP_TEST_KEY_X", raising=False)
    monkeypatch.setenv("APP_TEST_SHELL_Y", "from-shell")
    f = tmp_path / ".env"
    f.write_text("APP_TEST_KEY_X=first-secret-value\nAPP_TEST_KEY_X=second-secret-value\n"
                 "APP_TEST_SHELL_Y=file-secret-value\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        loaded = tokens.load_env_file(f)
    assert loaded == ["APP_TEST_KEY_X"]
    import os
    assert os.environ["APP_TEST_KEY_X"] == "first-secret-value"
    monkeypatch.delenv("APP_TEST_KEY_X")
    assert "APP_TEST_KEY_X is set more than once" in caplog.text
    assert "APP_TEST_SHELL_Y is already set in this terminal" in caplog.text
    assert "secret-value" not in caplog.text


@pytest.mark.parametrize("over,message", [
    ({"GOOGLE_CLIENT_ID": "replace_me.apps.googleusercontent.com"}, "still the placeholder"),
    ({"GOOGLE_CLIENT_ID": "GOCSPX-abc", "GOOGLE_CLIENT_SECRET": "123-abc.apps.googleusercontent.com"}, "look swapped"),
    ({"GOOGLE_CLIENT_ID": "<123-abc.apps.googleusercontent.com>"}, "should be one word ending in"),
    ({"GOOGLE_CLIENT_ID": "123-abc.apps.googleusercontent"}, "should be one word ending in"),
    ({"GOOGLE_CLIENT_SECRET": "replace_me"}, "GOOGLE_CLIENT_SECRET is still the placeholder"),
])
def test_google_client_copy_mistakes_are_caught(over, message):
    with pytest.raises(SettingsError, match=message) as e:
        Settings.from_env(env(**over))
    for v in over.values():
        assert v not in str(e.value)


@pytest.mark.parametrize("value,expected", [("", False), ("false", False), ("FALSE", False), ("0", False),
                                            ("no", False), ("true", True), ("1", True), ("on", True)])
def test_require_workspace_flag_values(value, expected):
    assert Settings.from_env(env(REQUIRE_GOOGLE_WORKSPACE=value)).require_google_workspace is expected


@pytest.mark.parametrize("value", ["false # default", "flase", "maybe"])
def test_unclear_flag_value_stops_the_app(value):
    with pytest.raises(SettingsError, match="REQUIRE_GOOGLE_WORKSPACE must be true or false"):
        Settings.from_env(env(REQUIRE_GOOGLE_WORKSPACE=value))


def test_env_file_ignores_comments_after_values(tmp_path, monkeypatch):
    import os
    for n in ("APP_T_A", "APP_T_B", "APP_T_C"):
        monkeypatch.delenv(n, raising=False)
    f = tmp_path / ".env"
    f.write_text('APP_T_A=false  # turn on later\nAPP_T_B="has # inside"  # note\nAPP_T_C=abc#def\n', encoding="utf-8")
    tokens.load_env_file(f)
    try:
        assert os.environ["APP_T_A"] == "false"
        assert os.environ["APP_T_B"] == "has # inside"
        assert os.environ["APP_T_C"] == "abc#def"   # a '#' inside a value (no space before it) is kept
    finally:
        for n in ("APP_T_A", "APP_T_B", "APP_T_C"):
            os.environ.pop(n, None)
