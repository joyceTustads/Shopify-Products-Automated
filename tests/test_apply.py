"""Apply mode against the in-memory store: only approved passing products, read-before-write,
idempotent re-runs, and no blind retries."""

from shopify_audit.apply import apply_store
from shopify_audit.models import Collection
from shopify_audit.pipeline import audit_store
from shopify_audit.reporting import build_report

from .conftest import make_product
from .test_pipeline_and_reports import demo_ctx


def dry_run(ctx):
    return build_report(ctx.store.name, ctx.store.slug, audit_store(ctx), "dry_run")


def fresh_ctx(ctx):
    """A new context on the same store, like a second CLI run."""
    from shopify_audit.context import AuditContext
    return AuditContext(ctx.store, ctx.gateway, ctx.matcher, ctx.brand_detector)


def test_apply_changes_only_passing_products(store):
    ctx = demo_ctx(store)
    report = dry_run(ctx)
    _, results = apply_store(fresh_ctx(ctx), report)
    g = ctx.gateway
    assert set(results) == {"gid://shopify/Product/1", "gid://shopify/Product/9"}
    bomber = g.products["gid://shopify/Product/1"]
    assert bomber.status == "ACTIVE" and bomber.vendor == "Example Store"
    assert bomber.handle == "bomberjakke-med-ribbestrikket-krage-til-menn"
    assert g.redirects == {"/products/bomber-jacket-123": "/products/bomberjakke-med-ribbestrikket-krage-til-menn"}
    assert set(bomber.publication_ids) == {"gid://shopify/Publication/1", "gid://shopify/Publication/2",
                                           "gid://shopify/Publication/4"}  # not Point of Sale
    assert all(v.media_ids for v in bomber.variants)
    assert "gid://shopify/Product/1" in g.collection_members["gid://shopify/Collection/1"]
    # blocked / flagged products untouched
    for pid in ("2", "3", "4", "5", "6", "7", "8"):
        assert g.products[f"gid://shopify/Product/{pid}"].status == "ARCHIVED"
    touched = {w[1].get("id") or w[1].get("product") for w in g.writes}
    assert touched <= {"gid://shopify/Product/1", "gid://shopify/Product/9", None}
    # the lamp's collection was created as a manual collection
    assert [c.title for c in g.collections() if c.title == "Home Accessories"] == ["Home Accessories"]


def test_activation_is_the_last_write(store):
    ctx = demo_ctx(store)
    apply_store(fresh_ctx(ctx), dry_run(ctx))
    bomber_writes = [w for w in ctx.gateway.writes if (w[1].get("id") or w[1].get("product")) == "gid://shopify/Product/1"]
    assert bomber_writes[-1] == ("update_product", {"id": "gid://shopify/Product/1", "status": "ACTIVE"})


def test_rerun_is_idempotent(make_ctx):
    a = make_product(id="a", title="Vattert jakke til menn", tags=["Jakker til menn"], handle="x", collections=[], publication_ids=["pub1"],
                     published_at="2026-01-01")
    b = make_product(id="b", title="Dunjakke til menn", tags=["Jakker til menn"], handle="y", collections=[], publication_ids=[])
    ctx = make_ctx([a, b], collections=[])
    report = dry_run(ctx)
    assert report["summary"]["would_activate"] == 2
    apply_store(fresh_ctx(ctx), report)
    g = ctx.gateway
    writes_after_first = list(g.writes)
    assert [w[0] for w in writes_after_first].count("create_collection") == 1  # shared by both products
    # same approved report applied again: products are ACTIVE now, so they are skipped, no writes
    for p in g.products.values():
        p.status = "ARCHIVED"  # even if someone re-archived them, every write is skipped as already done
    _, results = apply_store(fresh_ctx(ctx), report)
    assert [w for w in g.writes if w[0] != "update_product"] == [w for w in writes_after_first if w[0] != "update_product"]
    assert len([c for c in g.collections() if c.title == "Jakker til menn"]) == 1
    assert len(g.redirects) == 1


