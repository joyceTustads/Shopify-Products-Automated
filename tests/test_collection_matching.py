import pytest

from shopify_audit.checks import collections
from shopify_audit.checks.collections import collection_key, expected_collection
from shopify_audit.models import Collection, Status

from .conftest import make_product

SUFFIXES = ["s", "er", "e"]


@pytest.mark.parametrize("a, b", [
    ("Mens Shirts", "Men's Shirts"),
    ("men's shirts", "MENS SHIRT"),
    ("Home Accessories", "Home accessory"),
    ("Shoes", "Shoe"),
    ("Jakker til menn", "Jakke til menn"),
    ("Car Essentials", "car-essentials"),
    ("Outdoor & Garden", "Outdoor and Garden"),
])
def test_near_duplicates_share_a_key(a, b):
    assert collection_key(a, SUFFIXES) == collection_key(b, SUFFIXES)


@pytest.mark.parametrize("a, b", [
    ("Jakker til menn", "Jakker til kvinner"),
    ("Bukser til menn", "Jakker til menn"),
    ("Home Accessories", "Car Essentials"),
])
def test_different_collections_differ(a, b):
    assert collection_key(a, SUFFIXES) != collection_key(b, SUFFIXES)


def test_expected_collection_clothing_uses_gender(store):
    assert expected_collection(make_product(), store.rules) == ("Jakker til kvinner", None)
    men = make_product(title="Vattert vinterjakke med hette til menn", tags=["Jakker til menn"])
    assert expected_collection(men, store.rules) == ("Jakker til menn", None)


def test_expected_collection_needs_one_gender(store):
    none = make_product(title="Vattert jakke", tags=["Jakker"])
    assert expected_collection(none, store.rules)[0] is None
    both = make_product(title="Jakke til menn og kvinner", tags=[])
    assert "several" in expected_collection(both, store.rules)[1]


def test_expected_collection_non_clothing_fixed(store):
    p = make_product(title="Bordlampe", product_type="Home Accessories", tags=[])
    assert expected_collection(p, store.rules) == ("Home Accessories", None)
    q = make_product(product_type="Gadgets")
    assert expected_collection(q, store.rules)[0] is None


def test_already_member_passes(make_ctx):
    r = collections.check(make_product(), make_ctx())
    assert r.status == Status.PASS and not r.changes


def test_existing_collection_add(make_ctx):
    p = make_product(collections=[])
    r = collections.check(p, make_ctx([p]))
    assert r.status == Status.PASS
    assert r.changes[0].kind == "add_to_collection" and r.changes[0].payload["collection_id"] == "c1"


def test_existing_collection_case_insensitive(make_ctx):
    p = make_product(collections=[])
    r = collections.check(p, make_ctx([p], collections=[Collection("c9", "jakker til KVINNER")]))
    assert r.changes[0].kind == "add_to_collection"


def test_near_duplicate_flags_and_does_not_create(make_ctx):
    p = make_product(collections=[])
    r = collections.check(p, make_ctx([p], collections=[Collection("c2", "Jakke til kvinner")]))
    assert r.status == Status.FLAG and not r.changes
    assert "Jakke til kvinner" in r.flags[0].reason


def test_missing_collection_is_created(make_ctx):
    p = make_product(collections=[])
    r = collections.check(p, make_ctx([p], collections=[Collection("c3", "Bukser til menn")]))
    assert r.status == Status.PASS
    assert r.changes[0].kind == "create_collection_and_add"
    assert r.changes[0].payload["collection_title"] == "Jakker til kvinner"


def test_smart_collection_is_flagged(make_ctx):
    p = make_product(collections=[])
    r = collections.check(p, make_ctx([p], collections=[Collection("c1", "Jakker til kvinner", is_smart=True)]))
    assert r.status == Status.FLAG and "smart" in r.flags[0].reason
