"""Command line entry point.

  shopify-audit audit                          dry run for every store in config/stores.json
  shopify-audit audit --store example-store    dry run for one store
  shopify-audit audit --apply --store example-store
                                               apply the latest approved dry-run report for that store
  shopify-audit audit --fixtures tests/fixtures/demo_store
                                               offline demo against an in-memory fixture store
  shopify-audit check-text "some text"         show banned-word hits in a piece of text
  shopify-audit image-metrics a.jpg b.png      print quality metrics, to tune thresholds
  shopify-audit derive-rules export.csv        print format rules read from a Shopify export
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .apply import apply_store
from .checks.banned_words import BannedWordMatcher
from .checks.image_brand import StubBrandDetector, build_detector
from .checks.image_quality import rate
from .config import ConfigError, StoreConfig, load_stores, select_store
from .context import AuditContext
from .export_reference import derive_rules
from .pipeline import audit_store
from .reporting import build_report, latest_dry_run, write_report
from .shopify.client import ShopifyGraphQLClient
from .shopify.gateway import FakeGateway, ShopifyGateway, StoreGateway
from .tokens import MissingSecretError, load_env_file, mask, read_secret

log = logging.getLogger("shopify_audit")
MAX_REPORT_AGE = timedelta(days=7)


class MaskingFilter(logging.Filter):
    """Masks tokens in every log line, whatever module wrote it."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = mask(record.getMessage())
        record.args = ()
        return True


