from shopify_audit.checks import content
from shopify_audit.models import Media, Status, Variant

from .conftest import make_product

GOOD_BODY = make_product().description_html


def reasons(r):
    return " | ".join(f.reason for f in r.flags)


def test_complete_product_passes(make_ctx):
    assert content.check(make_product(), make_ctx()).status == Status.PASS


def test_empty_title_description_tags_type_block(make_ctx):
    p = make_product(title="", description_html=" <p> </p>", tags=[], product_type="")
    r = content.check(p, make_ctx([p]))
    assert r.status == Status.BLOCK
    for word in ("title", "description is empty", "tags", "product type"):
        assert word in reasons(r)


def test_missing_body_list_item_blocks(make_ctx):
    p = make_product(description_html=GOOD_BODY.replace("<li>Vaskeanvisning: Maskinvask</li>", ""))
    r = content.check(p, make_ctx([p]))
    assert r.status == Status.BLOCK and "Vaskeanvisning" in reasons(r)


def test_empty_body_value_blocks(make_ctx):
    p = make_product(description_html=GOOD_BODY.replace("Passform: Normal", "Passform: "))
    assert "no value: Passform" in reasons(content.check(p, make_ctx([p])))


def test_out_of_order_or_extra_items_flag(make_ctx):
    body = GOOD_BODY.replace("<li>Type: Jakke</li>", "") .replace("</ul>", "<li>Type: Jakke</li><li>Lomme: 2</li></ul>")
    p = make_product(description_html=body)
    r = content.check(p, make_ctx([p]))
    assert r.status == Status.FLAG and "out of order" in reasons(r) and "Lomme" in reasons(r)


def test_wrong_options_block(make_ctx):
    p = make_product(options=[("Color", ["Svart"]), ("Size", ["S"])])
    assert "expected ['Farge', 'Størrelse']" in reasons(content.check(p, make_ctx([p])))


def test_variant_missing_option_value_or_price_blocks(make_ctx):
    v = [Variant("v1", "Svart", {"Farge": "Svart"}, price="0")]
    p = make_product(variants=v)
    r = content.check(p, make_ctx([p]))
    assert "no value for Størrelse" in reasons(r) and "no price" in reasons(r)


def test_unknown_product_type_flags(make_ctx):
    p = make_product(product_type="Gadget")
    assert "no rule" in reasons(content.check(p, make_ctx([p])))


def test_required_metafield(make_ctx, store):
    store.rules.required_metafields = ["custom.material"]
    p = make_product()
    assert "custom.material" in reasons(content.check(p, make_ctx([p])))
    p2 = make_product(metafields={"custom.material": "Polyester"})
    assert content.check(p2, make_ctx([p2])).status == Status.PASS


def test_metafields_not_required_by_default(make_ctx):
    assert content.check(make_product(metafields={}), make_ctx()).status == Status.PASS


def test_description_colour_must_match_variants(make_ctx):
    p = make_product(description_html=GOOD_BODY.replace("Farge: Svart", "Farge: Rød"))
    assert "description says Farge" in reasons(content.check(p, make_ctx([p])))


def test_banned_words_in_every_text_field_block(make_ctx):
    p = make_product(
        title="Pr3mium jakke", tags=["Luxury"], seo_description="so soft", options=[("Farge", ["Svart"]),
        ("Størrelse", ["S", "M", "L"])], media=[Media("m1", "https://cdn.test/jakke_svart_1.png", "durable coat", position=1)],
        metafields={"custom.note": "waterproof"})
    r = content.check(p, make_ctx([p]))
    fields = {f.subject for f in r.flags}
    assert r.status == Status.BLOCK
    assert {"title", "tag[Luxury]", "seo_description", "image_alt[1]", "metafield[custom.note]"} <= fields
