#!/usr/bin/env python3
"""Probe every model in the hosted config through the PUBLIC router URL.

A 200 on /v1/models proves the hub booted; only a real completion per model
proves tunnel + auth + upstream all work.  The hosted config lives outside
the repo (~/switchboard-hosted/lampless.yaml) and carries only ${VAR} key
references, so this script proves the router end-to-end without ever touching
a provider key directly.

Cloudflare bot-shield rejects the default urllib User-Agent (error 1010), so
every request carries an explicit one.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG = Path(
    os.environ.get(
        "SWITCHBOARD_HOSTED_CONFIG",
        str(Path.home() / "switchboard-hosted" / "lampless.yaml"),
    )
)
DEFAULT_BASE_URL = os.environ.get("SWITCHBOARD_BASE_URL", "http://127.0.0.1:8000")
USER_AGENT = "switchboard-probe/1.0"
PING_TIMEOUT_S = 45.0
RETRY_TIMEOUT_S = 60.0
# A run is considered unhealthy when hard failures exceed 10% of the pool.
HARD_ERROR_THRESHOLD = 0.10
PING_BODY: dict[str, Any] = {
    "model": "",
    "messages": [{"role": "user", "content": "ping"}],
    "max_tokens": 5,
}


@dataclass(frozen=True)
class ModelRef:
    """One configured (provider, model) pair."""

    provider: str
    model: str


def load_pool(config_path: Path) -> list[ModelRef]:
    """Every configured (provider, model) pair, in config order."""
    if not config_path.is_file():
        raise SystemExit(f"config not found: {config_path}")
    doc = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    pool: list[ModelRef] = []
    for provider in doc.get("providers") or []:
        if not isinstance(provider, dict):
            continue
        name = provider.get("name")
        for entry in provider.get("models") or []:
            if isinstance(name, str) and isinstance(entry, dict):
                if entry.get("enabled", True) is False:
                    continue
                model = entry.get("name")
                if isinstance(model, str):
                    pool.append(ModelRef(provider=name, model=model))
    if not pool:
        raise SystemExit(f"no models found in {config_path}")
    return pool


def _validated_url(base_url: str, path: str) -> str:
    """Join base_url + path, refusing anything but http(s) schemes."""
    if not base_url.startswith(("http://", "https://")):
        raise ValueError(f"base_url must be http(s), got {base_url!r}")
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def ping(
    base_url: str, key: str, ref: ModelRef, timeout: float = PING_TIMEOUT_S
) -> tuple[bool, float, str]:
    """Probe a completion, retrying once for transient breaker-open 503s."""
    body = json.dumps({**PING_BODY, "model": ref.model}).encode("utf-8")
    request = urllib.request.Request(
        _validated_url(base_url, "/v1/chat/completions"),
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-Switchboard-No-Breaker": "1",
        },
        method="POST",
    )
    started = time.perf_counter()
    timeout_retried = False
    breaker_retried = False
    while True:
        try:
            with urllib.request.urlopen(
                request, timeout=RETRY_TIMEOUT_S if timeout_retried else timeout
            ) as response:
                raw = response.read()
            try:
                payload = json.loads(raw)
            except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
                payload = None
            if isinstance(payload, dict) and "model" in payload and payload["model"] != ref.model:
                return (
                    False,
                    time.perf_counter() - started,
                    f"substituted:{payload['model']}",
                )
            return True, time.perf_counter() - started, ""
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            try:
                payload = json.loads(detail)
            except (json.JSONDecodeError, TypeError):
                payload = None
            breaker_503 = (
                exc.code == 503
                and isinstance(payload, dict)
                and isinstance(payload.get("error"), dict)
                and payload["error"].get("type") == "routing_error"
            )
            if not breaker_retried and breaker_503:
                breaker_retried = True
                continue
            return False, time.perf_counter() - started, f"HTTP {exc.code}: {detail}"
        except TimeoutError as exc:
            if not timeout_retried:
                timeout_retried = True
                continue
            return False, time.perf_counter() - started, f"{type(exc).__name__}: {exc}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(reason, TimeoutError) and not timeout_retried:
                timeout_retried = True
                continue
            return False, time.perf_counter() - started, f"{type(exc).__name__}: {reason}"


def summarize_results(results: list[dict[str, Any]]) -> dict[str, int]:
    """Count native successes, failover substitutions, and hard errors."""
    return {
        "native": sum(result["status"] == "ok" for result in results),
        "substituted": sum(result["status"] == "substituted" for result in results),
        "errors": sum(result["status"] == "error" for result in results),
    }


def run_is_unhealthy(counts: dict[str, int], total: int) -> bool:
    """Fail only when nothing was served or hard errors exceed 10% of pool."""
    served = counts["native"] + counts["substituted"]
    return served == 0 or (total > 0 and counts["errors"] / total > HARD_ERROR_THRESHOLD)


def health_preflight(
    base_url: str, key: str, timeout: float = PING_TIMEOUT_S
) -> tuple[dict[str, str], list[dict[str, Any]], dict[str, Any]]:
    """Read optional breaker, lane, and provider failure signals from /health."""
    request = urllib.request.Request(
        _validated_url(base_url, "/health"),
        headers={"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return {}, [], {}
    if not isinstance(payload, dict):
        return {}, [], {}
    states = payload.get("breakers")
    raw_lanes = payload.get("lanes")
    failures = payload.get("provider_failures")
    lanes = []
    if isinstance(raw_lanes, list):
        for lane in raw_lanes:
            if not isinstance(lane, dict) or not isinstance(lane.get("name"), str):
                continue
            lanes.append(
                {
                    "name": lane["name"],
                    "state": lane.get("state")
                    if isinstance(lane.get("state"), str)
                    else "unknown",
                    "healthy_models": lane.get("healthy_models", 0),
                    "total_models": lane.get("total_models", 0),
                    "retry_in_s": lane.get("retry_in_s", 0),
                }
            )
    return (
        dict(states) if isinstance(states, dict) else {},
        lanes,
        failures if isinstance(failures, dict) else {},
    )


def breaker_states(base_url: str, key: str, timeout: float = PING_TIMEOUT_S) -> dict[str, str]:
    """Compatibility wrapper returning per-provider breaker modes."""
    return health_preflight(base_url, key, timeout)[0]


def unhealthy_lane_note(
    results: list[dict[str, Any]], lanes: list[dict[str, Any]]
) -> str | None:
    """Return a lane's verbatim state when all errors map to that one lane."""
    errors = [result for result in results if result.get("status") == "error"]
    if not errors:
        return None
    providers = {result.get("provider") for result in errors}
    if len(providers) != 1:
        return None
    provider = next(iter(providers))
    lane = next((item for item in lanes if item.get("name") == provider), None)
    if lane is None or lane.get("state") in (None, "ok"):
        return None
    return str(lane["state"])


