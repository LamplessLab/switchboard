#!/usr/bin/env bash
# Single quality gate: every tick and every CI run executes this exact script.
# If it is not green, nothing gets committed.
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PY:-.venv/bin/python}"

echo "== ruff check"
"$PY" -m ruff check .
echo "== ruff format --check"
"$PY" -m ruff format --check switchboard tests scripts
echo "== mypy (strict)"
"$PY" -m mypy
echo "== perf gate (QUALITY.md budgets)"
"$PY" -m pytest -q tests/perf_gate.py -o addopts=
echo "== pytest"
"$PY" -m pytest
echo "== OK"