def test_already_done_writes_are_skipped(make_ctx):
    p = make_product(vendor="Wrong")
    ctx = make_ctx([p])
    report = dry_run(ctx)
    ctx.gateway.products["p1"].vendor = "Test Store"  # someone fixed it by hand after the dry run
    _, results = apply_store(fresh_ctx(ctx), report)
    assert results["p1"][0]["result"] == "skipped"  # plan changed -> needs a fresh dry run
    assert ctx.gateway.writes == []


def test_failed_write_is_not_retried_and_stops_activation(make_ctx):
    p = make_product(vendor="Wrong")
    ctx = make_ctx([p])
    report = dry_run(ctx)
    ctx.gateway.fail_writes = {"update_product"}
    _, results = apply_store(fresh_ctx(ctx), report)
    kinds = [w[0] for w in ctx.gateway.writes]
    assert kinds == ["update_product:failed"]  # one attempt only
    assert results["p1"][0] == {"kind": "set_vendor", "result": "failed", "detail": "simulated failure for update_product"}
    assert results["p1"][-1]["result"] == "stopped"
    assert ctx.gateway.products["p1"].status == "ARCHIVED"


def test_write_error_after_it_landed_is_confirmed_by_reread(make_ctx):
    p = make_product(vendor="Wrong")
    ctx = make_ctx([p])
    report = dry_run(ctx)
    ctx.gateway.fail_writes_after_applying = {"update_product"}
    _, results = apply_store(fresh_ctx(ctx), report)
    assert [r["result"] for r in results["p1"]] == ["applied_confirmed_after_error", "applied_confirmed_after_error"]
    assert [w[0] for w in ctx.gateway.writes] == ["update_product", "update_product"]  # vendor, then status
    assert ctx.gateway.products["p1"].status == "ACTIVE"


def test_product_that_no_longer_passes_is_skipped(make_ctx):
    p = make_product()
    ctx = make_ctx([p])
    report = dry_run(ctx)
    ctx.gateway.products["p1"].title = "Premium jakke til kvinner"  # edited after the dry run
    _, results = apply_store(fresh_ctx(ctx), report)
    assert results["p1"][0]["result"] == "skipped" and "no longer passes" in results["p1"][0]["detail"]
    assert ctx.gateway.writes == []


def test_flagged_products_in_report_are_never_applied(make_ctx):
    p = make_product(title="Premium jakke til kvinner")
    ctx = make_ctx([p])
    report = dry_run(ctx)
    _, results = apply_store(fresh_ctx(ctx), report)
    assert results == {} and ctx.gateway.writes == []


def test_near_duplicate_collection_appearing_before_apply_fails_safely(make_ctx):
    p = make_product(collections=[])
    ctx = make_ctx([p], collections=[])
    report = dry_run(ctx)
    ctx.gateway._collections.append(Collection("dup", "Jakke til kvinner"))
    _, results = apply_store(fresh_ctx(ctx), report)
    assert results["p1"][0]["result"] == "skipped"  # fresh audit now flags the near-duplicate
    assert not [w for w in ctx.gateway.writes if w[0] == "create_collection"]


def test_each_write_kind_is_idempotent_when_repeated(make_ctx):
    """Apply the same change list twice through the executor: the second pass sends nothing."""
    from shopify_audit.apply import Applier
    from shopify_audit.pipeline import audit_product
    p = make_product(vendor="Wrong", handle="old", collections=[], publication_ids=["pub1"], published_at="2026-01-01",
                     variants=[v.__class__(v.id, v.title, v.options, v.sku, v.price, []) for v in make_product().variants])
    ctx = make_ctx([p], collections=[])
    changes = audit_product(p, ctx).changes
    assert {c.kind for c in changes} == {"set_vendor", "set_handle", "create_redirect", "set_variant_media",
                                         "create_collection_and_add", "publish", "activate"}
    applier = Applier(fresh_ctx(ctx))
    first = [applier.apply_change("p1", c).result for c in changes]
    n_writes = len(ctx.gateway.writes)
    second = [applier.apply_change("p1", c).result for c in changes]
    assert "failed" not in first
    assert second == ["already_done"] * len(changes)
    assert len(ctx.gateway.writes) == n_writes
