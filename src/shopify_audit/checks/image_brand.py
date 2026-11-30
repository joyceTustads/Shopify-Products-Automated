"""Brand / logo review behind a swappable interface.

BrandDetector.review(image_bytes, url) -> BrandResult(verdict, confidence, reasons)

Implementations:
- StubBrandDetector: no network. Returns UNCLEAR unless a fixed result is configured for the
  image URL. Used by every test and by --fixtures demo runs.
- GoogleVisionBrandDetector: Google Cloud Vision LOGO_DETECTION + WEB_DETECTION (the API closest
  to Google Lens). Called with httpx; the API key comes from an env var, is sent in a header (never
  in the URL) and is masked in errors.
"""

from __future__ import annotations

import base64
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx

from ..config import BrandDetectorConfig
from ..tokens import mask, read_secret, remember

log = logging.getLogger(__name__)

VISION_URL = "https://vision.googleapis.com/v1/images:annotate"


class BrandVerdict(StrEnum):
    CLEAN = "clean"
    BRANDED = "branded"
    UNCLEAR = "unclear"


@dataclass
class BrandResult:
    verdict: BrandVerdict
    confidence: float
    reasons: list[str] = field(default_factory=list)
    source: str = ""


class BrandDetector(ABC):
    name = "abstract"

    @abstractmethod
    def review(self, image_bytes: bytes, url: str) -> BrandResult: ...


class StubBrandDetector(BrandDetector):
    """Offline detector. Unknown images are UNCLEAR so nothing activates without a real review."""

    name = "stub"

    def __init__(self, fixed: dict[str, dict[str, Any]] | None = None):
        self.fixed = fixed or {}

    def review(self, image_bytes: bytes, url: str) -> BrandResult:
        if url in self.fixed:
            r = self.fixed[url]
            return BrandResult(BrandVerdict(r["verdict"]), float(r.get("confidence", 1.0)),
                               list(r.get("reasons", ["fixed stub result"])), self.name)
        return BrandResult(BrandVerdict.UNCLEAR, 0.0,
                           ["stub detector: no brand review performed; check manually or enable google_vision"],
                           self.name)


def interpret_vision_response(resp: dict[str, Any], cfg: BrandDetectorConfig) -> BrandResult:
    """Turn one Vision `responses[i]` object into a verdict. Pure function, unit-tested with fixtures."""
    if "error" in resp:
        return BrandResult(BrandVerdict.UNCLEAR, 0.0, [f"vision error: {resp['error'].get('message', 'unknown')}"],
                           "google_vision")

    reasons: list[str] = []
    logos = sorted(resp.get("logoAnnotations", []), key=lambda l: l.get("score", 0), reverse=True)
    top = logos[0] if logos else None
    if top and top.get("score", 0) >= cfg.logo_branded_score:
        return BrandResult(BrandVerdict.BRANDED, float(top["score"]),
                           [f"logo detected: {top.get('description', '?')} (score {top['score']:.2f})"],
                           "google_vision")

    web = resp.get("webDetection", {}) or {}
    watch = {w.lower(): w for w in cfg.brand_watchlist}
    if watch:
        seen_texts = [e.get("description", "") for e in web.get("webEntities", [])]
        seen_texts += [b.get("label", "") for b in web.get("bestGuessLabels", [])]
        seen_texts += [p.get("pageTitle", "") for p in web.get("pagesWithMatchingImages", [])]
        for text in seen_texts:
            low = text.lower()
            for key, brand in watch.items():
                if key and key in low:
                    return BrandResult(BrandVerdict.BRANDED, 0.9,
                                       [f"watch-listed brand '{brand}' found in web match: {text[:80]}"],
                                       "google_vision")

    if top and top.get("score", 0) >= cfg.logo_unclear_score:
        return BrandResult(BrandVerdict.UNCLEAR, float(top["score"]),
                           [f"possible logo: {top.get('description', '?')} (score {top['score']:.2f}); review manually"],
                           "google_vision")

    full = web.get("fullMatchingImages", [])
    if cfg.unclear_on_full_web_matches and full:
        return BrandResult(BrandVerdict.UNCLEAR, 0.5,
                           [f"identical image found on {len(full)} other web page(s); review manually"],
                           "google_vision")

    best_logo = float(top.get("score", 0)) if top else 0.0
    reasons.append("no logo above threshold" + (f" (best {best_logo:.2f})" if top else ""))
    if web.get("bestGuessLabels"):
        reasons.append("web best guess: " + ", ".join(b.get("label", "") for b in web["bestGuessLabels"][:3]))
    return BrandResult(BrandVerdict.CLEAN, round(1.0 - best_logo, 2), reasons, "google_vision")


class GoogleVisionBrandDetector(BrandDetector):
    name = "google_vision"

    def __init__(self, cfg: BrandDetectorConfig, http: httpx.Client | None = None, max_attempts: int = 3,
                 api_key: str | None = None):
        """The key comes from the env var named in cfg.api_key_env (CLI), or is passed in directly
        (the web app, which keeps it encrypted in its database)."""
        if api_key is None:
            if not cfg.api_key_env:
                raise ValueError("brand_detector.api_key_env must name the env var holding the Google Vision API key")
            api_key = read_secret(cfg.api_key_env)
        else:
            remember(api_key)
        self.cfg = cfg
        self._key = api_key
        self._http = http or httpx.Client(timeout=30)
        self.max_attempts = max_attempts

    def review(self, image_bytes: bytes, url: str) -> BrandResult:
        body = {"requests": [{
            "image": {"content": base64.b64encode(image_bytes).decode()},
            "features": [{"type": "LOGO_DETECTION", "maxResults": 10},
                         {"type": "WEB_DETECTION", "maxResults": 10}],
        }]}
        delay = 1.0
        for attempt in range(1, self.max_attempts + 1):  # this is a read-only call, so retrying is safe
            try:
                r = self._http.post(VISION_URL, json=body, headers={"x-goog-api-key": self._key})
                if r.status_code in (429, 500, 502, 503, 504) and attempt < self.max_attempts:
                    time.sleep(delay); delay *= 2
                    continue
                r.raise_for_status()
                return interpret_vision_response(r.json()["responses"][0], self.cfg)
            except (httpx.HTTPError, KeyError, ValueError) as e:
                if attempt < self.max_attempts:
                    time.sleep(delay); delay *= 2
                    continue
                log.warning("Vision request failed for %s: %s", url, mask(e))
                return BrandResult(BrandVerdict.UNCLEAR, 0.0, [f"vision request failed: {mask(type(e).__name__)}"],
                                   self.name)
        return BrandResult(BrandVerdict.UNCLEAR, 0.0, ["vision request failed"], self.name)


def build_detector(cfg: BrandDetectorConfig) -> BrandDetector:
    if cfg.type == "stub":
        return StubBrandDetector(cfg.stub_results)
    if cfg.type == "google_vision":
        return GoogleVisionBrandDetector(cfg)
    raise ValueError(f"unknown brand_detector.type '{cfg.type}' (use 'stub' or 'google_vision')")
