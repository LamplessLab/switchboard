# Hosted deployment (router.lampless.cn)

The hosted instance is the self-hosted switchboard exposed through a
Cloudflare Tunnel at `router.lampless.cn`. Tunnel sample:
`deploy/cloudflared-config.yml`.

## Hostname setup

- Add a DNS record for `router.lampless.cn` (A or CNAME) in the
  `lampless.cn` zone; the tunnel ingress hostname must match it.
- The sample config routes the single host only (single-host deploy).

## cloudflared install and run

    brew install cloudflared          # macOS; or the Cloudflare apt repo on Linux
    cloudflared tunnel login
    cloudflared tunnel create lampless
    cloudflared tunnel route dns lampless router.lampless.cn
    cloudflared tunnel run --config deploy/cloudflared-config.yml

The switchboard service must listen on `http://localhost:8000` on the host
running cloudflared.

## Env vars

Set these on the switchboard service (never in the tunnel config):

- `SWITCHBOARD_ADMIN_TOKEN` — admin bearer token.
- `SWITCHBOARD_KEYS_FILE` — per-user key store path (auth.mode: keys).
- Upstream keys: `DEEPSEEK_API_KEY`, `SWITCHBOARD_KEY_<NAME>`, `<NAME>_API_KEY`.
- Spend caps: `SWITCHBOARD_SPEND_CEILING_USD`, `SWITCHBOARD_SPEND_WINDOW_S`.

## Key rotation

- Admin token: `export SWITCHBOARD_ADMIN_TOKEN=$(openssl rand -hex 32)`,
  restart the service; the old token stops working immediately.
- Per-user key hashes in `users.json`: each record is
  `{"user": ..., "salt_hex": ..., "hash_hex": ..., "created": ..., "revoked": ...}`.
  To rotate a user: issue a new key (new `salt_hex` + `hash_hex`), set the
  old record `revoked: true`, save `users.json`, and hand the new key to the
  user.

## Nightly eval

Cron example calling the judge (golden set + offline judge):

    15 3 * * * cd /opt/switchboard && /opt/switchboard/.venv/bin/python evals/run_golden_set.py >> /var/log/switchboard-nightly.log 2>&1

- The golden set in `evals/` is validated nightly; the judge
  (`switchboard/judge.py`) scores each class against its golden answers and
  the scores are written to the routing ledger.

## Status page

- `GET /health` is the liveness probe: it answers before auth (no token
  needed) and must return 200 while the switchboard is up.
