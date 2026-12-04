"""lampd — switchboard control CLI."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from . import __version__
from .price_source import FetchFn, fetch_page, fetch_pages, rewrite_verified, verify_rows
from .prices import DEFAULT_SHEET
from .probe import DEFAULT_CONFIG, DEFAULT_OUT, MAX_ENDPOINTS, summarize


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lampd", description="adaptive LLM switchboard")
    p.add_argument("--version", action="version", version=f"lampd {__version__}")
    sub = p.add_subparsers(dest="cmd")

    probe = sub.add_parser("probe", help="measure the provider pool (PLAN 0.1)")
    probe.add_argument("--config", default=str(DEFAULT_CONFIG))
    probe.add_argument("--out", default=str(DEFAULT_OUT))
    probe.add_argument("--timeout", type=float, default=10.0)
    probe.add_argument("--limit", type=int, default=MAX_ENDPOINTS)

    prices = sub.add_parser("prices", help="price a probe file in place (PLAN 0.2)")
    prices.add_argument("--probe", default=str(DEFAULT_OUT))
    prices.add_argument("--sheet", default=str(DEFAULT_SHEET))
    prices.add_argument(
        "--audit",
        action="store_true",
        help="report sheet rows still unverified (count + names)",
    )
    prices.add_argument(
        "--source",
        action="store_true",
        help="fetch provider pricing pages and stamp rows they confirm (PLAN 0.2c)",
    )
    prices.add_argument(
        "--dry-run",
        action="store_true",
        help="with --source: print proposed stamps and write nothing",
    )

    sub.add_parser("serve", help="run the switchboard endpoint (PLAN 2.1)")
    return p


def _source_prices(sheet_path: Path, *, dry_run: bool, fetch: FetchFn) -> int:
    """Fetch each row's pricing page; stamp only what the page confirms."""
    if not sheet_path.exists():
        print(f"no price sheet at {sheet_path}", file=sys.stderr)
        return 2
    raw_text = sheet_path.read_text()
    raw: Any = yaml.safe_load(raw_text) or {}
    models = raw.get("models") or {}
    if not isinstance(models, dict):
        print(f"price sheet has no models map at {sheet_path}", file=sys.stderr)
        return 2

    result = verify_rows(models, fetch_pages(fetch), date.today())
    for name, row in result.rows.items():
        if name in result.reasons:
            print(f"{name:<34} estimated  {result.reasons[name]}")
        else:
            print(f"{name:<34} published  {row.get('verified')}")

    confirmed = len(result.rows) - len(result.unconfirmed)
    if dry_run:
        print(f"dry run: {confirmed} would be stamped, {len(result.unconfirmed)} unconfirmed")
        return 0

    stamps: dict[str, str | None] = {}
    for name, row in result.rows.items():
        value = row.get("verified")
        stamps[name] = value.isoformat() if isinstance(value, date) else value
    updated = rewrite_verified(raw_text, stamps)
    if updated != raw_text:
        sheet_path.write_text(updated)
    print(f"{confirmed} verified, {len(result.unconfirmed)} unconfirmed -> {sheet_path}")
    return 0


def _cmd_prices(
    probe_path: Path,
    sheet_path: Path,
    *,
    audit: bool = False,
    source: bool = False,
    dry_run: bool = False,
    fetch: FetchFn | None = None,
) -> int:
    if source:
        return _source_prices(sheet_path, dry_run=dry_run, fetch=fetch or fetch_page)

    from .prices import attach_prices, load_sheet, price_table, unverified_rows

    if not probe_path.exists():
        print(f"no probe file at {probe_path} — run `lampd probe` first", file=sys.stderr)
        return 2
    sheet = load_sheet(sheet_path)
    records = json.loads(probe_path.read_text())
    priced = attach_prices(records, sheet)
    probe_path.write_text(json.dumps(priced, indent=1))
    for line in price_table(priced):
        print(line)
    estimated = sum(1 for r in priced if r["price_source"] == "estimated")
    print(f"{len(priced)} priced ({estimated} estimated) -> {probe_path}")
    if audit:
        missing = unverified_rows(sheet)
        print(f"unverified sheet rows: {len(missing)}")
        for name in missing:
            print(f"  - {name}")
    return 0


def main(argv: list[str] | None = None, *, fetch: FetchFn | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "prices" and args.dry_run and not args.source:
        print("--dry-run only applies with --source", file=sys.stderr)
        return 2
    if args.cmd == "probe":
        from .probe import run_probe

        results = run_probe(
            config_path=Path(args.config),
            out_path=Path(args.out),
            timeout=args.timeout,
            limit=args.limit,
        )
        for line in summarize(results):
            print(line)
        dead = sum(1 for r in results if not r["alive"])
        print(f"{len(results) - dead}/{len(results)} alive -> {args.out}")
        return 0
    if args.cmd == "prices":
        return _cmd_prices(
            Path(args.probe),
            Path(args.sheet),
            audit=args.audit,
            source=args.source,
            dry_run=args.dry_run,
            fetch=fetch,
        )
    if args.cmd == "serve":
        print("serve not implemented yet — PLAN.md 2.1", file=sys.stderr)
        return 3
    build_parser().print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
