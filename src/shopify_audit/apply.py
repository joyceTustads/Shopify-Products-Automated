"""--apply: write the approved changes for ONE store, only for products that passed.

Safety rules implemented here:
- Only products marked would_activate in the approved dry-run report are touched.
- Each product is re-audited from fresh data just before writing. If it no longer passes, or its
  planned changes differ from the approved report, it is skipped.
- Every write is preceded by a read: if the target state is already there, nothing is sent
  (idempotent: no duplicate collections, redirects or channel publications).
- A write is sent once. If it errors, the record is re-read to see whether it landed. It is never
  retried blindly. Any unconfirmed write stops that product; it is not activated.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .checks.collections import collection_key
from .context import AuditContext
from .models import Change, Product, ProductAudit
from .pipeline import audit_product
from .shopify.client import WriteError
from .tokens import mask

log = logging.getLogger(__name__)

# Order in which change kinds are applied; activation is always last.
APPLY_ORDER = ["set_vendor", "set_handle", "create_redirect", "set_variant_media",
               "add_to_collection", "create_collection_and_add", "publish", "activate"]


@dataclass
class Outcome:
    kind: str
    result: str  # applied | already_done | applied_confirmed_after_error | failed | skipped
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "result": self.result, "detail": self.detail}


class ApplyAbort(Exception):
    pass


def _comparable(changes: list[dict[str, Any]] | list[Change]) -> list[str]:
    """Change list in a form that ignores harmless differences between dry run and apply time."""
    out = []
    for c in changes:
        kind = c["kind"] if isinstance(c, dict) else c.kind
        payload = dict(c["payload"] if isinstance(c, dict) else c.payload)
        if kind in ("add_to_collection", "create_collection_and_add"):
            # the collection may have been created by an earlier product in this same apply run
            kind, payload = "collection", {"title": payload.get("collection_title", "").casefold()}
        out.append(kind + json.dumps(payload, sort_keys=True, ensure_ascii=False))
    return sorted(out)


def _do(kind: str, already: Callable[[], bool], write: Callable[[], Any]) -> Outcome:
    """Read first; write once; on error re-read to confirm. Never retries the write."""
    if already():
        return Outcome(kind, "already_done")
    try:
        write()
    except WriteError as e:
        if already():
            return Outcome(kind, "applied_confirmed_after_error", mask(e))
        return Outcome(kind, "failed", mask(e))
    if not already():
        return Outcome(kind, "failed", "write returned OK but a re-read does not show the change")
    return Outcome(kind, "applied")


class Applier:
    def __init__(self, ctx: AuditContext):
        self.ctx = ctx
        self.g = ctx.gateway

    def _fresh(self, pid: str) -> Product:
        p = self.g.get_product(pid)
        if p is None:
            raise ApplyAbort(f"product {pid} no longer exists")
        return p

    def apply_change(self, pid: str, c: Change) -> Outcome:
        k, pl = c.kind, c.payload
        if k == "set_vendor":
            return _do(k, lambda: self._fresh(pid).vendor == pl["vendor"],
                       lambda: self.g.update_product(pid, {"vendor": pl["vendor"]}))
        if k == "set_handle":
            owner = self.g.product_id_for_handle(pl["handle"])
            if owner and owner != pid:
                return Outcome(k, "failed", f"handle '{pl['handle']}' was taken by {owner} since the dry run")
            return _do(k, lambda: self._fresh(pid).handle == pl["handle"],
                       lambda: self.g.update_product(pid, {"handle": pl["handle"]}))
        if k == "create_redirect":
            return _do(k, lambda: self.g.redirect_target(pl["path"]) == pl["target"],
                       lambda: self.g.create_redirect(pl["path"], pl["target"]))
        if k == "set_variant_media":
            want: dict[str, str] = pl["variant_media"]

            def done() -> bool:
                cur = {v.id: (v.media_ids[0] if v.media_ids else None) for v in self._fresh(pid).variants}
                return all(cur.get(v) == m for v, m in want.items())

            def write() -> None:
                cur = {v.id: (v.media_ids[0] if v.media_ids else None) for v in self._fresh(pid).variants}
                self.g.set_variant_media(pid, {v: m for v, m in want.items() if cur.get(v) != m})
            return _do(k, done, write)
        if k in ("add_to_collection", "create_collection_and_add"):
            return self._collection(pid, pl["collection_title"], k)
        if k == "publish":
            want_ids = set(pl["publication_ids"])

            def write_pub() -> None:
                missing = sorted(want_ids - set(self._fresh(pid).publication_ids))
                self.g.publish(pid, missing)
            return _do(k, lambda: want_ids <= set(self._fresh(pid).publication_ids), write_pub)
        if k == "activate":
            return _do(k, lambda: self._fresh(pid).status == "ACTIVE",
                       lambda: self.g.update_product(pid, {"status": "ACTIVE"}))
        return Outcome(k, "failed", f"unknown change kind {k}")

    def _collection(self, pid: str, title: str, kind: str) -> Outcome:
        def find():
            return next((c for c in self.g.collections() if c.title.strip().casefold() == title.strip().casefold()), None)

        coll = find()
        created = ""
        if coll is None:
            key = collection_key(title, self.ctx.rules.plural_suffixes)
            near = [c.title for c in self.g.collections() if collection_key(c.title, self.ctx.rules.plural_suffixes) == key]
            if near:
                return Outcome(kind, "failed", f"near-duplicate collection appeared since the dry run: {near}")
            res = _do("create_collection", lambda: find() is not None, lambda: self.g.create_collection(title))
            if res.result == "failed":
                return Outcome(kind, "failed", f"could not create collection '{title}': {res.detail}")
            coll = find()
            created = f"created manual collection '{title}'; "
            self.ctx.__dict__.pop("collections", None)  # drop the cached list so later products see it
        if coll.is_smart:
            return Outcome(kind, "failed", f"'{coll.title}' is a smart collection; cannot add products manually")
        res = _do(kind, lambda: any(c.id == coll.id for c in self._fresh(pid).collections),
                  lambda: self.g.add_to_collection(coll.id, pid))
        res.detail = (created + res.detail).strip("; ")
        return res

    def apply_product(self, p: Product, approved: dict[str, Any]) -> tuple[ProductAudit, list[Outcome]]:
        audit = audit_product(p, self.ctx)
        if audit.outcome != "would_activate":
            return audit, [Outcome("product", "skipped", f"no longer passes on fresh data (now {audit.outcome})")]
        approved_changes = [c for st in approved["steps"] for c in st["changes"]]
        if _comparable(audit.changes) != _comparable(approved_changes):
            return audit, [Outcome("product", "skipped",
                                   "planned changes differ from the approved report; run a new dry run and review it")]
        results: list[Outcome] = []
        for c in sorted(audit.changes, key=lambda c: APPLY_ORDER.index(c.kind)):
            try:
                r = self.apply_change(p.id, c)
            except ApplyAbort as e:
                r = Outcome(c.kind, "failed", str(e))
            except Exception as e:  # noqa: BLE001 - e.g. a confirming read failed; stop this product
                r = Outcome(c.kind, "failed", f"unexpected error: {mask(repr(e))[:300]}")
            results.append(r)
            log.info("%s %s: %s %s", p.handle, r.kind, r.result, r.detail)
            if r.result == "failed":
                results.append(Outcome("product", "stopped", "remaining changes skipped; product not activated"))
                break
        return audit, results


def apply_store(ctx: AuditContext, approved_report: dict[str, Any]):
    """Returns (fresh audits of the approved products, {product_id: [outcome dicts]})."""
    approved = {p["product_id"]: p for p in approved_report["products"] if p["outcome"] == "would_activate"}
    applier = Applier(ctx)
    audits, results = [], {}
    for pid in sorted(approved):
        p = ctx.gateway.get_product(pid)
        if p is None or p.status != "ARCHIVED":
            results[pid] = [Outcome("product", "skipped",
                                    "product no longer exists" if p is None else f"status is now {p.status}").to_dict()]
            continue
        audit, outcomes = applier.apply_product(p, approved[pid])
        audits.append(audit)
        results[pid] = [o.to_dict() for o in outcomes]
    return audits, results
