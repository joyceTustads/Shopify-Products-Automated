"""Store settings: form parsing and validation, rules editing, and building the pipeline's StoreConfig.

Validation reuses the CLI's dataclasses (Rules, ImageQualityConfig, BrandDetectorConfig), so a store
saved here is exactly as valid as one in stores.json.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..config import (SLUG_RE, BrandDetectorConfig, ConfigError, ImageQualityConfig, StoreConfig,
                      brand_detector_from_dict, image_quality_from_dict, rules_from_dict)
from .models import DEFAULT_API_VERSION, DEFAULT_DAILY_LIMIT, DEFAULT_RUN_TIME, DEFAULT_TIMEZONE, Store

DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")
API_VERSION_RE = re.compile(r"^\d{4}-\d{2}$")
RUN_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
LANG_RE = re.compile(r"^[A-Z]{2,3}$")
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,100}$")
TEMPLATE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*\.json$")
BRAND_TYPES = ("stub", "google_vision")
MAX_DAILY_LIMIT = 10_000

# editable store columns, in form order (the token is handled separately and never compared or shown)
AUDITED_FIELDS = ["name", "shop_domain", "vendor_name", "api_version", "shopify_client_id", "banned_word_languages",
                  "image_quality", "brand_detector", "brand_settings", "daily_activation_limit", "run_time",
                  "timezone"]
ADVANCED_RULE_KEYS = ["required_metafields", "color_option_names", "handle_transliteration", "plural_suffixes",
                      "channels_exclude"]

# GoogleVision's key comes from the app (Settings page) or GOOGLE_VISION_API_KEY; never per store
_BRAND_FORM_FIELDS = ("logo_branded_score", "logo_unclear_score", "brand_watchlist", "unclear_on_full_web_matches")


# ------------------------------------------------------------------------------------------ templates

def rule_templates(config_dir: Path) -> list[str]:
    folder = config_dir / "rules"
    return sorted(p.name for p in folder.glob("*.json")) if folder.is_dir() else []


def load_rule_template(config_dir: Path, name: str) -> dict[str, Any]:
    if not TEMPLATE_RE.match(name) or name not in rule_templates(config_dir):
        raise ConfigError(f"unknown rules template '{name}'")
    data = json.loads((config_dir / "rules" / name).read_text(encoding="utf-8"))
    data = {k: v for k, v in data.items() if not k.startswith("_")}
    rules_from_dict(data, name)  # validate
    return data


def default_image_quality() -> dict[str, Any]:
    return asdict(ImageQualityConfig())


def default_brand_settings() -> dict[str, Any]:
    d = asdict(BrandDetectorConfig())
    return {k: d[k] for k in _BRAND_FORM_FIELDS}


# ------------------------------------------------------------------------------------------- the form

@dataclass
class StoreInput:
    values: dict[str, Any] = field(default_factory=dict)  # Store column -> new value
    token: str | None = None                              # a new token was typed in
    client_secret: str | None = None                      # a new Shopify app client secret was typed in
    errors: list[str] = field(default_factory=list)


def _text(form: Any, name: str) -> str:
    v = form.get(name)
    return v.strip() if isinstance(v, str) else ""


def _list(value: str, upper: bool = False) -> list[str]:
    items = [x.strip() for x in value.replace("\n", ",").split(",")]
    return [x.upper() if upper else x for x in items if x]


def _number(form: Any, name: str, label: str, errors: list[str], cast: type = float,
            lo: float | None = 0, hi: float | None = None) -> Any:
    raw = _text(form, name)
    try:
        value = cast(raw)
    except ValueError:
        errors.append(f"{label}: enter a number")
        return None
    if not math.isfinite(value):  # nan passes every range check and breaks every threshold comparison
        errors.append(f"{label}: enter a number")
        return None
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        rng = f"between {lo} and {hi}" if hi is not None else f"at least {lo}"
        errors.append(f"{label}: must be {rng}")
    return value


def parse_store_form(form: Any, *, existing: Store | None, admin: bool, slug_taken: bool = False,
                     config_dir: Path | None = None, domain_taken: bool = False) -> StoreInput:
    """Validate the add/edit form. `existing` is None when adding a store."""
    out = StoreInput()
    errors = out.errors
    v = out.values

    v["name"] = _text(form, "name")
    if not v["name"] or len(v["name"]) > 200:
        errors.append("Store name: required (at most 200 characters)")

    if existing is None:
        slug = _text(form, "slug").lower()
        if not SLUG_RE.match(slug) or len(slug) > 64:
            errors.append("Slug: lowercase letters, digits and hyphens, e.g. nordic-wear")
        elif slug_taken:
            errors.append(f"Slug: '{slug}' is already used by another store")
        v["slug"] = slug
        template = _text(form, "rules_template")
        try:
            v["rules"] = load_rule_template(config_dir or Path("config"), template)
            v["rules_template"] = template
        except (ConfigError, OSError, json.JSONDecodeError) as e:
            errors.append(f"Rules: {e}")

    domain = _text(form, "shop_domain").lower().removeprefix("https://").rstrip("/")
    if not DOMAIN_RE.match(domain):
        errors.append("Shop domain: the store's *.myshopify.com domain, e.g. nordic-wear.myshopify.com")
    elif domain_taken:
        errors.append(f"Shop domain: {domain} is already used by another store in this app")
    v["shop_domain"] = domain

    v["vendor_name"] = _text(form, "vendor_name")
    if not v["vendor_name"] or len(v["vendor_name"]) > 200:
        errors.append("Vendor name: required; products must have exactly this vendor")

    v["api_version"] = _text(form, "api_version") or DEFAULT_API_VERSION
    if not API_VERSION_RE.match(v["api_version"]):
        errors.append("Admin API version: like 2026-10")

    token = form.get("token")
    token = token.strip() if isinstance(token, str) else ""
    if token:
        if any(c.isspace() for c in token) or not 20 <= len(token) <= 500:
            errors.append("Admin API token: that doesn't look like a token (no spaces, 20+ characters)")
        else:
            out.token = token

    client_id = _text(form, "shopify_client_id")
    if client_id and not CLIENT_ID_RE.match(client_id):
        errors.append("Shopify app Client ID: copy it from the app's Settings page in the Dev Dashboard")
    v["shopify_client_id"] = client_id
    secret = form.get("shopify_client_secret")
    secret = secret.strip() if isinstance(secret, str) else ""
    if secret:
        if any(c.isspace() for c in secret) or not 16 <= len(secret) <= 300:
            errors.append("Shopify app Client secret: that doesn't look like a client secret (no spaces, 16+ characters)")
        else:
            out.client_secret = secret

    langs = _list(_text(form, "banned_word_languages"), upper=True)
    bad = [x for x in langs if not LANG_RE.match(x)]
    if bad:
        errors.append(f"Banned-word languages: use codes like EN, NO ({', '.join(bad)} not valid)")
    v["banned_word_languages"] = sorted(set(langs)) or None

    iq = {
        "good_min_side": _number(form, "iq_good_min_side", "Good: shortest side (px)", errors, int, 1, 20000),
        "good_min_sharpness": _number(form, "iq_good_min_sharpness", "Good: sharpness", errors, float, 0),
        "very_low_min_side": _number(form, "iq_very_low_min_side", "Very low: shortest side (px)", errors, int, 1, 20000),
        "very_low_sharpness": _number(form, "iq_very_low_sharpness", "Very low: sharpness", errors, float, 0),
        "very_low_contrast": _number(form, "iq_very_low_contrast", "Very low: contrast", errors, float, 0),
    }
    if None not in iq.values():
        if iq["very_low_min_side"] > iq["good_min_side"]:
            errors.append("Image quality: the 'very low' side must not be larger than the 'good' side")
        if iq["very_low_sharpness"] > iq["good_min_sharpness"]:
            errors.append("Image quality: the 'very low' sharpness must not be larger than the 'good' sharpness")
        image_quality_from_dict(iq)
    v["image_quality"] = iq

    v["brand_detector"] = _text(form, "brand_detector")
    if v["brand_detector"] not in BRAND_TYPES:
        errors.append("Brand detector: choose stub or google_vision")
    bs = {
        "logo_branded_score": _number(form, "bd_logo_branded_score", "Logo score: branded", errors, float, 0, 1),
        "logo_unclear_score": _number(form, "bd_logo_unclear_score", "Logo score: unclear", errors, float, 0, 1),
        "brand_watchlist": _list(_text(form, "bd_brand_watchlist")),
        "unclear_on_full_web_matches": form.get("bd_unclear_on_full_web_matches") in ("1", "on", "true"),
    }
    if None not in (bs["logo_branded_score"], bs["logo_unclear_score"]) \
            and bs["logo_unclear_score"] > bs["logo_branded_score"]:
        errors.append("Logo scores: 'unclear' must not be above 'branded'")
    v["brand_settings"] = bs

    current_limit = existing.daily_activation_limit if existing else DEFAULT_DAILY_LIMIT
    raw_limit = _text(form, "daily_activation_limit")
    if raw_limit == "":
        v["daily_activation_limit"] = current_limit
    else:
        limit = _number(form, "daily_activation_limit", "Daily activation limit", errors, int, 0, MAX_DAILY_LIMIT)
        if limit is not None and limit != current_limit and not admin:
            errors.append("Daily activation limit: only admins can change it")
            limit = current_limit
        v["daily_activation_limit"] = limit if limit is not None else current_limit

    v["run_time"] = _text(form, "run_time") or DEFAULT_RUN_TIME
    if not RUN_TIME_RE.match(v["run_time"]):
        errors.append("Daily run time: HH:MM, 24-hour clock")
    v["timezone"] = _text(form, "timezone") or DEFAULT_TIMEZONE
    try:
        ZoneInfo(v["timezone"])
    except (ZoneInfoNotFoundError, ValueError):
        errors.append(f"Time zone: '{v['timezone']}' is not a known time zone (e.g. Europe/Oslo)")
    return out


def form_values(store: Store | None) -> dict[str, Any]:
    """Values to pre-fill the form with. Never includes the token."""
    if store is None:
        return {"api_version": DEFAULT_API_VERSION, "image_quality": default_image_quality(),
                "brand_detector": "google_vision", "brand_settings": default_brand_settings(),
                "daily_activation_limit": DEFAULT_DAILY_LIMIT, "run_time": DEFAULT_RUN_TIME,
                "timezone": DEFAULT_TIMEZONE, "banned_word_languages": None, "shopify_client_id": ""}
    return {f: getattr(store, f) for f in ["slug", "rules_template", *AUDITED_FIELDS]}


def values_from_submitted(inp: StoreInput, store: Store | None) -> dict[str, Any]:
    """Re-fill the form after a validation error (the token is never sent back)."""
    vals = form_values(store)
    vals.update({k: v for k, v in inp.values.items() if k != "rules"})
    return vals


def changes(store: Store, new: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{field: {"from": old, "to": new}} for the audit log."""
    out = {}
    for f in AUDITED_FIELDS:
        if f in new and getattr(store, f) != new[f]:
            out[f] = {"from": getattr(store, f), "to": new[f]}
    return out


