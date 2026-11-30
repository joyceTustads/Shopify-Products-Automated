import pytest

from shopify_audit.checks.banned_words import BannedTerm, BannedWordMatcher, normalize


@pytest.fixture
def m():
    terms = [("EN", "feature"), ("EN", "features"), ("EN", "luxury"), ("EN", "pain"), ("EN", "soft"),
             ("EN", "easy"), ("EN", "high quality cotton"), ("EN", "100% cotton"), ("EN", "bad"),
             ("DE", "hochwertig"), ("DK", "kvalitet")]
    return BannedWordMatcher([BannedTerm(t, l) for l, t in terms])


def terms(m, text):
    return sorted({h.term for h in m.find(text)})


@pytest.mark.parametrize("text", [
    "feature", "Feature", "FEATURES", "featured", "featuring", "This features a hood",
    "f3ature", "f e a t u r e", "feat-ure", "feat.ure", "fe_ature", "fea­ture",
])
def test_feature_variants_are_caught(m, text):
    assert "feature" in terms(m, text) or "features" in terms(m, text)


@pytest.mark.parametrize("text, expected", [
    ("b@d", ["bad"]), ("B4D", ["bad"]), ("l u x u r y", ["luxury"]), ("LUXURY!", ["luxury"]),
    ("lu><ury", []), ("Easily done", ["easy"]), ("easier", ["easy"]), ("$oft", ["soft"]), ("5oft", ["soft"]),
    ("softer", ["soft"]), ("softness", ["soft"]), ("pains", ["pain"]),
    ("high-quality cotton", ["high quality cotton"]), ("highquality cotton", ["high quality cotton"]),
    ("100 % cotton", ["100% cotton"]), ("Hochwertige Jacke", ["hochwertig"]), ("kvaliteten", ["kvalitet"]),
])
def test_tricks(m, text, expected):
    assert terms(m, text) == expected


@pytest.mark.parametrize("text", [
    "painting", "spain", "softshell", "badge", "abad", "featurette", "a nice jacket", "Pakkeinnhold: 1 Jakke",
])
def test_no_false_positives_inside_other_words(m, text):
    assert terms(m, text) == []


def test_html_is_stripped_and_entities_unescaped(m):
    assert terms(m, "<p>Super <b>lux</b>ury</p>") == ["luxury"]  # renders as "luxury", so it is caught
    assert terms(m, "<li>Easy&nbsp;care</li>") == ["easy"]


def test_nested_hit_reported_once(m):
    hits = m.find("high quality cotton")
    assert [h.term for h in hits] == ["high quality cotton"]


def test_normalize_strips_accents():
    assert normalize("Luxuriös QUALITÄT") == "luxurios qualitat"


def test_language_filter_and_file_parsing(tmp_path):
    f = tmp_path / "bw.txt"
    f.write_text("# comment\nEN\tpremium\nDE\tLeder\n\n", encoding="utf-8")
    assert [t.term for t in BannedWordMatcher.from_file(f, ["de"]).terms] == ["Leder"]
    assert len(BannedWordMatcher.from_file(f).terms) == 2
    f.write_text("EN premium\n")
    with pytest.raises(ValueError):
        BannedWordMatcher.from_file(f)


def test_real_list_loads_and_has_no_translations_section(matcher):
    words = {t.term.lower() for t in matcher.terms}
    assert {"luxury", "premium", "features", "cusioned"} <= words
    assert "outfit" not in words  # "Translations" section is not enforced


def test_export_reference_products_are_clean(matcher):
    """The 20 live products in the reference export should not trip the list."""
    import pandas as pd

    from .conftest import FIXTURES
    df = pd.read_csv(FIXTURES / "export_sample.csv", dtype=str, keep_default_na=False)
    df = df[df["Title"] != ""]
    hits = [h for _, r in df.iterrows() for f in ("Title", "Body (HTML)", "Tags") for h in matcher.find(r[f], f)]
    assert hits == []
