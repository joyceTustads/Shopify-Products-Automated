import json

import httpx
import pytest

from shopify_audit.checks import images
from shopify_audit.checks.image_brand import (
    BrandVerdict, GoogleVisionBrandDetector, StubBrandDetector, interpret_vision_response,
)
from shopify_audit.config import BrandDetectorConfig
from shopify_audit.models import Media, Status

from .conftest import make_image, make_product

CFG = BrandDetectorConfig(type="google_vision", api_key_env="VISION_KEY", brand_watchlist=["Nike"])


@pytest.mark.parametrize("resp, verdict", [
    ({"logoAnnotations": [{"description": "Adidas", "score": 0.82}]}, BrandVerdict.BRANDED),
    ({"logoAnnotations": [{"description": "Adidas", "score": 0.45}]}, BrandVerdict.UNCLEAR),
    ({"logoAnnotations": [{"description": "Adidas", "score": 0.10}]}, BrandVerdict.CLEAN),
    ({}, BrandVerdict.CLEAN),
    ({"webDetection": {"webEntities": [{"description": "Nike Air jacket", "score": 0.7}]}}, BrandVerdict.BRANDED),
    ({"webDetection": {"bestGuessLabels": [{"label": "black bomber jacket"}]}}, BrandVerdict.CLEAN),
    ({"error": {"message": "bad image"}}, BrandVerdict.UNCLEAR),
])
def test_interpret_vision_response(resp, verdict):
    assert interpret_vision_response(resp, CFG).verdict == verdict


def test_full_web_matches_optional_unclear():
    resp = {"webDetection": {"fullMatchingImages": [{"url": "x"}]}}
    assert interpret_vision_response(resp, CFG).verdict == BrandVerdict.CLEAN
    cfg = BrandDetectorConfig(unclear_on_full_web_matches=True)
    assert interpret_vision_response(resp, cfg).verdict == BrandVerdict.UNCLEAR


def test_stub_defaults_to_unclear():
    r = StubBrandDetector().review(b"", "u")
    assert r.verdict == BrandVerdict.UNCLEAR


def test_google_vision_sends_key_in_header_not_url(monkeypatch):
    monkeypatch.setenv("VISION_KEY", "AIzaSyFAKEFAKEFAKEFAKEFAKE1234")
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("x-goog-api-key")
        body = json.loads(request.content)
        seen["features"] = [f["type"] for f in body["requests"][0]["features"]]
        return httpx.Response(200, json={"responses": [{"logoAnnotations": [{"description": "Puma", "score": 0.9}]}]})

    det = GoogleVisionBrandDetector(CFG, http=httpx.Client(transport=httpx.MockTransport(handler)))
    r = det.review(b"img", "https://cdn/x.jpg")
    assert r.verdict == BrandVerdict.BRANDED and r.confidence == pytest.approx(0.9)
    assert "AIza" not in seen["url"] and seen["key"].startswith("AIza")
    assert seen["features"] == ["LOGO_DETECTION", "WEB_DETECTION"]


def test_google_vision_failure_is_unclear_and_masked(monkeypatch, caplog):
    monkeypatch.setenv("VISION_KEY", "AIzaSyFAKEFAKEFAKEFAKEFAKE1234")
    monkeypatch.setattr("time.sleep", lambda s: None)
    det = GoogleVisionBrandDetector(CFG, http=httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    r = det.review(b"img", "u")
    assert r.verdict == BrandVerdict.UNCLEAR
    assert "AIzaSyFAKE" not in caplog.text + " ".join(r.reasons)


# ---- step 2 decision logic -----------------------------------------------------------------

def _ctx_with(make_ctx, kind="sharp", verdict="clean", size=(1000, 1000)):
    p = make_product()
    url = p.media[0].url
    return p, make_ctx([p], images={url: make_image(kind, size)}, brand={url: {"verdict": verdict, "confidence": 0.8}})


def test_step2_clean_good_passes(make_ctx):
    p, ctx = _ctx_with(make_ctx)
    r = images.check(p, ctx)
    assert r.status == Status.PASS and r.details["images"][0]["decision"] == "clean_good"


def test_step2_clean_mid_quality_passes(make_ctx):
    p, ctx = _ctx_with(make_ctx, size=(500, 500))
    r = images.check(p, ctx)
    assert r.status == Status.PASS and r.details["images"][0]["decision"] == "clean_mid"


def test_step2_branded_blocks_with_confidence(make_ctx):
    p, ctx = _ctx_with(make_ctx, verdict="branded")
    r = images.check(p, ctx)
    assert r.status == Status.BLOCK and r.flags[0].confidence == pytest.approx(0.8)


def test_step2_unclear_flags_for_review(make_ctx):
    p, ctx = _ctx_with(make_ctx, verdict="unclear")
    assert images.check(p, ctx).status == Status.FLAG


def test_step2_very_low_quality_blocks_and_skips_brand_review(make_ctx):
    p, ctx = _ctx_with(make_ctx, kind="blurry", verdict="clean")
    r = images.check(p, ctx)
    assert r.status == Status.BLOCK and "brand" not in r.details["images"][0]


def test_step2_no_images_blocks(make_ctx):
    p = make_product(media=[])
    assert images.check(p, make_ctx([p], images={})).status == Status.BLOCK


def test_step2_download_failure_flags(make_ctx):
    p = make_product(media=[Media("m9", "https://cdn.test/missing.png", position=1)])
    ctx = make_ctx([p], images={})
    assert images.check(p, ctx).status == Status.FLAG
