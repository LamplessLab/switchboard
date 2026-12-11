# Install

Switchboard is a Python package that installs a `switchboard` console script.

## Install

Recommended (from GitHub):

    git clone https://github.com/LamplessLab/switchboard
    cd switchboard
    ./install.sh

`install.sh` creates a venv under `~/.switchboard`, installs the package, and
links `switchboard` into `~/.local/bin` (keep that on your `PATH`). Remove it
again with `./uninstall.sh`.

Or with pip:

    pip install git+https://github.com/LamplessLab/switchboard

To install from a source checkout:

    ./install.sh        # installs this checkout into ~/.switchboard/venv

or, for a plain pip install:

    pip install .

## First run

`switchboard.yaml` at the repo root is a sample config. Copy it somewhere
writable and edit as needed:

    cp switchboard.yaml /tmp/switchboard.yaml

Set the required environment variables (token setup below), then start the
server:

    switchboard serve --config /tmp/switchboard.yaml

The server listens on 127.0.0.1:8000 and serves `GET /health`.

## Token setup

`auth.mode: single` requires exactly one bearer token:

    export SWITCHBOARD_AUTH_TOKEN=<your-token>

Provider credentials are read from the environment. A config entry with
`api_key: ${NAME}` needs `NAME` exported (e.g. `SWITCHBOARD_KEY_X`), and an
entry with `key_env: NAME` needs `NAME` exported (e.g. `DEEPSEEK_API_KEY`).

## Troubleshooting

- `SWITCHBOARD_AUTH_TOKEN must be set for auth.mode=single (one bearer token)` — export `SWITCHBOARD_AUTH_TOKEN`.
- `config references ${X} but env var 'X' is unset or empty` — export `X`.
- `cannot read config <path>` — check the path.
- Boot fails immediately with a validation message — fix the config or the environment.
- `switchboard: command not found` after install — re-run `./install.sh`, and check `~/.local/bin` is on `PATH`.

## Nightly catalog probe (macOS)

On the hosted Mac, install the per-user launchd job from the Switchboard
checkout:

    bash scripts/install_catalog_probe_launchd.sh

The installer writes `~/Library/LaunchAgents/com.lampless.switchboard-catalog-probe.plist`
and a wrapper under `~/switchboard-hosted`, then reloads the job. It runs daily
at 03:30, sources `~/switchboard-hosted/.env`, and writes the credential-free
report to `~/switchboard-hosted/data/catalog_probe.json`. Standard output and
errors go to `~/switchboard-hosted/catalog_probe.log`. The wrapper expects the
checkout at `~/Documents/switchboard` and the environment at
`~/switchboard-venv`.