# ------------------------------------------------------------------------------------------- the rules

def _rows(form: Any, prefix: str, fields: list[str], errors: list[str]) -> list[dict[str, str]]:
    raw = _text(form, f"{prefix}_count")
    if raw and not raw.isdigit():
        errors.append("The form was damaged; reload the page and try again")
        return []
    count = int(raw or 0)
    rows = []
    for i in range(min(count, 500)):
        rows.append({f: _text(form, f"{prefix}_{f}_{i}") for f in fields} | {"_i": str(i)})
    return rows


def parse_rules_form(form: Any) -> tuple[dict[str, Any], list[str]]:
    """Build a rules dict from the rules editor. Returns (rules, errors)."""
    errors: list[str] = []
    rules: dict[str, Any] = {}

    rules["body_keys"] = [line.strip() for line in _text(form, "body_keys").splitlines() if line.strip()]

    product_types: dict[str, Any] = {}
    for row in _rows(form, "pt", ["name", "options", "kind", "collection", "clothing"], errors):
        name = row["name"]
        if not name:
            continue  # an empty row, or a type that was cleared to delete it
        if name in product_types:
            errors.append(f"Product type '{name}' appears twice")
            continue
        if row["kind"] not in ("gendered", "fixed"):
            errors.append(f"Product type '{name}': choose a collection kind")
        if not row["collection"]:
            errors.append(f"Product type '{name}': collection name is required")
        options = _list(row["options"])
        product_types[name] = {
            "clothing": row["clothing"] in ("1", "on", "true"),
            "options": options or None,
            "collection": {"kind": row["kind"], "name": row["collection"]},
        }
    rules["product_types"] = product_types

    genders: dict[str, list[str]] = {}
    for row in _rows(form, "g", ["name", "words"], errors):
        if not row["name"]:
            continue
        words = _list(row["words"])
        if not words:
            errors.append(f"Gender '{row['name']}': enter at least one word")
        genders[row["name"]] = words
    rules["gender_terms"] = genders

    rules["gendered_collection_template"] = _text(form, "gendered_collection_template")
    tpl = rules["gendered_collection_template"]
    if "{name}" not in tpl or "{gender}" not in tpl:
        errors.append("Collection name template: must contain {name} and {gender}, e.g. {name} til {gender}")
    else:
        try:
            tpl.format(name="x", gender="y")
        except (KeyError, IndexError, ValueError):
            errors.append("Collection name template: only {name} and {gender} may be in braces")

    raw = _text(form, "advanced") or "{}"
    try:
        advanced = json.loads(raw)
        if not isinstance(advanced, dict):
            raise ValueError("not an object")
    except (json.JSONDecodeError, ValueError):
        errors.append("Other rules: must be a valid JSON object")
        advanced = {}
    unknown = sorted(set(advanced) - set(ADVANCED_RULE_KEYS))
    if unknown:
        errors.append(f"Other rules: unknown key(s) {', '.join(unknown)}")
    for key in ADVANCED_RULE_KEYS:
        if key in advanced:
            rules[key] = advanced[key]
    for key in ("required_metafields", "color_option_names", "plural_suffixes", "channels_exclude"):
        if key in rules and not (isinstance(rules[key], list) and all(isinstance(x, str) for x in rules[key])):
            errors.append(f"Other rules: {key} must be a list of text values")
    if "handle_transliteration" in rules and not (
            isinstance(rules["handle_transliteration"], dict)
            and all(isinstance(k, str) and isinstance(x, str) for k, x in rules["handle_transliteration"].items())):
        errors.append("Other rules: handle_transliteration must map text to text, e.g. {\"ø\": \"o\"}")

    if not errors:
        try:
            rules_from_dict(rules)
        except (ConfigError, TypeError) as e:
            errors.append(f"Rules: {e}")
    return rules, errors


def advanced_rules_json(rules: dict[str, Any]) -> str:
    return json.dumps({k: rules[k] for k in ADVANCED_RULE_KEYS if k in rules}, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------------- pipeline StoreConfig

def store_config(store: Store, *, vision_key_env: str | None = None) -> StoreConfig:
    """The pipeline's StoreConfig for a store row. The token is not part of it (the runner passes it to
    the Shopify client directly); `name` is the vendor name because step 3 compares the vendor to it."""
    brand = dict(store.brand_settings or {})
    brand["type"] = store.brand_detector
    if store.brand_detector == "google_vision":
        brand["api_key_env"] = vision_key_env
    return StoreConfig(
        name=store.vendor_name,
        slug=store.slug,
        shop_domain=store.shop_domain,
        token_env="",
        api_version=store.api_version,
        rules=rules_from_dict(store.rules or {}, f"store {store.slug} rules"),
        banned_words_file=Path(),
        banned_word_languages=store.banned_word_languages,
        image_quality=image_quality_from_dict(store.image_quality, f"store {store.slug} image_quality"),
        brand_detector=brand_detector_from_dict(brand, f"store {store.slug} brand_detector"),
    )
