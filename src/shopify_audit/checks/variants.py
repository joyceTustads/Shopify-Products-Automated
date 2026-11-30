"""Step 6: every variant shows the product image that matches its colour.

How an image is matched to a colour:
  - the image alt text or file name contains the colour value as a whole word
    (e.g. alt "Svart jakke" or file "bomber_svart_1.jpg" matches colour "Svart"), or
  - the product has only one colour, so every product image shows that colour.
A variant whose current image already matches passes. If a matching image exists, the variant
gets the first one (by position). If none matches, the variant is flagged and no image is assigned.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from ..models import Change, Flag, Media, Product, Status, StepResult
from .banned_words import normalize
from .handle import DEFAULT_TRANSLIT

STEP = "6_variant_images"


def _words(s: str) -> set[str]:
    """Lowercase words with Nordic letters folded (rød -> rod), so file names like jakke-rod-1.jpg match."""
    folded = "".join(DEFAULT_TRANSLIT.get(ch, ch) for ch in normalize(s))
    return set(re.findall(r"[a-z0-9]+", folded))


def images_for_color(color: str, media: list[Media]) -> list[Media]:
    want = _words(color)
    if not want:
        return []
    out = []
    for m in media:
        name = urlparse(m.url).path.rsplit("/", 1)[-1].rsplit(".", 1)[0].replace("_", " ").replace("-", " ")
        if want <= _words(m.alt) or want <= _words(name):
            out.append(m)
    return sorted(out, key=lambda m: m.position)


def check(p: Product, ctx) -> StepResult:
    color_names = {n.lower() for n in ctx.rules.color_option_names}
    color_opt = next((n for n, _ in p.options if n.lower() in color_names), None)
    if color_opt is None:
        return StepResult(STEP, Status.PASS, notes=["no colour option; variant images not required"])
    if not p.media:
        return StepResult.from_flags(STEP, [Flag(STEP, Status.FLAG, "product has no images to assign to variants")])

    colors = sorted({v.options.get(color_opt, "") for v in p.variants})
    by_color: dict[str, list[Media]] = {c: images_for_color(c, p.media) for c in colors}
    if len(colors) == 1 and not by_color[colors[0]]:
        by_color[colors[0]] = sorted(p.media, key=lambda m: m.position)  # single colour: all images show it

    owner_of: dict[str, str] = {m.id: c for c, ms in by_color.items() for m in ms}
    flags: list[Flag] = []
    assign: dict[str, str] = {}
    notes: list[str] = []
    unmatched: dict[str, list[str]] = {}
    unverified: dict[str, list[str]] = {}
    fixes: dict[tuple[str, str, int], list[str]] = {}
    for v in p.variants:
        color = v.options.get(color_opt, "")
        candidates = by_color.get(color, [])
        current = v.media_ids[0] if v.media_ids else None
        if current and current in {m.id for m in candidates}:
            continue
        if candidates:
            assign[v.id] = candidates[0].id
            was = "no image" if not current else f"image of '{owner_of.get(current, 'unknown colour')}'"
            fixes.setdefault((color, was, candidates[0].position), []).append(v.title)
        elif current:
            unverified.setdefault(color, []).append(v.title)
        else:
            unmatched.setdefault(color, []).append(v.title)

    for (color, was, pos), titles in fixes.items():
        notes.append(f"{len(titles)} '{color}' variant(s) with {was} -> image {pos}")
    for color, titles in unmatched.items():
        flags.append(Flag(STEP, Status.FLAG, f"no image matches {color_opt} '{color}'; variants left without an image: "
                          + ", ".join(titles), subject=color))
    for color, titles in unverified.items():
        flags.append(Flag(STEP, Status.FLAG, f"cannot confirm the images of {color_opt} '{color}' variants show that "
                          "colour (no image alt text or file name names it): " + ", ".join(titles), subject=color))

    changes = []
    if assign:
        changes.append(Change(STEP, "set_variant_media", f"set images on {len(assign)} variant(s)",
                              {"variant_media": assign}))
    if not flags and not assign:
        notes.append("every variant has the image of its colour")
    return StepResult.from_flags(STEP, flags, notes=notes, changes=changes)
