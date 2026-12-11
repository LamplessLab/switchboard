#!/usr/bin/env bash
# Cold-start smoke (PLAN 4.4): prove a fresh install actually works.
#
# Builds a throwaway virtualenv, installs this package into it, then runs only
# documented commands from README.md: `switchboard --version` and `switchboard serve --help`.
# Exits non-zero on the first failure. Standard library + pip only.
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PY:-python3}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

fail() {
    echo "cold-start smoke: FAIL: $*" >&2
    exit 1
}

echo "== fresh venv ($WORK/venv)"
"$PY" -m venv "$WORK/venv" || fail "could not create venv with $PY"
VPY="$WORK/venv/bin/python"
[ -x "$VPY" ] || fail "venv has no python at $VPY"

echo "== install package"
"$VPY" -m pip install --quiet --upgrade pip || fail "pip upgrade failed"
"$VPY" -m pip install --quiet . || fail "pip install . failed"

SWITCHBOARD="$WORK/venv/bin/switchboard"
[ -x "$SWITCHBOARD" ] || fail "console script switchboard not installed"

echo "== switchboard --version"
VERSION_OUT="$("$SWITCHBOARD" --version 2>&1)" || fail "switchboard --version exited non-zero"
echo "$VERSION_OUT"
case "$VERSION_OUT" in
    *switchboard*) ;;
    *) fail "switchboard --version printed no version" ;;
esac

echo "== switchboard serve --help"
HELP_OUT="$("$SWITCHBOARD" serve --help 2>&1)" || fail "switchboard serve --help exited non-zero"
echo "$HELP_OUT"
case "$HELP_OUT" in
    *--config*) ;;
    *) fail "switchboard serve --help does not document --config" ;;
esac

echo "== OK"