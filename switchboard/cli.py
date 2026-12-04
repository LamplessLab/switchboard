"""lampd — switchboard control CLI."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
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

    sub.add_parser("serve", help="run the switchboard endpoint (PLAN 2.1)")
    return p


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
    if args.cmd == "serve":
        print("serve not implemented yet — PLAN.md 2.1", file=sys.stderr)
        return 3
    build_parser().print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
