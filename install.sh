#!/usr/bin/env bash
# Switchboard installer: clone/update the repo, build a venv, install the
# package, and link the `switchboard` command into ~/.local/bin.
#
# Usage, from a checkout:      ./install.sh
# Or without cloning first:    curl -fsSL https://raw.githubusercontent.com/LamplessLab/switchboard/main/install.sh | bash
#
# Overrides: SWITCHBOARD_REPO, SWITCHBOARD_SRC, SWITCHBOARD_BIN, PYTHON.
set -euo pipefail

REPO_URL="${SWITCHBOARD_REPO:-https://github.com/LamplessLab/switchboard}"
SRC_DIR="${SWITCHBOARD_SRC:-$HOME/.switchboard}"
VENV="$SRC_DIR/venv"
BIN_DIR="${SWITCHBOARD_BIN:-$HOME/.local/bin}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

say() { printf '== %s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

pick_python() {
  if [ -n "${PYTHON:-}" ]; then
    echo "$PYTHON"
    return 0
  fi
  for cand in python3.15 python3.14 python3.13 python3.12 python3.11 python3; do
    command -v "$cand" >/dev/null 2>&1 || continue
    if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      echo "$cand"
      return 0
    fi
  done
  return 1
}

PY="$(pick_python)" || fail "Python 3.11+ not found; set PYTHON=/path/to/python3.11+"
say "using $PY ($("$PY" -V 2>&1))"

if [ -d "$SRC_DIR/.git" ]; then
  say "updating $SRC_DIR"
  git -C "$SRC_DIR" pull --ff-only
  PACKAGE_DIR="$SRC_DIR"
elif [ -d "$SCRIPT_DIR/.git" ]; then
  # Running from a checkout: install that checkout instead of cloning.
  say "installing from checkout $SCRIPT_DIR"
  PACKAGE_DIR="$SCRIPT_DIR"
else
  say "cloning $REPO_URL -> $SRC_DIR"
  git clone --depth 1 "$REPO_URL" "$SRC_DIR"
  PACKAGE_DIR="$SRC_DIR"
fi

say "installing into $VENV"
"$PY" -m venv "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet "$PACKAGE_DIR"

mkdir -p "$BIN_DIR"
ln -sf "$VENV/bin/switchboard" "$BIN_DIR/switchboard"
say "installed: $BIN_DIR/switchboard"

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) say "note: $BIN_DIR is not on PATH; add: export PATH=\"$BIN_DIR:\$PATH\"" ;;
esac

"$BIN_DIR/switchboard" --version
say "OK"
