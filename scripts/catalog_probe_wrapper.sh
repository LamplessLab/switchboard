#!/usr/bin/env bash
set -euo pipefail

HOME_DIR="${HOME:?HOME must be set}"
cd "$HOME_DIR/Documents/switchboard"
set -a
source "$HOME_DIR/switchboard-hosted/.env"
set +a
exec "$HOME_DIR/switchboard-venv/bin/python" scripts/nightly_catalog_probe.py \
  --config "$HOME_DIR/switchboard-hosted/lampless.yaml" \
  --out "$HOME_DIR/switchboard-hosted/data/catalog_probe.json"
