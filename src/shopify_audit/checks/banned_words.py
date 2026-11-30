"""Banned-word matching that resists common evasion tricks.

Covered:
- capitalization:        LUXURY, Luxury
- accents:               luxuriös == luxurios
- inflections:           feature, features, featured, featuring, featurette is NOT matched
                         (only listed suffixes are allowed, so "painting" doesn't hit "pain")
- spacing / separators:  l u x u r y, lux-ury, lux.ury, lux_ury
- symbol substitution:   b@d, f3ature, l00k, $oft, 5oft, cl!ck
- multi-word phrases:    "high quality cotton" also matches "high-quality cotton", "highquality cotton"
Whole-word only: a hit must not be glued to other letters on either side.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

# Look-alike characters for each letter (applied to both the banned term and the text).
LOOKALIKES: dict[str, str] = {
    "a": "a@4",
    "b": "b8",
    "c": "c(¢",
    "e": "e3€",
    "g": "g9",
    "i": "i1!|",
    "l": "l1|",
    "o": "o0",
    "s": "s5$",
    "t": "t7+",
    "z": "z2",
}
SEP_IN_WORD = r"[\s.\-_*·'’]?"   # at most one separator between two letters of a word
SEP_BETWEEN_WORDS = r"[\s.\-_*·'’]*"  # any (or no) separators between words of a phrase

EN_SUFFIXES = ["", "s", "es", "d", "ed", "ing", "er", "ers", "est", "ly", "ness", "ment", "ments"]
# Other languages: common short inflection endings (German, Dutch, Danish/Norwegian, Polish, Romance plurals).
OTHER_SUFFIXES = ["", "e", "en", "er", "es", "n", "s", "t", "et", "ene", "ere", "a", "i", "y"]

_INVISIBLE = dict.fromkeys(map(ord, "­​‌‍⁠﻿"), None)
_TAG_RE = re.compile(r"<[^>]+>")


def normalize(text: str) -> str:
    """Lowercase, strip accents and invisible characters, unescape HTML. Keeps symbols (for b@d)."""
    text = html.unescape(text or "").translate(_INVISIBLE)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.lower()


def html_to_text(s: str) -> str:
    return _TAG_RE.sub(" ", s or "")


def inflections(word: str, language: str) -> set[str]:
    if language.upper() != "EN":
        return {word + suf for suf in OTHER_SUFFIXES}
    forms = {word + suf for suf in EN_SUFFIXES}
    if word.endswith("e"):  # feature -> featuring, featurer
        stem = word[:-1]
        forms |= {stem + suf for suf in ("ing", "ed", "er", "ers", "est", "ation", "ations")}
    if word.endswith("y") and len(word) > 2 and word[-2] not in "aeiou":  # easy -> easily, easier
        stem = word[:-1] + "i"
        forms |= {stem + suf for suf in ("es", "ed", "er", "est", "ly", "ness")}
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        # listed in plural ("features"): ban the base word and its verb forms too
        forms |= inflections(word[:-1], language)
    return forms


def _char_pattern(ch: str) -> str:
    if ch in LOOKALIKES:
        return "[" + re.escape(LOOKALIKES[ch]) + "]"
    if ch.isspace():
        return SEP_BETWEEN_WORDS
    return re.escape(ch)


def _word_pattern(word: str) -> str:
    return SEP_IN_WORD.join(_char_pattern(ch) for ch in word)


@dataclass(frozen=True)
class BannedTerm:
    term: str
    language: str


@dataclass(frozen=True)
class Hit:
    term: str
    language: str
    field: str
    matched: str


class BannedWordMatcher:
    def __init__(self, terms: list[BannedTerm]):
        self.terms = terms
        self._compiled: list[tuple[BannedTerm, re.Pattern[str]]] = []
        for t in terms:
            words = normalize(t.term).split()
            if not words:
                continue
            head = [_word_pattern(w) for w in words[:-1]]
            tail_forms = sorted(inflections(words[-1], t.language), key=len, reverse=True)
            tail = "(?:" + "|".join(_word_pattern(f) for f in tail_forms) + ")"
            body = SEP_BETWEEN_WORDS.join([*head, tail]) if head else tail
            # Whole word: no letter/digit directly before, no letter directly after.
            pattern = rf"(?<![a-z0-9]){body}(?![a-z])"
            self._compiled.append((t, re.compile(pattern)))

    @classmethod
    def from_file(cls, path: str | Path, languages: list[str] | None = None) -> "BannedWordMatcher":
        wanted = {l.upper() for l in languages} if languages else None
        terms: list[BannedTerm] = []
        for lineno, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "\t" not in line:
                raise ValueError(f"{path}:{lineno}: expected 'LANG<TAB>term', got {raw!r}")
            lang, term = (p.strip() for p in line.split("\t", 1))
            if wanted is None or lang.upper() in wanted:
                terms.append(BannedTerm(term=term, language=lang.upper()))
        return cls(terms)

    def find(self, text: str, field: str = "") -> list[Hit]:
        norm = normalize(html_to_text(text))
        best: dict[int, tuple[int, Hit]] = {}  # start offset -> (end, hit); keep the longest match per start
        for term, pat in self._compiled:
            for m in pat.finditer(norm):
                hit = Hit(term=term.term, language=term.language, field=field, matched=m.group(0))
                if m.start() not in best or m.end() > best[m.start()][0]:
                    best[m.start()] = (m.end(), hit)
        # drop hits that sit entirely inside a longer one ("quality" inside "high quality cotton")
        spans = sorted(((s, e, h) for s, (e, h) in best.items()), key=lambda x: (x[0], -x[1]))
        out: list[Hit] = []
        cover_end = -1
        for s, e, h in spans:
            if e <= cover_end:
                continue
            out.append(h)
            cover_end = max(cover_end, e)
        return out
