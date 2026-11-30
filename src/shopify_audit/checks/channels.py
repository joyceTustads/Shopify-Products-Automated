"""Step 4: the product is published to every online sales channel of the store."""

from __future__ import annotations

from ..models import Change, Flag, Product, Status, StepResult

STEP = "4_channels"


def check(p: Product, ctx) -> StepResult:
    online = ctx.online_publications
    if not online:
        return StepResult.from_flags(STEP, [Flag(STEP, Status.FLAG, "store has no online sales channels to publish to")])
    have = set(p.publication_ids)
    missing = [pub for pub in online if pub.id not in have]
    if not missing:
        return StepResult(STEP, Status.PASS, notes=[f"published on all {len(online)} online channel(s)"])
    names = ", ".join(pub.name for pub in missing)
    return StepResult(STEP, Status.PASS, notes=[f"will publish to: {names}"],
                      changes=[Change(STEP, "publish", f"publish to {names}",
                                      {"publication_ids": [pub.id for pub in missing],
                                       "publication_names": [pub.name for pub in missing]})])