def setup_logging(verbose: bool) -> None:
    handler = logging.StreamHandler()
    handler.addFilter(MaskingFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=[handler], force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs every URL at INFO


def build_context(store: StoreConfig, fixtures: Path | None) -> AuditContext:
    matcher = BannedWordMatcher.from_file(store.banned_words_file, store.banned_word_languages)
    if fixtures:
        gateway: StoreGateway = FakeGateway.from_dir(fixtures)
        fixture_data = json.loads((fixtures / "store.json").read_text(encoding="utf-8"))
        detector = StubBrandDetector(fixture_data.get("brand_results", {}))
    else:
        token = read_secret(store.token_env)
        gateway = ShopifyGateway(ShopifyGraphQLClient(store.shop_domain, token, store.api_version))
        detector = build_detector(store.brand_detector)
    return AuditContext(store=store, gateway=gateway, matcher=matcher, brand_detector=detector)


def _print_summary(slug: str, report: dict, md: Path) -> None:
    s = report["summary"]
    print(f"[{slug}] audited {s['audited']}, would activate {s['would_activate']}, "
          f"blocked {s['blocked']}, flagged {s['flagged']}  ->  {md}")


def cmd_audit(args: argparse.Namespace) -> int:
    stores = load_stores(args.config)
    fixtures = Path(args.fixtures) if args.fixtures else None

    if args.apply:
        if not args.store or len(args.store) != 1:
            print("--apply needs exactly one --store <slug>", file=sys.stderr)
            return 2
        return _apply_one(select_store(stores, args.store[0]), args, fixtures)

    selected = [select_store(stores, s) for s in args.store] if args.store else stores
    rc = 0
    for store in selected:
        try:
            ctx = build_context(store, fixtures)
            audits = audit_store(ctx)
        except MissingSecretError as e:
            print(f"[{store.slug}] skipped: {e}", file=sys.stderr)
            rc = 1
            continue
        except Exception as e:  # noqa: BLE001 - report and move on to the next store
            print(f"[{store.slug}] failed: {mask(e)}", file=sys.stderr)
            rc = 1
            continue
        report = build_report(store.name, store.slug, audits, mode="dry_run")
        md, _ = write_report(report, args.out)
        _print_summary(store.slug, report, md)
    return rc


def _apply_one(store: StoreConfig, args: argparse.Namespace, fixtures: Path | None) -> int:
    report_path = Path(args.report) if args.report else latest_dry_run(args.out, store.slug)
    if not report_path or not report_path.exists():
        print(f"No dry-run report for '{store.slug}'. Run `shopify-audit audit --store {store.slug}` first "
              "and review the report.", file=sys.stderr)
        return 2
    approved = json.loads(report_path.read_text(encoding="utf-8"))
    if approved.get("slug") != store.slug or approved.get("mode") != "dry_run":
        print(f"{report_path} is not a dry-run report for '{store.slug}'.", file=sys.stderr)
        return 2
    age = datetime.now().astimezone() - datetime.fromisoformat(approved["generated_at"])
    if age > MAX_REPORT_AGE:
        print(f"{report_path} is {age.days} days old. Run a fresh dry run and review it first.", file=sys.stderr)
        return 2

    n = approved["summary"]["would_activate"]
    print(f"Store:   {store.name} ({store.shop_domain}){'  [FIXTURES - in memory only]' if fixtures else ''}")
    print(f"Report:  {report_path} ({approved['generated_at']})")
    print(f"Products to change and activate: {n} (blocked/flagged products are not touched)")
    if n == 0:
        print("Nothing to apply.")
        return 0
    if not args.yes:
        answer = input(f"Type the store slug '{store.slug}' to approve this report and apply it: ").strip()
        if answer != store.slug:
            print("Not approved. Nothing was changed.")
            return 1

    ctx = build_context(store, fixtures)
    audits, results = apply_store(ctx, approved)
    report = build_report(store.name, store.slug, audits, mode="apply", apply_results=results)
    md, _ = write_report(report, args.out)
    done = sum(1 for r in results.values() if any(o["kind"] == "activate" and o["result"] != "failed" for o in r))
    print(f"[{store.slug}] activated {done} of {n} approved product(s)  ->  {md}")
    return 0 if done == n else 1


def cmd_check_text(args: argparse.Namespace) -> int:
    store = load_stores(args.config)[0]
    matcher = BannedWordMatcher.from_file(store.banned_words_file, store.banned_word_languages)
    hits = matcher.find(args.text, "text")
    for h in hits:
        print(f"{h.language}\t{h.term}\tmatched '{h.matched}'")
    if not hits:
        print("no banned words found")
    return 1 if hits else 0


def cmd_image_metrics(args: argparse.Namespace) -> int:
    stores = load_stores(args.config)
    cfg = (select_store(stores, args.store) if args.store else stores[0]).image_quality
    for f in args.files:
        q = rate(Path(f).read_bytes(), cfg)
        print(f"{f}\t{q.rating}\t{q.width}x{q.height}\tsharpness={q.sharpness:.1f}\tcontrast={q.contrast:.1f}"
              f"\t{'; '.join(q.reasons)}")
    return 0


def cmd_derive_rules(args: argparse.Namespace) -> int:
    print(json.dumps(derive_rules(args.export_csv), ensure_ascii=False, indent=2))
    return 0


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shopify-audit", description="Audit archived Shopify products (dry run by default).")
    p.add_argument("--config", default="config/stores.json", help="store config file (default: config/stores.json)")
    p.add_argument("--env-file", default=".env", help="local file with NAME=value secrets (default: .env, git-ignored)")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("audit", help="audit archived products; dry run unless --apply")
    a.add_argument("--store", action="append", help="store slug or name (repeatable). Default: all stores")
    a.add_argument("--apply", action="store_true", help="apply the approved report's changes for ONE store")
    a.add_argument("--report", help="dry-run report JSON to apply (default: latest for the store)")
    a.add_argument("--yes", action="store_true", help="skip the typed confirmation (use with care)")
    a.add_argument("--out", default="reports", help="report folder (default: reports)")
    a.add_argument("--fixtures", help="run offline against a fixture store folder instead of Shopify")
    a.set_defaults(func=cmd_audit)

    t = sub.add_parser("check-text", help="show banned-word hits in a text")
    t.add_argument("text")
    t.set_defaults(func=cmd_check_text)

    im = sub.add_parser("image-metrics", help="print image quality metrics for local files")
    im.add_argument("files", nargs="+")
    im.add_argument("--store", help="use this store's thresholds")
    im.set_defaults(func=cmd_image_metrics)

    d = sub.add_parser("derive-rules", help="print format rules derived from a Shopify product export CSV")
    d.add_argument("export_csv")
    d.set_defaults(func=cmd_derive_rules)
    return p


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    setup_logging(args.verbose)
    loaded = load_env_file(args.env_file)
    if loaded:
        log.info("loaded %s from %s", ", ".join(loaded), args.env_file)
    try:
        return args.func(args)
    except (ConfigError, MissingSecretError) as e:
        print(f"error: {mask(e)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted; nothing further was written", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
