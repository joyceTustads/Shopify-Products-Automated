"""Banned words in the database: seeded once from the file, edited in the app, used by the matcher."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import func, select

from shopify_audit.checks.banned_words import BannedWordMatcher
from shopify_audit.web.app import create_app
from shopify_audit.web.banned_words import matcher_from_db
from shopify_audit.web.models import AuditLog, BannedWord
from tests.web_support import CONFIG_DIR, csrf, login

SEED = CONFIG_DIR / "banned_words.txt"
TEMPLATES = Path(__file__).resolve().parents[1] / "src" / "shopify_audit" / "web" / "templates"


def count(web_db, language=None) -> int:
    with web_db() as s:
        q = select(func.count(BannedWord.id))
        if language:
            q = q.where(BannedWord.language == language)
        return s.scalar(q)


def actions(web_db) -> list[str]:
    with web_db() as s:
        return [a.action for a in s.scalars(select(AuditLog).order_by(AuditLog.id))]


@pytest.fixture
def signed_in(client, google):
    login(client, google)
    return client


def post(client, path, **data):
    return client.post(path, data={"csrf_token": csrf(client, "/banned-words"), **data})


def test_seeded_from_file_once(web_app, web_db, web_settings, google):
    file_terms = {(t.language, t.term.casefold()) for t in BannedWordMatcher.from_file(SEED).terms}
    assert count(web_db) == len(file_terms) > 100
    assert actions(web_db).count("banned_words_seeded") == 1
    with web_db() as s:   # someone empties the list on purpose ...
        for w in s.scalars(select(BannedWord)):
            s.delete(w)
        s.commit()
    create_app(web_settings, engine=web_app.state.engine, oauth_client=google)  # ... and the app restarts
    assert count(web_db) == 0
    assert actions(web_db).count("banned_words_seeded") == 1


def test_matcher_from_db_matches_the_file(web_db):
    text = "Premium LUXURY jakke, w a t e r p r o o f and k0mfortabel"
    from_file = BannedWordMatcher.from_file(SEED).find(text)
    with web_db() as s:
        from_db = matcher_from_db(s).find(text)
    assert {(h.language, h.term) for h in from_db} == {(h.language, h.term) for h in from_file}
    assert any(h.term == "luxury" for h in from_db)


def test_matcher_language_filter(web_db):
    with web_db() as s:
        en = matcher_from_db(s, ["en"])
        assert {t.language for t in en.terms} == {"EN"}
        assert len(matcher_from_db(s).terms) == count(web_db)


def test_page_lists_and_filters(signed_in, web_db):
    r = signed_in.get("/banned-words")
    assert r.status_code == 200 and "luxury" in r.text and f"({count(web_db)})" in r.text
    r = signed_in.get("/banned-words?lang=EN&q=lux")
    assert "luxury" in r.text and "luxurious" in r.text and "durable" not in r.text


def test_add_word_changes_matching(signed_in, web_db):
    before = count(web_db, "EN")
    r = post(signed_in, "/banned-words/add", language="en", term="  ultra  ")
    assert "Added EN &#39;ultra&#39;" in r.text or "Added EN 'ultra'" in r.text
    assert count(web_db, "EN") == before + 1
    with web_db() as s:
        assert [h.term for h in matcher_from_db(s).find("Ultra warm jacket")] == ["ultra"]
        log = s.scalars(select(AuditLog).where(AuditLog.action == "banned_word_added")).one()
        assert log.details == {"language": "EN", "term": "ultra"} and log.email.endswith("@trustads.digital")


@pytest.mark.parametrize("language,term,message", [
    ("EN", "LUXURY", "already on the EN list"),
    ("english", "ultra", "not a language code"),
    ("EN", "", "enter a word or phrase"),
    ("EN", "x" * 201, "enter a word or phrase"),
    ("EN", "!!!", "nothing to match"),
])
def test_add_word_validation(signed_in, web_db, language, term, message):
    before = count(web_db)
    r = post(signed_in, "/banned-words/add", language=language, term=term)
    assert r.status_code == 400 and message in r.text
    assert count(web_db) == before


def test_remove_word(signed_in, web_db):
    with web_db() as s:
        word = s.scalar(select(BannedWord).where(BannedWord.term == "luxury"))
    r = post(signed_in, f"/banned-words/{word.id}/delete")
    assert r.status_code == 200
    with web_db() as s:
        assert s.get(BannedWord, word.id) is None
        assert not [h for h in matcher_from_db(s).find("luxury") if h.term == "luxury"]
    assert actions(web_db)[-1] == "banned_word_removed"


def test_import_many(signed_in, web_db):
    before = count(web_db)
    lines = "# comment\nEN\tultra\nNO;superbillig\nEN\tluxury\n\nEN\tULTRA\n"
    r = post(signed_in, "/banned-words/import", lines=lines)
    assert "Added 2 word(s); 2 already on the list" in r.text
    assert count(web_db) == before + 2 and count(web_db, "NO") == 1
    assert actions(web_db)[-1] == "banned_words_imported"


def test_import_with_a_bad_line_adds_nothing(signed_in, web_db):
    before = count(web_db)
    r = post(signed_in, "/banned-words/import", lines="EN\tultra\njust a word\nxx1\tbad")
    assert r.status_code == 400 and "line 2" in r.text and "line 3" in r.text
    assert count(web_db) == before
    assert "EN\tultra" in r.text  # the pasted text is kept so it can be fixed


def test_check_a_text(signed_in):
    r = post(signed_in, "/banned-words/test", text="Super pr3mium og l u x u r y kvalitet")
    assert r.status_code == 200
    rows = re.findall(r"<tr><td>(\w+)</td><td>([^<]+)</td>", r.text)
    assert ("EN", "premium") in rows and ("EN", "luxury") in rows
    r = post(signed_in, "/banned-words/test", text="Vanlig jakke")
    assert "No banned words found" in r.text


def test_download_round_trips(signed_in, web_db, tmp_path):
    r = signed_in.get("/banned-words.txt")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    f = tmp_path / "export.txt"
    f.write_text(r.text, encoding="utf-8")
    assert len(BannedWordMatcher.from_file(f).terms) == count(web_db)


def test_pages_need_sign_in(client):
    assert client.get("/banned-words", follow_redirects=False).status_code == 303
    assert client.get("/banned-words.txt", follow_redirects=False).status_code == 303


def test_templates_work_with_the_content_security_policy():
    """CSP blocks inline styles, inline scripts and on*= handlers, so templates must not use them."""
    for path in TEMPLATES.glob("*.html"):
        html = path.read_text(encoding="utf-8")
        assert not re.search(r"\sstyle=", html), f"{path.name}: inline style"
        assert not re.search(r"\son[a-z]+=", html), f"{path.name}: inline event handler"
        assert not re.search(r"<script(?![^>]*\ssrc=)", html), f"{path.name}: inline script"
