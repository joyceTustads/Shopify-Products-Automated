"""Load and validate config/stores.json and the per-store rules files."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


class ConfigError(ValueError):
    pass


@dataclass
class ImageQualityConfig:
    good_min_side: int = 800          # px, shortest side for "acceptable" quality
    good_min_sharpness: float = 100.0  # Laplacian variance at 1024px longest side
    very_low_min_side: int = 300       # below this: VERY LOW, never activate
    very_low_sharpness: float = 15.0   # below this: VERY LOW (very blurry)
    very_low_contrast: float = 8.0     # grey-level std dev; below this the image is nearly blank


@dataclass
class BrandDetectorConfig:
    type: str = "stub"                 # "stub" | "google_vision"
    api_key_env: str | None = None     # google_vision only
    logo_branded_score: float = 0.60   # logo score at or above this: BRANDED
    logo_unclear_score: float = 0.30   # logo score in [unclear, branded): UNCLEAR
    brand_watchlist: list[str] = field(default_factory=list)  # brand names that make an image BRANDED if seen
    unclear_on_full_web_matches: bool = False
    stub_results: dict[str, dict[str, Any]] = field(default_factory=dict)  # tests / demos only


@dataclass
class Rules:
    body_keys: list[str] = field(default_factory=list)
    required_metafields: list[str] = field(default_factory=list)  # "namespace.key"
    color_option_names: list[str] = field(default_factory=lambda: ["Color", "Colour"])
    product_types: dict[str, dict[str, Any]] = field(default_factory=dict)
    gender_terms: dict[str, list[str]] = field(default_factory=dict)
    gendered_collection_template: str = "{name} {gender}"
    handle_transliteration: dict[str, str] = field(default_factory=dict)
    plural_suffixes: list[str] = field(default_factory=lambda: ["s"])
    channels_exclude: list[str] = field(default_factory=lambda: ["Point of Sale"])


@dataclass
class StoreConfig:
    name: str            # exact vendor string
    slug: str            # used for --store and reports/<slug>/
    shop_domain: str
    token_env: str       # NAME of the env var that holds the Admin API token
    api_version: str
    rules: Rules
    banned_words_file: Path
    banned_word_languages: list[str] | None  # None = all languages in the file
    image_quality: ImageQualityConfig
    brand_detector: BrandDetectorConfig


def _require(d: dict[str, Any], key: str, where: str) -> Any:
    if key not in d or d[key] in (None, ""):
        raise ConfigError(f"{where}: missing required field '{key}'")
    return d[key]


def _dataclass_from(cls: type, data: dict[str, Any] | None, where: str) -> Any:
    data = data or {}
    known = set(cls.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"{where}: unknown field(s) {sorted(unknown)}")
    return cls(**data)


def rules_from_dict(data: dict[str, Any], where: str = "rules") -> Rules:
    """Rules from a dict shaped like a rules file (the web app keeps them in its database)."""
    data = {k: v for k, v in data.items() if k not in ("_comment", "_source")}
    return _dataclass_from(Rules, data, where)


def image_quality_from_dict(data: dict[str, Any] | None, where: str = "image_quality") -> ImageQualityConfig:
    return _dataclass_from(ImageQualityConfig, data, where)


def brand_detector_from_dict(data: dict[str, Any] | None, where: str = "brand_detector") -> BrandDetectorConfig:
    return _dataclass_from(BrandDetectorConfig, data, where)


def load_rules(path: Path) -> Rules:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(f"Rules file not found: {path}") from e
    return rules_from_dict(data, str(path))


def load_stores(config_path: str | Path) -> list[StoreConfig]:
    config_path = Path(config_path)
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(f"Store config not found: {config_path}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"{config_path} is not valid JSON: {e}") from e

    base = config_path.parent
    api_version = data.get("api_version", "2026-10")
    default_banned = data.get("banned_words_file", "banned_words.txt")
    stores_raw = _require(data, "stores", str(config_path))
    if not isinstance(stores_raw, list) or not stores_raw:
        raise ConfigError(f"{config_path}: 'stores' must be a non-empty list")

    stores: list[StoreConfig] = []
    seen: set[str] = set()
    for i, s in enumerate(stores_raw):
        where = f"{config_path} stores[{i}]"
        if "token" in s or "access_token" in s:
            raise ConfigError(f"{where}: never put a token in stores.json; use 'token_env' with an env var name")
        name = _require(s, "name", where)
        slug = _require(s, "slug", where)
        if not SLUG_RE.match(slug):
            raise ConfigError(f"{where}: slug '{slug}' must be lowercase letters, digits and hyphens")
        if slug in seen:
            raise ConfigError(f"{where}: duplicate slug '{slug}'")
        seen.add(slug)
        domain = _require(s, "shop_domain", where)
        if not domain.endswith(".myshopify.com"):
            raise ConfigError(f"{where}: shop_domain must be the *.myshopify.com domain")
        token_env = _require(s, "token_env", where)
        if not ENV_RE.match(token_env):
            raise ConfigError(f"{where}: token_env must be an environment variable NAME like SHOPIFY_TOKEN_MY_STORE")
        rules = load_rules(base / _require(s, "rules_file", where))
        stores.append(
            StoreConfig(
                name=name,
                slug=slug,
                shop_domain=domain,
                token_env=token_env,
                api_version=s.get("api_version", api_version),
                rules=rules,
                banned_words_file=base / s.get("banned_words_file", default_banned),
                banned_word_languages=s.get("banned_word_languages"),
                image_quality=image_quality_from_dict(s.get("image_quality"), f"{where}.image_quality"),
                brand_detector=brand_detector_from_dict(s.get("brand_detector"), f"{where}.brand_detector"),
            )
        )
    return stores


def select_store(stores: list[StoreConfig], slug_or_name: str) -> StoreConfig:
    for s in stores:
        if slug_or_name in (s.slug, s.name):
            return s
    raise ConfigError(f"No store '{slug_or_name}' in config. Known: {', '.join(s.slug for s in stores)}")
