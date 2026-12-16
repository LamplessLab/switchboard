# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2026-12-14

### Added

- Provider rotation (`rotation:` config): the free tier cycles through
  equal-cost candidates (weighted by rank) instead of always picking the
  highest-ranked model, and a `429` from an upstream parks that provider for
  `backoff_s` seconds so bursty rate limits spread across the pool instead of
  hammering one upstream. Explicit model requests still try the named
  provider; a fully-throttled pool degrades to normal ordering rather than
  failing. Documented in `docs/CONFIG.md`.
- Call history now pages over the entire log via `GET /dashboard/history`
  (offset/limit), replacing the fixed 50-row visible cap; the dashboard
  pager fetches pages on demand and keeps your current page across the 5s
  live poll (no more rollback to page 1).

### Changed

- Dashboard provider cards are wider (`xl:grid-cols-3`), full provider/model
  names are readable, and the usage-breakdown and call-history tables no
  longer force horizontal scrolling.
- Removed the SiliconFlow branding mapping from the dashboard (no SiliconFlow
  provider is configured; the leftover label/color entries are gone).

### Fixed

- `sync-free` now discovers cmdc's lineup via `models_command` (`cmdc
  --list-models`) instead of skipping it, so cmdc's free models stay in
  step with the others.

## [0.2.0] - 2026-12-12

### Added

- `kind: exec` providers: a local CLI agent (cline, opencode, kilo, codebuddy,
  command-code, ...) served as an upstream. `command` is an argv template with
  `{prompt}`/`{model}` substitution (prompt goes to stdin when `{prompt}` is
  absent); stdout becomes the reply, ANSI escapes stripped. Fail-closed on
  missing binary, non-zero exit, timeout, or empty output; `stream: true` gets
  a synthesized SSE body. `switchboard add --kind exec --command '...'` writes
  the config, and `docs/CONFIG.md` documents the contract.
- `e2e/real_cli_smoke.py`: opt-in smoke test that drives installed agent
  CLIs (codebuddy, opencode, kilo, cline, cmdc) through the exec provider;
  every preset in it is verified end to end.
- `switchboard sync-free`: keeps the free tier stocked. It asks each provider
  for its current lineup (`GET /models` for HTTP providers, `models_command`
  for exec ones), adds listed free ids as `cost_tier: free` models, and
  reports configured models that vanished (`--write` applies,
  `--disable-missing` parks the gone ones). Per-model `cost_tier` overrides
  the provider's tier, so one CLI can serve both free and paid ids.
- Dashboard live refresh: the page polls `/dashboard/stats` every 5 seconds
  and re-renders in place. Each provider row now shows its kind and endpoint
  (HTTP host, or the CLI executable for `kind: exec`; never the full URL or
  argv), so a newly connected local CLI terminal appears without a reload.
- Config hot reload: a running server notices external edits to its config
  file (e.g. `switchboard sync-free --write`, or a hand-added provider) on the
  next request and swaps the live pool, so `/health`, `/v1/models`, the
  dashboard and routing all update without a restart. An edit that does not
  parse keeps the last good pool.

## [0.1.0] - 2026-12-11

First usable release.

### Added

- One adaptive endpoint, OpenAI-compatible (`/v1/chat/completions`,
  `/v1/models`) and Anthropic-compatible (`/v1/messages`), with capability
  routing (text / vision / long / fast) on top of live availability routing.
- `switchboard` CLI: `probe`, `prices`, `capabilities`, `serve`, `list`,
  `models`, `add`, `remove`, `enable`, `disable`, `context`, `keys` — JSON on
  stdout by default, `--human` for tables, non-zero exit on validation errors.
  `remove <provider> --model <model>` drops a single model; the bare form drops
  the provider. `keys issue|list|revoke` manage per-user API keys.
- `python -m switchboard` as an alternative entry point.
- `install.sh` / `uninstall.sh`: GitHub-based install into `~/.switchboard`
  with the `switchboard` command linked into `~/.local/bin`.
- Dockerfile and docker-compose single-user deployment; `switchboard.yaml`
  sample config (generic OpenAI / DeepSeek / Ollama example).
- Per-key auth (`users.db`), spend caps, circuit breaker, and a routing ledger
  feeding the policy.

### Fixed

- `add --models`: one flag is one model (`name[,capability,...]`) and may be
  repeated. It used to split the spec on commas twice, creating one model per
  capability token.
- `probe` crashed on switchboard's own list-form config (`AttributeError:
  'list' object has no attribute 'items'`). It now accepts both the list form
  and the legacy mapping form, skips disabled models, and resolves `${VAR}`
  references like the server does.
- `POST /v1/chat/completions` accepted `messages` of any type and forwarded it
  upstream; it now answers `400` unless `messages` is a list of objects.
- `POST /v1/messages` returned `404` on the served instance even though the
  Anthropic surface existed and was tested; it is now mounted on the same port
  and shares routing, cost gate, and breaker with the OpenAI endpoint.
- The request log record is written before the response is sent, so a client
  that holds a reply is guaranteed a matching log line (the old order lost the
  record if the client disconnected mid-write, and raced tests).
- `switchboard/fx.yaml` was missing from the wheel; the package data now ships
  every runtime YAML, guarded by a packaging test.
- `install.sh` run from a checkout installs that checkout instead of cloning
  the repository again; `scripts/cold_start_smoke.sh` picks a Python 3.11+
  interpreter instead of failing on the system `python3`.

[0.3.0]: https://github.com/LamplessLab/switchboard/releases/tag/v0.3.0
[0.2.0]: https://github.com/LamplessLab/switchboard/releases/tag/v0.2.0
[0.1.0]: https://github.com/LamplessLab/switchboard/releases/tag/v0.1.0