def key_from_dotenv(path: Path, name: str) -> str:
    """Read KEY=VALUE from a dotenv file (runners may scrub env secrets)."""
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith(f"{name}="):
            return stripped.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit(f"{name} not found in {path}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--timeout", type=float, default=PING_TIMEOUT_S)
    parser.add_argument(
        "--concurrency",
        type=int,
        default=2,
        help="maximum simultaneous model probes (1 is serial)",
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=None,
        metavar="PATH",
        help="write per-model results as JSON",
    )
    parser.add_argument("--key-env", default="SWITCHBOARD_API_KEY")
    parser.add_argument("--key-file", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")

    if args.key_file is not None:
        key = key_from_dotenv(args.key_file, args.key_env)
    else:
        key = os.environ.get(args.key_env, "")
    if not key:
        raise SystemExit(f"{args.key_env} is not set — refusing to probe")

    pool = load_pool(args.config)
    states, lanes, _provider_failures = health_preflight(args.base_url, key, args.timeout)
    non_ok_lanes = [lane for lane in lanes if lane.get("state") != "ok"]
    if non_ok_lanes:
        lane_line = ", ".join(
            f"{lane['name']}: {lane['state']} {lane['healthy_models']}/{lane['total_models']}"
            for lane in non_ok_lanes
        )
        print(f"lanes: {lane_line}")
    print(f"probing {len(pool)} models via {args.base_url}")

    results: list[dict[str, Any] | None] = [None] * len(pool)

    def report(index: int, ref: ModelRef, outcome: tuple[bool, float, str]) -> None:
        ok, latency, detail = outcome
        substituted = detail.startswith("substituted:")
        chosen_model = detail.removeprefix("substituted:") if substituted else ref.model
        result = {
            "model": ref.model,
            "chosen_model": chosen_model,
            "provider": ref.provider,
            "ok": ok,
            "status": "substituted" if substituted else "ok" if ok else "error",
            "latency_s": latency,
            "detail": detail,
        }
        results[index] = result
        mark = "OK " if ok else "SUB" if substituted else "ERR"
        line = f"  {mark} {ref.provider}/{ref.model} — {latency:.1f}s"
        if not ok:
            line += f" — {detail}"
        print(line)
        sys.stdout.flush()

    if args.concurrency == 1:
        for index, ref in enumerate(pool):
            report(index, ref, ping(args.base_url, key, ref, args.timeout))
    else:
        # Submit only a bounded window so no more than N requests/sockets are active.
        with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            futures = {}
            next_index = 0
            while next_index < min(args.concurrency, len(pool)):
                ref = pool[next_index]
                future = executor.submit(ping, args.base_url, key, ref, args.timeout)
                futures[future] = (next_index, ref)
                next_index += 1
            while futures:
                for future in as_completed(tuple(futures)):
                    index, ref = futures.pop(future)
                    report(index, ref, future.result())
                    if next_index < len(pool):
                        next_ref = pool[next_index]
                        future = executor.submit(ping, args.base_url, key, next_ref, args.timeout)
                        futures[future] = (next_index, next_ref)
                        next_index += 1
                    break

    final_results = [result for result in results if result is not None]
    counts = summarize_results(final_results)
    worst_latency = max((result["latency_s"] for result in final_results), default=0.0)
    print(
        f"summary: {counts['native']} native ok, {counts['substituted']} substituted, "
        f"{counts['errors']} ERR; worst latency {worst_latency:.1f}s"
    )
    effective_models = sorted(
        {result["chosen_model"] for result in final_results if result["status"] != "error"}
    )
    diversity = ", ".join(effective_models)
    print(
        f"  diversity: {len(effective_models)} effective model(s) across "
        f"{len(pool)} probed models: {diversity}"
    )
    if len(pool) >= 10 and len(effective_models) <= 2:
        print(
            f"  diversity: only {len(effective_models)} effective model(s) serving "
            f"{len(pool)} probed models ({diversity})"
        )
    lane_note = unhealthy_lane_note(final_results, lanes)
    if lane_note:
        print(f"  lane cause: {lane_note}")

    if args.json is not None:
        args.json.write_text(json.dumps(final_results, indent=2) + "\n", encoding="utf-8")

    if states:
        tripped = ", ".join(f"{name}={mode}" for name, mode in sorted(states.items()))
        print(f"  breakers: {tripped}")

    if run_is_unhealthy(counts, len(pool)):
        print(f"{counts['errors']}/{len(pool)} model(s) hard ERR", file=sys.stderr)
        return 1
    print(f"{counts['native'] + counts['substituted']}/{len(pool)} models served")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
