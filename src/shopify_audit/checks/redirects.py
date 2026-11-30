"""Redirects for changed handles.

A product counts as "ever public" if it has a publishedAt date or is published on any channel.
Then changing its handle plans /products/<old> -> /products/<new>, unless that exact redirect exists.
"""

from __future__ import annotations

from ..models import Change, Product


def ever_public(p: Product) -> bool:
    return bool(p.published_at) or bool(p.publication_ids)


def plan_redirect(p: Product, new_handle: str, ctx) -> tuple[Change | None, str | None]:
    """Returns (change to make, None) or (None, reason to flag). (None, None) means nothing to do."""
    if not p.handle or not ever_public(p):
        return None, None
    path, target = f"/products/{p.handle}", f"/products/{new_handle}"
    existing = ctx.gateway.redirect_target(path)
    if existing == target:
        return None, None
    if existing:
        return None, f"a redirect from {path} already points to {existing}; not overwriting it"
    return Change("7_handle", "create_redirect", f"redirect {path} -> {target}",
                  {"path": path, "target": target}), None
