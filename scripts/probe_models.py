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
        },
        method="POST",
    )
    started = time.perf_counter()
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                response.read()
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
            if attempt == 0 and breaker_503:
                continue
            return False, time.perf_counter() - started, f"HTTP {exc.code}: {detail}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            return False, time.perf_counter() - started, f"{type(exc).__name__}: {reason}"
    raise AssertionError("unreachable")


def breaker_states(base_url: str, key: str, timeout: float = PING_TIMEOUT_S) -> dict[str, str]:
    """Per-provider breaker mode from /health (empty when the field is absent)."""
    request = urllib.request.Request(
        _validated_url(base_url, "/health"),
        headers={"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return {}
    states = payload.get("breakers") if isinstance(payload, dict) else None
    return dict(states) if isinstance(states, dict) else {}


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
    parser.add_argument("--key-env", default="SWITCHBOARD_API_KEY")
    parser.add_argument("--key-file", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.key_file is not None:
        key = key_from_dotenv(args.key_file, args.key_env)
    else:
        key = os.environ.get(args.key_env, "")
    if not key:
        raise SystemExit(f"{args.key_env} is not set — refusing to probe")

    pool = load_pool(args.config)
    print(f"probing {len(pool)} models via {args.base_url}")

    failures = 0
    for ref in pool:
        ok, latency, detail = ping(args.base_url, key, ref, args.timeout)
        mark = "ok " if ok else "ERR"
        line = f"  {mark} {ref.provider}/{ref.model} — {latency:.1f}s"
        if not ok:
            failures += 1
            line += f" — {detail}"
        print(line)
        sys.stdout.flush()

    states = breaker_states(args.base_url, key, args.timeout)
    if states:
        tripped = ", ".join(f"{name}={mode}" for name, mode in sorted(states.items()))
        print(f"  breakers: {tripped}")

    if failures:
        print(f"{failures}/{len(pool)} model(s) FAILED", file=sys.stderr)
        return 1
    print(f"all {len(pool)} models ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
