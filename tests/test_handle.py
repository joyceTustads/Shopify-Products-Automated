import pandas as pd
import pytest

from shopify_audit.checks import handle
from shopify_audit.checks.handle import slugify
from shopify_audit.checks.redirects import ever_public
from shopify_audit.models import Status

from .conftest import FIXTURES, make_product


@pytest.mark.parametrize("title, expected", [
    ("Jakke med høy hals og glidelås til menn", "jakke-med-hoy-hals-og-glidelas-til-menn"),
    ("Kåpe i polyesterblanding", "kape-i-polyesterblanding"),
    ("Blærete skjørt", "blaerete-skjort"),
    ("Men's T-Shirt (Black) — 2-pack!", "mens-t-shirt-black-2-pack"),
    ("  Spaces   &   Symbols @#%  ", "spaces-symbols"),
    ("Café crème brûlée", "cafe-creme-brulee"),
    ("ÆØÅ", "aeoa"),
])
def test_slugify(title, expected):
    assert slugify(title) == expected


def test_slugify_matches_every_handle_in_reference_export():
    df = pd.read_csv(FIXTURES / "export_sample.csv", dtype=str, keep_default_na=False)
    df = df[df["Title"] != ""]
    for title, h in zip(df["Title"], df["Handle"]):
        assert slugify(title) == h


def test_matching_handle_passes(make_ctx):
    ctx = make_ctx()
    r = handle.check(make_product(), ctx)
    assert r.status == Status.PASS and not r.changes


def test_wrong_handle_never_public_changes_without_redirect(make_ctx):
    p = make_product(handle="old-handle", publication_ids=[], published_at=None)
    r = handle.check(p, make_ctx([p]))
    assert [c.kind for c in r.changes] == ["set_handle"]
    assert r.changes[0].payload["handle"] == "vattert-jakke-med-hoy-krage-til-kvinner"


def test_wrong_handle_previously_public_adds_redirect(make_ctx):
    p = make_product(handle="old-handle", publication_ids=[], published_at="2026-01-01T00:00:00Z")
    r = handle.check(p, make_ctx([p]))
    assert [c.kind for c in r.changes] == ["set_handle", "create_redirect"]
    assert r.changes[1].payload == {"path": "/products/old-handle",
                                    "target": "/products/vattert-jakke-med-hoy-krage-til-kvinner"}


def test_existing_identical_redirect_is_not_planned_again(make_ctx):
    p = make_product(handle="old-handle")
    ctx = make_ctx([p], redirects={"/products/old-handle": "/products/vattert-jakke-med-hoy-krage-til-kvinner"})
    assert [c.kind for c in handle.check(p, ctx).changes] == ["set_handle"]


def test_conflicting_redirect_is_flagged(make_ctx):
    p = make_product(handle="old-handle")
    ctx = make_ctx([p], redirects={"/products/old-handle": "/products/something-else"})
    r = handle.check(p, ctx)
    assert r.status == Status.FLAG and "already points" in r.flags[0].reason


def test_collision_with_existing_product_is_flagged_not_numbered(make_ctx):
    p = make_product(handle="old-handle")
    ctx = make_ctx([p], other_handles={"vattert-jakke-med-hoy-krage-til-kvinner": "gid://other"})
    r = handle.check(p, ctx)
    assert r.status == Status.FLAG and not r.changes
    assert "-1" not in r.flags[0].reason and "gid://other" in r.flags[0].reason


def test_collision_between_two_archived_products_in_same_run(make_ctx):
    a = make_product(id="a", handle="a-old")
    b = make_product(id="b", handle="b-old")
    ctx = make_ctx([a, b])
    assert handle.check(a, ctx).status == Status.PASS
    assert handle.check(b, ctx).status == Status.FLAG


def test_ever_public():
    assert ever_public(make_product(published_at="2020-01-01", publication_ids=[]))
    assert ever_public(make_product(published_at=None, publication_ids=["x"]))
    assert not ever_public(make_product(published_at=None, publication_ids=[]))
