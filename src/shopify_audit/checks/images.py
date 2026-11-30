"""Step 2: every product image is free of brands/logos and good enough to publish.

Per-image decision (logged with reason and confidence):
  BRANDED                       -> BLOCK  (keep archived)
  VERY LOW quality / unreadable -> BLOCK  (do not activate)
  UNCLEAR brand status          -> FLAG   (keep archived, for your review)
  CLEAN and GOOD or MID quality -> ok
"""

from __future__ import annotations

import logging

from ..models import Flag, Product, Status, StepResult
from .image_brand import BrandVerdict
from .image_quality import Quality, rate

STEP = "2_images"
log = logging.getLogger(__name__)


def check(p: Product, ctx) -> StepResult:
    flags: list[Flag] = []
    details: list[dict] = []
    if not p.media:
        flags.append(Flag(STEP, Status.BLOCK, "product has no images"))
    for m in p.media:
        rec: dict = {"position": m.position, "url": m.url}
        try:
            data = ctx.gateway.fetch_image(m.url)
        except Exception as e:  # noqa: BLE001 - any download failure means we cannot judge the image
            flags.append(Flag(STEP, Status.FLAG, f"image {m.position} could not be downloaded ({type(e).__name__})",
                              subject=m.url))
            rec["decision"] = "download_failed"
            details.append(rec)
            continue

        q = rate(data, ctx.store.image_quality)
        rec.update(quality=str(q.rating), width=q.width, height=q.height,
                   sharpness=round(q.sharpness, 1), contrast=round(q.contrast, 1), quality_reasons=q.reasons)
        if q.rating in (Quality.VERY_LOW, Quality.UNREADABLE):
            flags.append(Flag(STEP, Status.BLOCK, f"image {m.position} quality {q.rating}: {'; '.join(q.reasons)}",
                              subject=m.url))
            rec["decision"] = "very_low_quality"
            log.info("%s image %s: VERY LOW (%s)", p.handle, m.position, "; ".join(q.reasons))
            details.append(rec)
            continue  # no point paying for a brand review of an unusable image

        b = ctx.brand_detector.review(data, m.url)
        rec.update(brand=str(b.verdict), brand_confidence=round(b.confidence, 2), brand_reasons=b.reasons,
                   brand_source=b.source)
        if b.verdict == BrandVerdict.BRANDED:
            flags.append(Flag(STEP, Status.BLOCK, f"image {m.position} is BRANDED: {'; '.join(b.reasons)}",
                              confidence=b.confidence, subject=m.url))
            rec["decision"] = "branded"
        elif b.verdict == BrandVerdict.UNCLEAR:
            flags.append(Flag(STEP, Status.FLAG, f"image {m.position} brand status UNCLEAR: {'; '.join(b.reasons)}",
                              confidence=b.confidence, subject=m.url))
            rec["decision"] = "unclear_review"
        else:
            rec["decision"] = f"clean_{q.rating}"
        log.info("%s image %s: %s (brand %s, confidence %.2f)", p.handle, m.position, rec["decision"],
                 b.verdict, b.confidence)
        details.append(rec)

    notes = [f"image {d['position']}: {d['decision']}" for d in details]
    return StepResult.from_flags(STEP, flags, notes=notes, details={"images": details})
