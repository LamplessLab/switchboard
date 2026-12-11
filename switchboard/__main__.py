"""``python -m switchboard`` runs the CLI (no console script needed)."""

from switchboard.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
