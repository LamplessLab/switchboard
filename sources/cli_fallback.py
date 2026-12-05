"""PLAN 7.2 — dogfood a real CLI behind the switchboard hub.

Boots the hub with upstreams built from the Hermes provider pool, runs a real
installed non-interactive CLI against the hub's local /v1 endpoint, and falls
back to the CLI's direct upstream env when the hub cannot boot or the routed
call fails. A hub outage must never wedge the CLI.

Design rules:

* **No secrets in logs or files.** The hub token is generated in memory. Keys
  come from the injected env (or process env at the edge) and are passed to the
  CLI only via its subprocess environment, never printed. URLs shown in verdicts
  are redacted.
* **Injected seams for tests.** The server starter, CLI runner, config/env, and
  transport are injectable so tests run against a local stub upstream with no
  external network and no real CLI binary.
* **Fail closed on auth.** The hub is started with a bearer token; a request
  without a matching token gets 401 before any upstream call (enforced by the
  server, asserted by tests).
* **Deterministic verdict.** Routed vs direct output is compared with
  :func:`sources.hermes_pool.compare` over the same prompt.
"""

from __future__ import annotations

import os
import secrets
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from sources.hermes_pool import (
    DEFAULT_CONFIG,
    Comparison,
    Pool,
    build_pool,
    compare,
    load_hermes_config,
    redact,
)
from switchboard.launcher import start_server
from switchboard.prices import DEFAULT_SHEET, load_sheet
from switchboard.server import ProxyConfig, ProxyServer

# A CLI runner executes argv with env and returns (exit_code, output_text).
CliRunner = Callable[[Sequence[str], Mapping[str, str]], tuple[int, str]]
# Server starter returns a running server for a validated ProxyConfig.
ServerStarter = Callable[[ProxyConfig], ProxyServer]


@dataclass(frozen=True)
class DogfoodResult:
    """Outcome of one routed-vs-direct dogfood run."""

    prompt: str
    routed_output: str
    direct_output: str
    routed_exit: int
    direct_exit: int
    used_hub: bool
    fallback_used: bool
    comparisons: tuple[Comparison, ...]
    verdict: str


def _default_runner(argv: Sequence[str], env: Mapping[str, str]) -> tuple[int, str]:
    """Run a local CLI command, capturing stdout+stderr as text."""
    completed = subprocess.run(  # noqa: S603 - argv is caller-selected CLI
        list(argv),
        env=dict(env),
        capture_output=True,
        text=True,
        check=False,
    )
    output = completed.stdout
    if completed.stderr:
        output = f"{output}{completed.stderr}" if output else completed.stderr
    return completed.returncode, output


def _default_server_starter(config: ProxyConfig) -> ProxyServer:
    return start_server(config, host="127.0.0.1", port=0)


def _hub_base_url(server: ProxyServer) -> str:
    address = server.server_address
    host = address[0]
    port = address[1]
    host_text = host if isinstance(host, str) else str(host)
    return f"http://{host_text}:{port}/v1"


def _direct_env(
    base_env: Mapping[str, str], *, base_url: str, api_key: str | None
) -> dict[str, str]:
    env = dict(base_env)
    env["OPENAI_BASE_URL"] = base_url
    if api_key:
        env["OPENAI_API_KEY"] = api_key
    else:
        env.pop("OPENAI_API_KEY", None)
    return env


def _hub_env(base_env: Mapping[str, str], *, base_url: str, hub_token: str) -> dict[str, str]:
    env = dict(base_env)
    env["OPENAI_BASE_URL"] = base_url
    env["OPENAI_API_KEY"] = hub_token
    return env


def _verdict(comparisons: tuple[Comparison, ...], *, used_hub: bool, fallback_used: bool) -> str:
    if not comparisons:
        status = "no-comparison"
    elif all(item.equal for item in comparisons):
        status = "match"
    else:
        status = "differ"
    route = "hub" if used_hub and not fallback_used else "direct-fallback"
    return f"verdict={status} route={route} compared={len(comparisons)}"


def build_proxy_config_from_pool(
    pool: Pool,
    *,
    auth_token: str,
    env: Mapping[str, str] | None = None,
    sheet_path: Path | str = DEFAULT_SHEET,
    ceiling_usd: float = 1.0,
    window_s: float = 3600.0,
) -> ProxyConfig:
    """Build a validated ProxyConfig from a converted Hermes pool.

    The auth token is injected (never read from files here). Only providers that
    converted successfully are served.
    """
    if not auth_token.strip():
        raise ValueError("auth_token must be non-empty")
    if not pool.providers:
        raise ValueError("no usable providers in pool")
    sheet = load_sheet(Path(sheet_path))
    return ProxyConfig(
        providers=pool.providers,
        sheet=sheet,
        ceiling_usd=ceiling_usd,
        window_s=window_s,
        env={"SWITCHBOARD_AUTH_TOKEN": auth_token},
        auth_mode="single",
    )


def _load_pool_from_hermes(
    config_path: Path | str = DEFAULT_CONFIG,
    *,
    env: Mapping[str, str] | None = None,
) -> Pool:
    environment = os.environ if env is None else env
    config = load_hermes_config(config_path)
    return build_pool(config, env=environment)


