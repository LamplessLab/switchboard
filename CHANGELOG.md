# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-11

First usable release.

### Added

- One adaptive endpoint, OpenAI-compatible (`/v1/chat/completions`,
  `/v1/models`) and Anthropic-compatible (`/v1/messages`), with capability
  routing (text / vision / long / fast) on top of live availability routing.
- `switchboard` CLI: `probe`, `prices`, `capabilities`, `serve`, `list`,
  `models`, `add`, `remove`, `enable`, `disable`, `context` — JSON on stdout by
  default, `--human` for tables, non-zero exit on validation errors.
- `python -m switchboard` as an alternative entry point.
- `install.sh` / `uninstall.sh`: GitHub-based install into `~/.switchboard`
  with the `switchboard` command linked into `~/.local/bin`.
- Dockerfile and docker-compose single-user deployment; `switchboard.yaml`
  sample config.
- Per-key auth (`users.db`), spend caps, circuit breaker, and a routing ledger
  feeding the policy.

### Fixed

- `add --models`: one flag is one model (`name[,capability,...]`) and may be
  repeated. It used to split the spec on commas twice, creating one model per
  capability token.

[0.1.0]: https://github.com/LamplessLab/switchboard/releases/tag/v0.1.0
