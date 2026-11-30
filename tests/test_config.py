import json

import pytest

from shopify_audit.config import ConfigError, load_stores, select_store
from shopify_audit.tokens import MissingSecretError, mask, read_secret

from .conftest import FIXTURES, ROOT


def test_loads_shipped_example_config():
    stores = load_stores(ROOT / "config" / "stores.json")
    s = stores[0]
    assert s.slug == "example-store"
    assert s.token_env == "SHOPIFY_TOKEN_EXAMPLE_STORE"
    assert s.rules.body_keys[0] == "Type"
    assert s.brand_detector.type == "google_vision"
    assert s.banned_words_file.exists()


def test_select_store_by_slug_or_name():
    stores = load_stores(FIXTURES / "stores.json")
    assert select_store(stores, "test-store").name == "Test Store"
    assert select_store(stores, "Test Store").slug == "test-store"
    with pytest.raises(ConfigError):
        select_store(stores, "nope")


def _write(tmp_path, store_overrides):
    rules = tmp_path / "rules.json"
    rules.write_text("{}")
    store = {"name": "A", "slug": "a", "shop_domain": "a.myshopify.com", "token_env": "TOK_A",
             "rules_file": "rules.json", **store_overrides}
    p = tmp_path / "stores.json"
    p.write_text(json.dumps({"stores": [store]}))
    return p


@pytest.mark.parametrize("override, message", [
    ({"token": "shpat_abcdefabcdef1234"}, "never put a token"),
    ({"token_env": "shpat_abcdef"}, "environment variable NAME"),
    ({"shop_domain": "mystore.com"}, "myshopify.com"),
    ({"slug": "My Store"}, "lowercase"),
    ({"image_quality": {"bogus": 1}}, "unknown field"),
])
def test_rejects_bad_config(tmp_path, override, message):
    with pytest.raises(ConfigError, match=message):
        load_stores(_write(tmp_path, override))


def test_error_for_token_in_config_does_not_echo_token(tmp_path):
    with pytest.raises(ConfigError) as e:
        load_stores(_write(tmp_path, {"token": "shpat_abcdefabcdef1234"}))
    assert "shpat_abcdefabcdef1234" not in str(e.value)


def test_read_secret_and_mask(monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "supersecretvalue123")
    assert read_secret("MY_TOKEN") == "supersecretvalue123"
    assert "supersecretvalue123" not in mask("Authorization failed for supersecretvalue123")
    assert "shpat_0123456789abcdef" not in mask("bad token shpat_0123456789abcdef")
    assert "AIzaSyA1234567890abcdefghijk" not in mask("key=AIzaSyA1234567890abcdefghijk")


def test_missing_secret_names_env_var(monkeypatch):
    monkeypatch.delenv("NOT_SET_TOKEN", raising=False)
    with pytest.raises(MissingSecretError, match="NOT_SET_TOKEN"):
        read_secret("NOT_SET_TOKEN")


def test_env_file_loads_without_overriding(tmp_path, monkeypatch):
    from shopify_audit.tokens import load_env_file
    f = tmp_path / ".env"
    f.write_text("# c\nA_TOKEN=one\nexport B_TOKEN='two'\nC_TOKEN=\n", encoding="utf-8")
    monkeypatch.delenv("A_TOKEN", raising=False)
    monkeypatch.delenv("C_TOKEN", raising=False)
    monkeypatch.setenv("B_TOKEN", "already")
    assert load_env_file(f) == ["A_TOKEN"]
    import os
    assert os.environ["A_TOKEN"] == "one" and os.environ["B_TOKEN"] == "already"
    assert load_env_file(tmp_path / "missing") == []
