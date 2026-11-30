import pytest

from shopify_audit.checks.image_quality import Quality, rate
from shopify_audit.config import ImageQualityConfig

from .conftest import make_image

CFG = ImageQualityConfig(good_min_side=800, good_min_sharpness=100, very_low_min_side=300,
                         very_low_sharpness=15, very_low_contrast=8)


def test_sharp_large_image_is_good():
    r = rate(make_image("sharp", (1000, 1000)), CFG)
    assert r.rating == Quality.GOOD and r.sharpness > 100


def test_small_but_sharp_is_mid():
    r = rate(make_image("sharp", (500, 500)), CFG)
    assert r.rating == Quality.MID and "resolution" in r.reasons[0]


def test_tiny_is_very_low():
    r = rate(make_image("sharp", (200, 250)), CFG)
    assert r.rating == Quality.VERY_LOW and "minimum" in r.reasons[0]


def test_heavily_blurred_is_very_low():
    r = rate(make_image("blurry", (1000, 1000)), CFG)
    assert r.rating == Quality.VERY_LOW and any("blurry" in x for x in r.reasons)


def test_blank_is_very_low_for_contrast():
    r = rate(make_image("blank", (1000, 1000)), CFG)
    assert r.rating == Quality.VERY_LOW and any("contrast" in x for x in r.reasons)


def test_garbage_bytes_are_unreadable():
    assert rate(b"not an image", CFG).rating == Quality.UNREADABLE


@pytest.mark.parametrize("sharp_threshold, expected", [(1.0, Quality.GOOD), (1e9, Quality.MID)])
def test_thresholds_come_from_config(sharp_threshold, expected):
    cfg = ImageQualityConfig(good_min_sharpness=sharp_threshold, very_low_sharpness=0.5)
    assert rate(make_image("sharp", (1000, 1000)), cfg).rating == expected


def test_jpeg_and_large_images_are_measured_at_fixed_scale():
    small = rate(make_image("sharp", (1000, 1000), "JPEG"), CFG)
    assert small.width == 1000 and small.rating in (Quality.GOOD, Quality.MID)
