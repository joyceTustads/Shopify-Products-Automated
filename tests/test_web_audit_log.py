"""The audit log page: who did what, with filters."""

from __future__ import annotations

from tests.web_support import ADMIN, EMPLOYEE, add_store, csrf, login


def test_audit_log_shows_and_filters(client, google, web_db):
    login(client, google, ADMIN)
    add_store(web_db, "a")
    add_store(web_db, "b")
    for slug in ("a", "b"):
        client.post(f"/stores/{slug}/run", data={"csrf_token": csrf(client, f"/stores/{slug}")})
    html = client.get("/audit-log").text
    assert "dry_run_requested" in html and "login" in html and "banned_words_seeded" in html
    assert ADMIN in html and "scheduler" in html  # the seeding was done by the app, not a person
    only_a = client.get("/audit-log?store=a&action=dry_run_requested").text
    assert only_a.count("<code>dry_run_requested</code>") == 1 and 'href="/stores/a"' in only_a
    assert "No entries" in client.get(f"/audit-log?email={EMPLOYEE}").text


def test_audit_log_needs_sign_in(client):
    assert client.get("/audit-log", follow_redirects=False).status_code == 303
