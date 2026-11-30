"""Runs steps 1-7 in order for each archived product, then decides step 8 (activate)."""

from __future__ import annotations

import logging
from collections.abc import Callable

from .checks import channels, collections, content, handle, images, variants, vendor
from .context import AuditContext
from .models import Change, Flag, Product, ProductAudit, Status, StepResult
from .tokens import mask

log = logging.getLogger(__name__)

STEPS: list[tuple[str, Callable[[Product, AuditContext], StepResult]]] = [
    (content.STEP, content.check),
    (images.STEP, images.check),
    (vendor.STEP, vendor.check),
    (channels.STEP, channels.check),
    (collections.STEP, collections.check),
    (variants.STEP, variants.check),
    (handle.STEP, handle.check),
]
ACTIVATE_STEP = "8_activate"


def audit_product(p: Product, ctx: AuditContext) -> ProductAudit:
    audit = ProductAudit(product_id=p.id, title=p.title, handle=p.handle)
    for name, fn in STEPS:
        try:
            result = fn(p, ctx)
        except Exception as e:  # noqa: BLE001 - one broken step must not stop the run; it blocks this product
            log.exception("step %s crashed for %s", name, p.id)
            result = StepResult.from_flags(name, [Flag(name, Status.FLAG, f"step crashed: {mask(repr(e))[:300]}")])
        audit.steps.append(result)

    if audit.outcome == "would_activate":
        audit.steps.append(StepResult(ACTIVATE_STEP, Status.PASS, notes=["all checks passed; will set status ACTIVE"],
                                      changes=[Change(ACTIVATE_STEP, "activate", "set status ARCHIVED -> ACTIVE",
                                                      {"status": "ACTIVE"})]))
    else:
        failing = [s.step for s in audit.steps if s.status != Status.PASS]
        audit.steps.append(StepResult(ACTIVATE_STEP, Status.PASS,
                                      notes=[f"stays ARCHIVED; not passing: {', '.join(failing)}"]))
    return audit


def audit_store(ctx: AuditContext, products: list[Product] | None = None) -> list[ProductAudit]:
    products = ctx.gateway.archived_products() if products is None else products
    log.info("%s: auditing %d archived product(s)", ctx.store.slug, len(products))
    return [audit_product(p, ctx) for p in sorted(products, key=lambda p: p.id)]
