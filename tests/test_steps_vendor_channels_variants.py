from shopify_audit.checks import channels, variants, vendor
from shopify_audit.models import Media, Publication, Status, Variant

from .conftest import make_product


def test_vendor_matches(make_ctx):
    r = vendor.check(make_product(vendor="Test Store"), make_ctx())
    assert r.status == Status.PASS and not r.changes


def test_vendor_must_match_exactly(make_ctx):
    for wrong in ("test store", "Test Store ", "Supplier"):
        r = vendor.check(make_product(vendor=wrong), make_ctx())
        assert r.status == Status.PASS and r.changes[0].payload == {"vendor": "Test Store"}


def test_channels_all_online_published(make_ctx):
    assert not channels.check(make_product(), make_ctx()).changes


def test_channels_missing_ones_proposed_and_pos_excluded(make_ctx):
    p = make_product(publication_ids=["pub1"])
    r = channels.check(p, make_ctx([p]))
    assert r.changes[0].payload["publication_ids"] == ["pub2"]


def test_channels_none_online_flags(make_ctx):
    p = make_product()
    ctx = make_ctx([p], publications=[Publication("pos", "Point of Sale")])
    assert channels.check(p, ctx).status == Status.FLAG


# ---- step 6 ---------------------------------------------------------------------------------

def two_colour_product(alts=("Svart jakke", "Rød jakke"), current=None):
    media = [Media("m1", "https://cdn.test/a.jpg", alts[0], position=1),
             Media("m2", "https://cdn.test/b.jpg", alts[1], position=2)]
    vs = [Variant("v1", "Svart / S", {"Farge": "Svart", "Størrelse": "S"}, media_ids=[current] if current else []),
          Variant("v2", "Rød / S", {"Farge": "Rød", "Størrelse": "S"}, media_ids=[])]
    return make_product(options=[("Farge", ["Svart", "Rød"]), ("Størrelse", ["S"])], variants=vs, media=media)


def test_single_colour_all_images_match(make_ctx):
    assert variants.check(make_product(), make_ctx()).status == Status.PASS


def test_single_colour_missing_image_is_assigned_first(make_ctx):
    p = make_product(variants=[Variant("v1", "Svart / S", {"Farge": "Svart", "Størrelse": "S"})])
    r = variants.check(p, make_ctx([p]))
    assert r.changes[0].payload["variant_media"] == {"v1": "m1"}


def test_multi_colour_matched_by_alt_text(make_ctx):
    p = two_colour_product()
    r = variants.check(p, make_ctx([p]))
    assert r.status == Status.PASS
    assert r.changes[0].payload["variant_media"] == {"v1": "m1", "v2": "m2"}


def test_multi_colour_wrong_image_is_corrected(make_ctx):
    p = two_colour_product(current="m2")  # black variant shows the red image
    r = variants.check(p, make_ctx([p]))
    assert r.changes[0].payload["variant_media"]["v1"] == "m1"


def test_multi_colour_matched_by_file_name(make_ctx):
    p = two_colour_product(alts=("", ""))
    p.media[0].url = "https://cdn.test/jakke_svart_1.jpg"
    p.media[1].url = "https://cdn.test/jakke-rod-2.jpg"
    r = variants.check(p, make_ctx([p]))
    assert r.changes[0].payload["variant_media"] == {"v1": "m1", "v2": "m2"}


def test_no_matching_image_flags_and_assigns_nothing(make_ctx):
    p = two_colour_product(alts=("Svart jakke", "Blå jakke"))
    r = variants.check(p, make_ctx([p]))
    assert r.status == Status.FLAG and "Rød" in r.flags[0].reason
    assert r.changes[0].payload["variant_media"] == {"v1": "m1"}  # only the black one, never a wrong image


def test_unverifiable_existing_image_flags(make_ctx):
    p = two_colour_product(alts=("", ""), current="m1")
    r = variants.check(p, make_ctx([p]))
    assert r.status == Status.FLAG and any("cannot confirm" in f.reason for f in r.flags)


def test_no_colour_option_passes(make_ctx):
    p = make_product(options=[("Størrelse", ["S"])],
                     variants=[Variant("v1", "S", {"Størrelse": "S"})])
    assert variants.check(p, make_ctx([p])).status == Status.PASS
