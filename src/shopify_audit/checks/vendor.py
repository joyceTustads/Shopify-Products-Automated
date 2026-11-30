"""Step 3: vendor must equal the store's name exactly. Proposes a fix; never flags."""

from __future__ import annotations

from ..models import Change, Product, Status, StepResult

STEP = "3_vendor"


def check(p: Product, ctx) -> StepResult:
    want = ctx.store.name
    if p.vendor == want:
        return StepResult(STEP, Status.PASS, notes=[f"vendor is '{want}'"])
    return StepResult(STEP, Status.PASS, notes=[f"vendor '{p.vendor}' will be set to '{want}'"],
                      changes=[Change(STEP, "set_vendor", f"set vendor '{p.vendor}' -> '{want}'", {"vendor": want})])