def _pick_direct_target(pool: Pool, env: Mapping[str, str]) -> tuple[str, str | None]:
    """Pick the direct-upstream base URL and key for fallback.

    Uses the first usable provider from the pool. The key is resolved from the
    injected env at call time; the value is returned only for subprocess env
    wiring and never printed.
    """
    if not pool.providers:
        raise ValueError("no usable providers in pool")
    provider = pool.providers[0]
    return provider.base_url, provider.resolve_key(dict(env))


def run_dogfood(
    prompt: str,
    cli_argv: Sequence[str],
    *,
    pool: Pool | None = None,
    hermes_config_path: Path | str = DEFAULT_CONFIG,
    env: Mapping[str, str] | None = None,
    sheet_path: Path | str = DEFAULT_SHEET,
    ceiling_usd: float = 1.0,
    window_s: float = 3600.0,
    hub_token: str | None = None,
    runner: CliRunner | None = None,
    server_starter: ServerStarter | None = None,
    config: ProxyConfig | None = None,
) -> DogfoodResult:
    """Run one prompt through hub-routed CLI, falling back to direct on failure.

    ``cli_argv`` is the base command; the prompt is appended as the final arg.
    """
    environment: Mapping[str, str] = os.environ if env is None else env
    run = _default_runner if runner is None else runner
    start = _default_server_starter if server_starter is None else server_starter
    token = hub_token or secrets.token_urlsafe(24)
    argv = [*cli_argv, prompt]

    active_pool = (
        pool if pool is not None else _load_pool_from_hermes(hermes_config_path, env=environment)
    )
    direct_base_url, direct_api_key = _pick_direct_target(active_pool, environment)
    direct_env = _direct_env(environment, base_url=direct_base_url, api_key=direct_api_key)

    routed_output = ""
    routed_exit = 1
    used_hub = False
    server: ProxyServer | None = None

    try:
        proxy_config = config or build_proxy_config_from_pool(
            active_pool,
            auth_token=token,
            env=environment,
            sheet_path=sheet_path,
            ceiling_usd=ceiling_usd,
            window_s=window_s,
        )
        server = start(proxy_config)
        used_hub = True
        routed_exit, routed_output = run(
            argv,
            _hub_env(environment, base_url=_hub_base_url(server), hub_token=token),
        )
    except Exception as exc:
        # Hub boot/start failure: fall back to direct. Do not leak secrets.
        routed_output = f"hub unavailable: {type(exc).__name__}"
        routed_exit = 1
        used_hub = False
    finally:
        if server is not None:
            try:
                server.shutdown()
            finally:
                server.server_close()

    if used_hub and routed_exit == 0:
        direct_exit, direct_output = run(argv, direct_env)
        comparisons = compare([prompt], lambda _p: routed_output, lambda _p: direct_output)
        verdict = _verdict(comparisons, used_hub=True, fallback_used=False)
        result = DogfoodResult(
            prompt=prompt,
            routed_output=routed_output,
            direct_output=direct_output,
            routed_exit=routed_exit,
            direct_exit=direct_exit,
            used_hub=True,
            fallback_used=False,
            comparisons=comparisons,
            verdict=verdict,
        )
        print(verdict)
        print(f"direct_base_url={redact(direct_base_url)}")
        return result

    # Routed path failed (or hub never booted): fall back to direct.
    direct_exit, direct_output = run(argv, direct_env)
    comparisons = compare([prompt], lambda _p: direct_output, lambda _p: direct_output)
    # Comparison is identity when only direct ran; verdict reports fallback.
    verdict = _verdict(comparisons, used_hub=used_hub, fallback_used=True)
    result = DogfoodResult(
        prompt=prompt,
        routed_output=routed_output,
        direct_output=direct_output,
        routed_exit=routed_exit,
        direct_exit=direct_exit,
        used_hub=used_hub,
        fallback_used=True,
        comparisons=comparisons,
        verdict=verdict,
    )
    print(verdict)
    print(f"direct_base_url={redact(direct_base_url)}")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    """Minimal CLI: python -m sources.cli_fallback --prompt ... -- <cli command...>

    Kept intentionally small; tests call run_dogfood() directly.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="cli-fallback")
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--sheet", default=str(DEFAULT_SHEET))
    parser.add_argument("--ceiling-usd", type=float, default=1.0)
    parser.add_argument("--window-s", type=float, default=3600.0)
    parser.add_argument(
        "cli_cmd",
        nargs=argparse.REMAINDER,
        help="CLI command to run; prefix with -- (prompt is appended)",
    )
    args = parser.parse_args(argv)
    cmd = list(args.cli_cmd)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        cmd = ["codex", "exec", "--skip-git-repo-check"]
    result = run_dogfood(
        args.prompt,
        cmd,
        hermes_config_path=args.config,
        env=os.environ,
        sheet_path=args.sheet,
        ceiling_usd=args.ceiling_usd,
        window_s=args.window_s,
    )
    return 0 if result.direct_exit == 0 or result.routed_exit == 0 else 1
