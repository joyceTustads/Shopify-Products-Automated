"""Per-store reports: reports/<store>/<date>.md and .json (apply runs: <date>-apply.*)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .models import ProductAudit, Status

STEP_COLUMNS = ["1_content", "2_images", "3_vendor", "4_channels", "5_collection", "6_variant_images", "7_handle"]


def summary(audits: list[ProductAudit]) -> dict[str, int]:
    outcomes = pd.Series([a.outcome for a in audits], dtype="object")
    counts = outcomes.value_counts()
    return {
        "audited": len(audits),
        "would_activate": int(counts.get("would_activate", 0)),
        "blocked": int(counts.get("blocked", 0)),
        "flagged": int(counts.get("flagged", 0)),
    }


def overview_frame(audits: list[ProductAudit]) -> pd.DataFrame:
    rows = []
    for a in audits:
        row: dict[str, Any] = {"title": a.title, "handle": a.handle, "outcome": a.outcome}
        status = {s.step: str(s.status) for s in a.steps}
        row.update({c: status.get(c, "") for c in STEP_COLUMNS})
        row["flags"] = len(a.flags)
        row["changes"] = len(a.changes)
        rows.append(row)
    return pd.DataFrame(rows, columns=["title", "handle", "outcome", *STEP_COLUMNS, "flags", "changes"])


def _md_table(df: pd.DataFrame) -> str:
    if df.empty:
        return "_No archived products found._\n"
    cols = list(df.columns)
    esc = lambda v: str(v).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    lines += ["| " + " | ".join(esc(v) for v in r) + " |" for r in df.itertuples(index=False)]
    return "\n".join(lines) + "\n"


def build_report(store_name: str, slug: str, audits: list[ProductAudit], mode: str,
                 apply_results: dict[str, list[dict[str, Any]]] | None = None,
                 when: datetime | None = None) -> dict[str, Any]:
    when = when or datetime.now().astimezone()
    products = []
    for a in audits:
        d = a.to_dict()
        if apply_results is not None:
            d["apply"] = apply_results.get(a.product_id, [])
        products.append(d)
    return {
        "store": store_name,
        "slug": slug,
        "mode": mode,  # "dry_run" or "apply"
        "generated_at": when.isoformat(timespec="seconds"),
        "summary": summary(audits),
        "overview": overview_frame(audits).to_dict(orient="records"),
        "products": products,
    }


def render_markdown(report: dict[str, Any]) -> str:
    s = report["summary"]
    mode = "DRY RUN (nothing was changed)" if report["mode"] == "dry_run" else "APPLY"
    out = [f"# Listing audit: {report['store']}", "",
           f"- Mode: **{mode}**", f"- Generated: {report['generated_at']}", "",
           "## Summary", "",
           "| Audited | Would activate | Blocked | Flagged |", "|---|---|---|---|",
           f"| {s['audited']} | {s['would_activate']} | {s['blocked']} | {s['flagged']} |", "",
           "_Blocked_ = breaks a rule (banned word, branded or very-low-quality image, missing content). "
           "_Flagged_ = needs your review (unclear brand, collection near-duplicate, handle collision, "
           "variant image not found). Only _would activate_ products are changed by `--apply`.", "",
           "## Overview", "", _md_table(pd.DataFrame(report["overview"])), "## Products", ""]
    order = {"would_activate": 0, "flagged": 1, "blocked": 2}
    for p in sorted(report["products"], key=lambda p: (order.get(p["outcome"], 3), p["title"])):
        out += [f"### {p['title'] or '(no title)'}", "",
                f"- Outcome: **{p['outcome']}**", f"- Handle: `{p['handle']}`", f"- ID: `{p['product_id']}`", ""]
        flags = [f for st in p["steps"] for f in st["flags"]]
        if flags:
            out.append("**Flags**")
            for f in flags:
                conf = f" (confidence {f['confidence']:.2f})" if f.get("confidence") is not None else ""
                out.append(f"- [{f['severity'].upper()}] {f['step']}: {f['reason']}{conf}")
            out.append("")
        changes = [c for st in p["steps"] for c in st["changes"]]
        if changes:
            label = "Proposed changes" if report["mode"] == "dry_run" else "Changes"
            if report["mode"] == "dry_run" and p["outcome"] != "would_activate":
                label += " (not applied while the product is blocked or flagged)"
            out.append(f"**{label}**")
            out += [f"- {c['step']}: {c['description']}" for c in changes]
            out.append("")
        if "apply" in p:
            out.append("**Apply results**")
            out += [f"- {r['kind']}: {r['result']}{(' - ' + r['detail']) if r.get('detail') else ''}"
                    for r in p["apply"]] or ["- not applied"]
            out.append("")
        out.append("**Steps**")
        for st in p["steps"]:
            notes = "; ".join(st["notes"]) if st["notes"] else ""
            out.append(f"- {st['step']}: {st['status'].upper()}{(' - ' + notes) if notes else ''}")
        out.append("")
    return "\n".join(out)


def write_report(report: dict[str, Any], out_dir: str | Path) -> tuple[Path, Path]:
    date = report["generated_at"][:10]
    suffix = "-apply" if report["mode"] == "apply" else ""
    folder = Path(out_dir) / report["slug"]
    folder.mkdir(parents=True, exist_ok=True)
    md = folder / f"{date}{suffix}.md"
    js = folder / f"{date}{suffix}.json"
    md.write_text(render_markdown(report), encoding="utf-8")
    js.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return md, js


def latest_dry_run(out_dir: str | Path, slug: str) -> Path | None:
    folder = Path(out_dir) / slug
    files = sorted(f for f in folder.glob("*.json") if not f.stem.endswith("-apply")) if folder.exists() else []
    return files[-1] if files else None
