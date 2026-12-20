#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOME_DIR="${HOME:?HOME must be set}"
cd "$ROOT"
LABEL="com.lampless.switchboard-catalog-probe"
AGENTS_DIR="$HOME_DIR/Library/LaunchAgents"
PLIST="$AGENTS_DIR/$LABEL.plist"
HOSTED="$HOME_DIR/switchboard-hosted"

mkdir -p "$AGENTS_DIR" "$HOSTED"
install -m 0755 "$ROOT/scripts/catalog_probe_wrapper.sh" "$HOSTED/catalog_probe_wrapper.sh"
"$HOME_DIR/switchboard-venv/bin/python" -c \
  'from pathlib import Path; from scripts.catalog_probe_launchd import render_plist; import sys; Path(sys.argv[1]).write_bytes(render_plist(sys.argv[2]))' \
  "$PLIST" "$HOME_DIR"

launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
launchctl load -w "$PLIST"
printf 'Installed and loaded %s\nPlist: %s\nWrapper: %s/catalog_probe_wrapper.sh\nSchedule: daily at 16:05\nLog: %s/catalog_probe.log\n' \
  "$LABEL" "$PLIST" "$HOSTED" "$HOSTED"
