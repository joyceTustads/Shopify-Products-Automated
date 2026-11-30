import json

from shopify_audit.checks.banned_words import BannedWordMatcher
from shopify_audit.checks.image_brand import StubBrandDetector
from shopify_audit.context import AuditContext
from shopify_audit.export_reference import derive_rules
from shopify_audit.pipeline import audit_product, audit_store
from shopify_audit.reporting import build_report, latest_dry_run, render_markdown, write_report
from shopify_audit.shopify.gateway import FakeGateway

from .conftest import DEMO, FIXTURES, make_product


def demo_ctx(store):
    data = json.loads((DEMO / "store.json").read_text(encoding="utf-8"))
    store.name = "Example Store"
    return AuditContext(store, FakeGateway.from_dir(DEMO), BannedWordMatcher.from_file(store.banned_words_file),
                        StubBrandDetector(data["brand_results"]))


def test_all_pass_means_activate(make_ctx):
    audit = audit_product(make_product(), make_ctx())
    assert audit.outcome == "would_activate"
    assert audit.steps[-1].changes[0].kind == "activate"


def test_any_flag_keeps_archived(make_ctx):
    p = make_product(title="Vattert premium jakke til kvinner")
    audit = audit_product(p, make_ctx([p]))
    assert audit.outcome == "blocked"
    assert not audit.steps[-1].changes and "stays ARCHIVED" in audit.steps[-1].notes[0]


def test_crashing_step_flags_instead_of_stopping(make_ctx, monkeypatch):
    from shopify_audit import pipeline
    boom = lambda p, ctx: (_ for _ in ()).throw(RuntimeError("shpat_0123456789abcdef leaked?"))  # noqa: E731
    monkeypatch.setattr(pipeline, "STEPS", [("x", boom), *pipeline.STEPS[1:]])
    audit = audit_product(make_product(), make_ctx())
    assert audit.outcome == "flagged" and "shpat_0123456789abcdef" not in audit.flags[0].reason


def test_demo_store_outcomes(store):
    audits = {a.title: a for a in audit_store(demo_ctx(store))}
    expect = {
        "Bomberjakke med ribbestrikket krage til menn": "would_activate",
        "Bordlampe i messing": "would_activate",
        "Klassiske chinos med rett snitt til menn": "blocked",      # banned words
        "Denimjakke med brystlommer til kvinner": "blocked",        # branded image
        "Joggebukser med snøring i livet til menn": "blocked",      # blurry image
        "Kort trenchcoat med belte til kvinner": "flagged",         # brand unclear
        "Vide dressbukser med høyt liv til kvinner": "flagged",     # collection near-duplicate
        "Oljebehandlet parkas med hette til kvinner": "flagged",    # handle collision
        "Overshirt i bomullsblanding til menn": "flagged",          # variant images
    }
    assert {t: a.outcome for t, a in audits.items()} == expect
    bomber = audits["Bomberjakke med ribbestrikket krage til menn"]
    assert [c.kind for c in bomber.changes] == ["set_vendor", "publish", "add_to_collection", "set_variant_media",
                                                "set_handle", "create_redirect", "activate"]


def test_dry_run_makes_no_writes(store):
    ctx = demo_ctx(store)
    audit_store(ctx)
    assert ctx.gateway.writes == []


def test_report_files_summary_and_content(store, tmp_path):
    audits = audit_store(demo_ctx(store))
    report = build_report("Example Store", "example-store", audits, mode="dry_run")
    assert report["summary"] == {"audited": 9, "would_activate": 2, "blocked": 3, "flagged": 4}
    md, js = write_report(report, tmp_path)
    assert md.parent.name == "example-store" and md.name.endswith(".md") and js.name.endswith(".json")
    text = md.read_text(encoding="utf-8")
    assert text.index("## Summary") < text.index("## Products")
    assert "| 9 | 2 | 3 | 4 |" in text and "DRY RUN" in text
    assert "banned word 'premium'" in text and "BRANDED" in text and "(confidence 0.91)" in text
    data = json.loads(js.read_text(encoding="utf-8"))
    assert data["products"][0]["steps"][0]["status"] in {"pass", "flag", "block"}
    assert latest_dry_run(tmp_path, "example-store") == js


def test_markdown_handles_empty_store():
    assert "No archived products" in render_markdown(build_report("S", "s", [], "dry_run"))


def test_derive_rules_matches_shipped_rules(store):
    derived = derive_rules(FIXTURES / "export_sample.csv")
    assert derived["body_keys"] == store.rules.body_keys
    for ptype, rule in derived["product_types"].items():
        assert store.rules.product_types[ptype]["options"] == rule["options"]

