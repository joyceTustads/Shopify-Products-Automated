"""Image quality measured with Pillow + OpenCV.

Metrics:
- width, height: from Pillow.
- sharpness: variance of the Laplacian on a grayscale copy resized so its longest side is
  1024 px. Resizing first makes the number comparable between big and small images.
- contrast: standard deviation of grey levels. A nearly blank or washed-out image scores low.

Rating:
- VERY_LOW: shortest side < very_low_min_side, or sharpness < very_low_sharpness,
            or contrast < very_low_contrast. Blocks activation.
- MID:      not very low, but below the "good" resolution or sharpness. May activate.
- GOOD:     meets both "good" thresholds.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from enum import StrEnum

import cv2
import numpy as np
from PIL import Image, UnidentifiedImageError

from ..config import ImageQualityConfig

ANALYSIS_LONG_SIDE = 1024


class Quality(StrEnum):
    GOOD = "good"
    MID = "mid"
    VERY_LOW = "very_low"
    UNREADABLE = "unreadable"


@dataclass
class QualityResult:
    rating: Quality
    width: int
    height: int
    sharpness: float
    contrast: float
    reasons: list[str]


def measure(image_bytes: bytes) -> tuple[int, int, float, float]:
    with Image.open(io.BytesIO(image_bytes)) as im:
        im.load()
        width, height = im.size
        grey = im.convert("L")
    scale = ANALYSIS_LONG_SIDE / max(width, height)
    if scale < 1:
        grey = grey.resize((max(1, round(width * scale)), max(1, round(height * scale))), Image.Resampling.LANCZOS)
    arr = np.asarray(grey, dtype=np.uint8)
    sharpness = float(cv2.Laplacian(arr, cv2.CV_64F).var())
    contrast = float(arr.std())
    return width, height, sharpness, contrast


def rate(image_bytes: bytes, cfg: ImageQualityConfig) -> QualityResult:
    try:
        width, height, sharpness, contrast = measure(image_bytes)
    except (UnidentifiedImageError, OSError, ValueError) as e:
        return QualityResult(Quality.UNREADABLE, 0, 0, 0.0, 0.0, [f"image could not be read: {type(e).__name__}"])

    short = min(width, height)
    very_low: list[str] = []
    if short < cfg.very_low_min_side:
        very_low.append(f"resolution {width}x{height} is below the minimum {cfg.very_low_min_side}px")
    if sharpness < cfg.very_low_sharpness:
        very_low.append(f"very blurry (sharpness {sharpness:.1f} < {cfg.very_low_sharpness})")
    if contrast < cfg.very_low_contrast:
        very_low.append(f"almost no contrast (std {contrast:.1f} < {cfg.very_low_contrast})")
    if very_low:
        return QualityResult(Quality.VERY_LOW, width, height, sharpness, contrast, very_low)

    mid: list[str] = []
    if short < cfg.good_min_side:
        mid.append(f"resolution {width}x{height} is below the preferred {cfg.good_min_side}px")
    if sharpness < cfg.good_min_sharpness:
        mid.append(f"somewhat soft (sharpness {sharpness:.1f} < {cfg.good_min_sharpness})")
    if mid:
        return QualityResult(Quality.MID, width, height, sharpness, contrast, mid)
    return QualityResult(Quality.GOOD, width, height, sharpness, contrast,
                         [f"{width}x{height}, sharpness {sharpness:.1f}, contrast {contrast:.1f}"])
