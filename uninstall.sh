#!/usr/bin/env bash
# Remove the switchboard command and, with -y, the install directory.
set -euo pipefail

SRC_DIR="${SWITCHBOARD_SRC:-$HOME/.switchboard}"
BIN_DIR="${SWITCHBOARD_BIN:-$HOME/.local/bin}"
LINK="$BIN_DIR/switchboard"
ASSUME_YES=0
[ "${1:-}" = "-y" ] && ASSUME_YES=1

if [ -e "$LINK" ] || [ -L "$LINK" ]; then
  rm -f "$LINK"
  echo "removed $LINK"
else
  echo "no $LINK"
fi

if [ -d "$SRC_DIR" ]; then
  if [ "$ASSUME_YES" = 1 ]; then
    answer=y
  else
    read -r -p "delete $SRC_DIR (source + venv)? [y/N] " answer || answer=""
  fi
  case "$answer" in
    y | Y) rm -rf "$SRC_DIR"; echo "removed $SRC_DIR" ;;
    *) echo "kept $SRC_DIR" ;;
  esac
fi
