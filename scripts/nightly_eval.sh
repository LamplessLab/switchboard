#!/usr/bin/env bash
# PLAN 7.3 — nightly eval entrypoint (cron).
# Runs the eval job; its stdout flows through; the exit status is the
# eval's: non-zero only on a hard failure (missing log, unusable config).
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
PY="${PY:-.venv/bin/python}"
exec "$PY" -m switchboard.eval
