"""Read a Shopify product export CSV (pandas) and derive the store's format rules from it.

The export has one row per variant/image; product-level fields are only on the first row
of each handle. We collapse it to one row per product, then read the conventions:
body <li> keys, option names, product types and their tag (collection) names.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any

import pandas as pd

LI_KEY_RE = re.compile(r"<li>\s*([^:<]+?)\s*:", re.IGNORECASE)


def load_export(path: str | Path) -> pd.DataFrame:
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    required = {"Handle", "Title", "Body (HTML)", "Type", "Tags", "Option1 Name"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"{path} does not look like a Shopify product export; missing {sorted(missing)}")
    return df


def products_frame(df: pd.DataFrame) -> pd.DataFrame:
    """One row per product (the rows that carry a Title)."""
    return df[df["Title"].str.strip() != ""].reset_index(drop=True)


def body_keys(body_html: str) -> list[str]:
    return LI_KEY_RE.findall(body_html or "")


def derive_rules(path: str | Path) -> dict[str, Any]:
    df = load_export(path)
    products = products_frame(df)

    key_patterns = Counter(tuple(body_keys(b)) for b in products["Body (HTML)"])
    common_keys = list(key_patterns.most_common(1)[0][0]) if key_patterns else []

    option_cols = [c for c in ("Option1 Name", "Option2 Name", "Option3 Name") if c in products]
    product_types: dict[str, dict[str, Any]] = {}
    for ptype, group in products.groupby("Type"):
        if not ptype:
            continue
        names = [n for n in (Counter(group[c]).most_common(1)[0][0] for c in option_cols) if n]
        tags = sorted({t.strip() for ts in group["Tags"] for t in ts.split(",") if t.strip()})
        product_types[ptype] = {"options": names, "tags_seen_in_export": tags}

    return {
        "_source": str(path),
        "body_keys": common_keys,
        "product_types": product_types,
        "products_in_export": int(len(products)),
    }
