"""Banned words in the database: seeded once from config/banned_words.txt, edited in the app, and turned
into the same BannedWordMatcher the CLI uses."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..checks.banned_words import BannedTerm, BannedWordMatcher, normalize
from . import audit
from .deps import current_user, flash, get_db
from .models import AuditLog, BannedWord, User
from .templating import render

LANG_RE = re.compile(r"^[A-Z]{2,3}$")
SEEDED_ACTION = "banned_words_seeded"
MAX_IMPORT_LINES = 2000

log = logging.getLogger(__name__)

router = APIRouter()


# --------------------------------------------------------------------------------------------- logic

def seed_banned_words(db: Session, path: Path) -> int:
    """Copy the file into the table the first time the app starts. Never again, even if the table is later
    emptied on purpose (an audit entry records that seeding happened)."""
    if db.scalar(select(AuditLog.id).where(AuditLog.action == SEEDED_ACTION).limit(1)) is not None:
        return 0
    if db.scalar(select(func.count(BannedWord.id))):
        return 0
    if not path.is_file():
        # don't mark the list as seeded: a wrong APP_CONFIG_DIR must not leave audits with no banned words forever
        log.warning("banned-words seed file %s not found; the list stays empty until the file is there", path)
        return 0
    terms = BannedWordMatcher.from_file(path).terms
    seen: set[tuple[str, str]] = set()
    for t in terms:
        key = (t.language.upper(), t.term.casefold())
        if key not in seen:
            seen.add(key)
            db.add(BannedWord(language=t.language.upper(), term=t.term))
    audit.record(db, SEEDED_ACTION, details={"file": path.name, "count": len(seen)})
    db.commit()
    return len(seen)


def matcher_from_db(db: Session, languages: list[str] | None = None) -> BannedWordMatcher:
    """The pipeline's matcher from the table. languages=None means every language."""
    q = select(BannedWord).order_by(BannedWord.language, BannedWord.term)
    if languages:
        q = q.where(BannedWord.language.in_([lang.upper() for lang in languages]))
    return BannedWordMatcher([BannedTerm(term=w.term, language=w.language) for w in db.scalars(q)])


def validate(language: str, term: str) -> tuple[str, str, str | None]:
    """Returns (language, term, error)."""
    language = language.strip().upper()
    term = " ".join(term.split())
    if not LANG_RE.match(language):
        return language, term, f"'{language}' is not a language code like EN or NO"
    if not term or len(term) > 200:
        return language, term, "enter a word or phrase (at most 200 characters)"
    if not any(ch.isalnum() for ch in normalize(term)):
        return language, term, f"'{term}' has nothing to match (no letters or digits)"
    return language, term, None


def exists(db: Session, language: str, term: str) -> bool:
    return db.scalar(select(BannedWord.id).where(BannedWord.language == language,
                                                 func.lower(BannedWord.term) == term.lower())) is not None


def as_file_text(db: Session) -> str:
    lines = ["# Banned words, exported from the listing audit web app.",
             "# Format: LANGUAGE<TAB>term. One term per line. Lines starting with # are comments.", ""]
    current = None
    for w in db.scalars(select(BannedWord).order_by(BannedWord.language, BannedWord.term)):
        if w.language != current:
            if current is not None:
                lines.append("")
            lines.append(f"# --- {w.language} ---")
            current = w.language
        lines.append(f"{w.language}\t{w.term}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------------------------- pages

def _page(request: Request, db: Session, *, status_code: int = 200, **extra: object):
    q = str(request.query_params.get("q") or "").strip()
    lang = str(request.query_params.get("lang") or "").strip().upper()
    query = select(BannedWord).order_by(BannedWord.language, BannedWord.term)
    if q:
        query = query.where(func.lower(BannedWord.term).contains(q.lower()))
    if lang:
        query = query.where(BannedWord.language == lang)
    words = db.scalars(query).all()
    counts = dict(db.execute(select(BannedWord.language, func.count(BannedWord.id))
                             .group_by(BannedWord.language).order_by(BannedWord.language)).all())
    grouped: dict[str, list[BannedWord]] = {}
    for w in words:
        grouped.setdefault(w.language, []).append(w)
    return render(request, "banned_words.html", status_code=status_code, grouped=grouped, counts=counts,
                  total=sum(counts.values()), q=q, lang=lang, **extra)


@router.get("/banned-words")
def banned_words_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _page(request, db)


@router.post("/banned-words/add")
async def add_word(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = await request.form()
    language, term, error = validate(str(form.get("language") or ""), str(form.get("term") or ""))
    if error is None and exists(db, language, term):
        error = f"'{term}' is already on the {language} list"
    if error:
        return _page(request, db, status_code=400, errors=[error])
    word = BannedWord(language=language, term=term, created_by_id=user.id)
    db.add(word)
    audit.record(db, "banned_word_added", user=user, details={"language": language, "term": term}, request=request)
    db.commit()
    flash(request, f"Added {language} '{term}'. It applies from the next dry run.", "ok")
    return RedirectResponse(f"/banned-words?lang={language}", status_code=303)


@router.post("/banned-words/{word_id}/delete")
def delete_word(word_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    word = db.get(BannedWord, word_id)
    if word is not None:
        audit.record(db, "banned_word_removed", user=user, details={"language": word.language, "term": word.term},
                     request=request)
        db.delete(word)
        db.commit()
        flash(request, f"Removed {word.language} '{word.term}'.", "ok")
    return RedirectResponse("/banned-words", status_code=303)


@router.post("/banned-words/import")
async def import_words(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    text = str((await request.form()).get("lines") or "")
    added: list[str] = []
    duplicates = 0
    errors: list[str] = []
    lines = text.splitlines()
    if len(lines) > MAX_IMPORT_LINES:
        return _page(request, db, status_code=400, errors=[f"Paste at most {MAX_IMPORT_LINES} lines at a time."])
    pending: set[tuple[str, str]] = set()
    for n, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        sep = "\t" if "\t" in line else (";" if ";" in line else None)
        if sep is None:
            errors.append(f"line {n}: expected LANGUAGE<TAB>term or LANGUAGE;term")
            continue
        language, term, error = validate(*line.split(sep, 1))
        if error:
            errors.append(f"line {n}: {error}")
            continue
        key = (language, term.lower())
        if key in pending or exists(db, language, term):
            duplicates += 1
            continue
        pending.add(key)
        db.add(BannedWord(language=language, term=term, created_by_id=user.id))
        added.append(f"{language}\t{term}")
    if errors:
        db.rollback()
        return _page(request, db, status_code=400, errors=["Nothing was added. Fix these lines:", *errors[:50]],
                     import_text=text)
    if added:
        audit.record(db, "banned_words_imported", user=user, details={"added": len(added), "terms": added[:500]},
                     request=request)
        db.commit()
    flash(request, f"Added {len(added)} word(s)" + (f"; {duplicates} already on the list" if duplicates else "")
          + ".", "ok")
    return RedirectResponse("/banned-words", status_code=303)


@router.post("/banned-words/test")
async def test_text(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    text = str((await request.form()).get("text") or "")[:20000]
    hits = matcher_from_db(db).find(text, "text")
    return _page(request, db, test_input=text, hits=hits, tested=True)


@router.get("/banned-words.txt")
def download(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return PlainTextResponse(as_file_text(db), headers={
        "Content-Disposition": 'attachment; filename="banned_words.txt"'})
