"""lampd — switchboard control CLI.

Only scaffolding for now: the design gate is PLAN.md M0 (measure the pool).
"""

from __future__ import annotations

import argparse
import sys

from . import __version__


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lampd", description="adaptive LLM switchboard")
    p.add_argument("--version", action="version", version=f"lampd {__version__}")
    sub = p.add_subparsers(dest="cmd")

    probe = sub.add_parser("probe", help="measure the provider pool (PLAN 0.1)")
    probe.add_argument("--out", default="data/probe.json")

    sub.add_parser("serve", help="run the switchboard endpoint (PLAN 2.1)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "probe":
        print("probe not implemented yet — PLAN.md 0.1", file=sys.stderr)
        return 3
    if args.cmd == "serve":
        print("serve not implemented yet — PLAN.md 2.1", file=sys.stderr)
        return 3
    build_parser().print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
