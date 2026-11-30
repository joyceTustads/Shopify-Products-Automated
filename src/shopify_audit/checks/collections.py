"""Step 5: the product is in its correct collection.

Correct collection (from the rules file, per product type):
  clothing ("gendered"): "<name> til <gender>", gender read from the title and tags, e.g. "Jakker til menn"
  other   ("fixed"):     a fixed name, e.g. "Home Accessories"

Then:
  already a member of that collection             -> pass
  a collection with exactly that title exists     -> add the product (manual collections only)
  a near-duplicate exists ("Mens Shirts" vs
  "Men's Shirts", "Jakke til menn" vs "Jakker...") -> FLAG, do not create
  nothing similar exists                          -> create a manual collection, then add
"""

from __future__ import annotations

import re

from ..models import Change, Collection, Flag, Product, Status, StepResult
from .banned_words import normalize

STEP = "5_collection"


def collection_key(title: str, plural_suffixes: list[str]) -> str:
    """Normalize a collection title for near-duplicate detection: case, accents, punctuation, plurals."""
    s = normalize(title).replace("&", " and ")
    s = re.sub(r"['’`´]", "", s)          # men's -> mens
    s = re.sub(r"[^a-z0-9æøåł]+", " ", s)  # other punctuation -> space
    suffixes = sorted(set(plural_suffixes) | {"s"}, key=len, reverse=True)
    words = []
    for w in s.split():
        if w.endswith("ies") and len(w) > 4:
            w = w[:-3] + "y"
        changed = True
        while changed:  # strip plural endings repeatedly: shoes -> shoe -> sho, shoe -> sho
            changed = False
            for suf in suffixes:
                if w.endswith(suf) and len(w) - len(suf) >= 3:
                    w = w[: -len(suf)]
                    changed = True
                    break
        words.append(w)
    return " ".join(words)


def detect_gender(p: Product, gender_terms: dict[str, list[str]]) -> list[str]:
    words = set(re.findall(r"[a-zæøå]+", normalize(" ".join([p.title, *p.tags]))))
    return [g for g, terms in gender_terms.items() if words & {normalize(t) for t in terms}]


def expected_collection(p: Product, rules) -> tuple[str | None, str | None]:
    """Returns (collection title, None) or (None, reason it can't be decided)."""
    rule = (rules.product_types.get(p.product_type) or {}).get("collection")
    if not rule:
        return None, f"no collection rule for product type '{p.product_type or '(empty)'}'"
    if rule.get("kind") == "fixed":
        return rule["name"], None
    if rule.get("kind") == "gendered":
        genders = detect_gender(p, rules.gender_terms)
        if len(genders) != 1:
            why = "no gender found" if not genders else f"several genders found ({', '.join(genders)})"
            return None, f"clothing collection needs a gender; {why} in title/tags"
        return rules.gendered_collection_template.format(name=rule["name"], gender=genders[0]), None
    return None, f"unknown collection rule kind '{rule.get('kind')}'"


def _same_title(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def check(p: Product, ctx) -> StepResult:
    rules = ctx.rules
    want, why = expected_collection(p, rules)
    if want is None:
        return StepResult.from_flags(STEP, [Flag(STEP, Status.FLAG, why)])

    if any(_same_title(c.title, want) for c in p.collections):
        return StepResult(STEP, Status.PASS, notes=[f"already in '{want}'"], details={"expected": want})

    exact: list[Collection] = [c for c in ctx.collections if _same_title(c.title, want)]
    if exact:
        c = exact[0]
        if c.is_smart:
            return StepResult.from_flags(STEP, [Flag(STEP, Status.FLAG,
                f"'{c.title}' is a smart collection; products join it by its rules, so check why this one doesn't match")],
                details={"expected": want})
        return StepResult(STEP, Status.PASS, notes=[f"will add to existing collection '{c.title}'"],
                          changes=[Change(STEP, "add_to_collection", f"add to collection '{c.title}'",
                                          {"collection_id": c.id, "collection_title": c.title})],
                          details={"expected": want})

    key = collection_key(want, rules.plural_suffixes)
    near = [c for c in ctx.collections if collection_key(c.title, rules.plural_suffixes) == key]
    if near:
        names = ", ".join(f"'{c.title}'" for c in near)
        return StepResult.from_flags(STEP, [Flag(STEP, Status.FLAG,
            f"expected collection '{want}' does not exist, but near-duplicate {names} does; not creating a new one")],
            details={"expected": want, "near_duplicates": [c.title for c in near]})

    return StepResult(STEP, Status.PASS, notes=[f"will create manual collection '{want}' and add the product"],
                      changes=[Change(STEP, "create_collection_and_add",
                                      f"create manual collection '{want}' and add the product",
                                      {"collection_title": want})],
                      details={"expected": want})
