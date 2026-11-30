"""Step 1: content is complete, matches the store's export format, and has no banned words."""

from __future__ import annotations

import re

from ..export_reference import body_keys
from ..models import Flag, Product, Status, StepResult
from .banned_words import BannedWordMatcher, normalize

STEP = "1_content"
LI_RE = re.compile(r"<li>\s*([^:<]+?)\s*:\s*(.*?)\s*</li>", re.IGNORECASE | re.DOTALL)


def text_fields(p: Product) -> list[tuple[str, str]]:
    """Every customer-visible text field, labelled, for the banned-word scan."""
    fields = [("title", p.title), ("description", p.description_html), ("product_type", p.product_type),
              ("seo_title", p.seo_title), ("seo_description", p.seo_description)]
    fields += [(f"tag[{t}]", t) for t in p.tags]
    for name, values in p.options:
        fields.append((f"option_name[{name}]", name))
        fields += [(f"option_value[{name}]", v) for v in values]
    fields += [(f"variant_title[{v.id}]", v.title) for v in p.variants]
    fields += [(f"image_alt[{m.position}]", m.alt) for m in p.media if m.alt]
    fields += [(f"metafield[{k}]", v) for k, v in p.metafields.items() if v]
    return fields


def banned_word_flags(p: Product, matcher: BannedWordMatcher) -> list[Flag]:
    flags = []
    for field_name, text in text_fields(p):
        for hit in matcher.find(text, field_name):
            flags.append(Flag(STEP, Status.BLOCK,
                              f"banned word '{hit.term}' ({hit.language}) in {field_name}: matched '{hit.matched}'",
                              subject=field_name))
    return flags


def check(p: Product, ctx) -> StepResult:
    rules = ctx.rules
    flags: list[Flag] = []
    block = lambda reason, subject="": flags.append(Flag(STEP, Status.BLOCK, reason, subject=subject))  # noqa: E731
    flag = lambda reason, subject="": flags.append(Flag(STEP, Status.FLAG, reason, subject=subject))  # noqa: E731

    if not p.title.strip():
        block("title is empty", "title")
    if not p.product_type.strip():
        block("product type is empty", "product_type")
    if not [t for t in p.tags if t.strip()]:
        block("no tags", "tags")

    # description format
    desc = p.description_html or ""
    if not re.sub(r"<[^>]+>|\s", "", desc):
        block("description is empty", "description")
    elif rules.body_keys:
        keys = body_keys(desc)
        missing = [k for k in rules.body_keys if k not in keys]
        if missing:
            block(f"description is missing list items: {', '.join(missing)}", "description")
        extra = [k for k in keys if k not in rules.body_keys]
        present = [k for k in keys if k in rules.body_keys]
        if extra:
            flag(f"description has list items not in the export format: {', '.join(extra)}", "description")
        if not missing and present != rules.body_keys:
            flag(f"description list items are out of order (expected {', '.join(rules.body_keys)})", "description")
        empty = [k for k, v in LI_RE.findall(desc) if not re.sub(r"<[^>]+>|\s", "", v)]
        if empty:
            block(f"description list items with no value: {', '.join(empty)}", "description")
        if not re.search(r"<p[ >]", desc, re.IGNORECASE):
            flag("description has no intro paragraph (<p>) before the list", "description")

    # metafields (only those the rules require)
    for key in rules.required_metafields:
        if not p.metafields.get(key, "").strip():
            block(f"required metafield {key} is empty", f"metafield[{key}]")

    # options and variants
    type_rule = rules.product_types.get(p.product_type)
    if p.product_type and type_rule is None:
        flag(f"product type '{p.product_type}' has no rule in the rules file", "product_type")
    option_names = [n for n, _ in p.options]
    expected_opts = (type_rule or {}).get("options")
    if expected_opts is not None and option_names != expected_opts:
        block(f"options are {option_names or 'none'}, expected {expected_opts}", "options")
    if not p.variants:
        block("product has no variants", "variants")
    for v in p.variants:
        missing = [n for n in option_names if not str(v.options.get(n, "")).strip()]
        if missing:
            block(f"variant '{v.title}' has no value for {', '.join(missing)}", v.title)
        try:
            if float(v.price or 0) <= 0:
                block(f"variant '{v.title}' has no price", v.title)
        except ValueError:
            block(f"variant '{v.title}' has an invalid price '{v.price}'", v.title)

    # description colour vs colour option
    color_names = {n.lower() for n in rules.color_option_names}
    color_opt = next(((n, vals) for n, vals in p.options if n.lower() in color_names), None)
    if color_opt:
        body_color = next((v for k, v in LI_RE.findall(desc) if k.lower() == color_opt[0].lower()), None)
        if body_color is not None:
            said = {normalize(x).strip() for x in re.split(r"[,/&]| og | and ", re.sub(r"<[^>]+>", "", body_color))}
            have = {normalize(x).strip() for x in color_opt[1]}
            if said and have and not (said & have):
                flag(f"description says {color_opt[0]} '{body_color}' but variants are {sorted(color_opt[1])}",
                     "description")

    flags += banned_word_flags(p, ctx.matcher)
    return StepResult.from_flags(STEP, flags, notes=[] if flags else ["content complete and in export format"])
