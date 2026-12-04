"""lampd — switchboard control CLI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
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

    sub.add_parser("serve", help="run the switchboard endpoint (PLAN 2.1)")
    return p


def _cmd_prices(probe_path: Path, sheet_path: Path, *, audit: bool = False) -> int:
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


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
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
        return _cmd_prices(Path(args.probe), Path(args.sheet), audit=args.audit)
    if args.cmd == "serve":
        print("serve not implemented yet — PLAN.md 2.1", file=sys.stderr)
        return 3
    build_parser().print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
