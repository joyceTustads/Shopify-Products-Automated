"""Step 7: the handle equals the title in URL form. Collisions are flagged, never auto-numbered.

If the handle changes and the product was ever public, a redirect /products/<old> -> /products/<new>
is planned (see redirects.py).
"""

from __future__ import annotations

import re
import unicodedata

from ..models import Change, Flag, Product, Status, StepResult
from .redirects import plan_redirect

STEP = "7_handle"

DEFAULT_TRANSLIT = {"æ": "ae", "ø": "o", "å": "a", "ß": "ss", "œ": "oe", "ł": "l", "đ": "d", "þ": "th"}


def slugify(title: str, transliteration: dict[str, str] | None = None) -> str:
    table = {**DEFAULT_TRANSLIT, **(transliteration or {})}
    s = title.lower()
    s = "".join(table.get(ch, ch) for ch in s)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"['’`´]", "", s)          # don't -> dont
    s = re.sub(r"[^a-z0-9]+", "-", s)      # everything else -> hyphen
    return s.strip("-")


def check(p: Product, ctx) -> StepResult:
    want = slugify(p.title, ctx.rules.handle_transliteration)
    if not want:
        return StepResult.from_flags(STEP, [Flag(STEP, Status.BLOCK, "title gives an empty handle")])
    if p.handle == want:
        ctx.claimed_handles.setdefault(want, p.id)
        return StepResult(STEP, Status.PASS, notes=[f"handle '{want}' matches the title"])

    owner = ctx.gateway.product_id_for_handle(want)
    claimed_by = ctx.claimed_handles.get(want)
    if (owner and owner != p.id) or (claimed_by and claimed_by != p.id):
        other = owner if owner and owner != p.id else claimed_by
        return StepResult.from_flags(STEP, [Flag(STEP, Status.FLAG,
            f"handle should be '{want}' but it is already used by {other}; resolve manually (no auto-numbering)")],
            details={"current": p.handle, "expected": want})
    ctx.claimed_handles[want] = p.id

    changes = [Change(STEP, "set_handle", f"change handle '{p.handle}' -> '{want}'",
                      {"old_handle": p.handle, "handle": want})]
    notes = [f"handle '{p.handle}' will become '{want}'"]
    redirect, problem = plan_redirect(p, want, ctx)
    if redirect:
        changes.append(redirect)
        notes.append(redirect.description)
    flags = [Flag(STEP, Status.FLAG, problem)] if problem else []
    return StepResult.from_flags(STEP, flags, notes=notes, changes=changes,
                                 details={"current": p.handle, "expected": want})
