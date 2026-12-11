"""M0.1 — measure the provider pool.

Enumerate providers from the Hermes config, ping each with a 1-token
completion, and record `alive / latency_ms / error` to `data/probe.json`.

Keys are resolved at runtime (env first, then the config's own `api_key`
field) and never written into the probe output.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .prices import attach_prices
from .providers import substitute_env

DEFAULT_CONFIG = Path.home() / ".hermes" / "config.yaml"
DEFAULT_OUT = Path("data/probe.json")
MAX_ENDPOINTS = 12
PING_TIMEOUT_S = 10.0

# (alive, error) — error is "" or a short reason when alive is False.
HttpFn = Callable[[str, str, str | None, float], tuple[bool, str]]


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    api: str
    default_model: str
    models: tuple[str, ...] = ()
    key_env: str | None = None
    api_key: str | None = None


def load_providers(cfg: dict[str, Any]) -> list[ProviderSpec]:
    """Enumerate `providers` from the config dict; skip malformed entries.

    Accepts both config shapes: switchboard's list form (`base_url`, models as
    objects with `capabilities`) and the legacy mapping form (`api`,
    `default_model`, models as plain strings).
    """
    specs: list[ProviderSpec] = []
    raw_providers = cfg.get("providers") or []
    if isinstance(raw_providers, dict):
        entries: list[tuple[Any, Any]] = list(raw_providers.items())
    elif isinstance(raw_providers, list):
        entries = [(p.get("name"), p) for p in raw_providers if isinstance(p, dict)]
    else:
        entries = []
    for name, raw in entries:
        if not isinstance(raw, dict):
            continue
        api = str(raw.get("base_url") or raw.get("api") or "").rstrip("/")
        model_names: list[str] = []
        for m in raw.get("models") or []:
            if isinstance(m, dict):
                if m.get("enabled") is False:
                    continue
                if isinstance(m.get("name"), str):
                    model_names.append(m["name"])
            else:
                model_names.append(str(m))
        default_model = str(raw.get("default_model") or "")
        if not default_model:
            default_model = _pick_default_model(raw.get("models") or [], model_names)
        key_env = raw.get("key_env")
        api_key = raw.get("api_key")
        if not api or not default_model:
            continue
        specs.append(
            ProviderSpec(
                str(name),
                api,
                default_model,
                tuple(model_names),
                key_env=key_env if isinstance(key_env, str) else None,
                api_key=api_key if isinstance(api_key, str) and api_key else None,
            )
        )
    return specs


def _pick_default_model(raw_models: list[Any], model_names: list[str]) -> str:
    """First enabled model declaring the `default` capability, else the first model."""
    for m in raw_models:
        if not isinstance(m, dict) or m.get("enabled") is False:
            continue
        name = m.get("name")
        if "default" in (m.get("capabilities") or []) and isinstance(name, str):
            return name
    return model_names[0] if model_names else ""


def resolve_key(spec: ProviderSpec, env: dict[str, str]) -> str | None:
    """Key from config's `key_env` (env var) first, else its own `api_key`."""
    if spec.key_env:
        key = env.get(spec.key_env) or env.get(f"{spec.key_env}_API_KEY")
        if key:
            return key
    return spec.api_key


def _http_post(url: str, model: str, auth: str | None, timeout: float) -> tuple[bool, str]:
    """POST a 1-token completion; return (alive, error_reason)."""
    body = json.dumps(
        {"model": model, "messages": [{"role": "user", "content": "a"}], "max_tokens": 1}
    ).encode()
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.reason}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return False, str(e)[:200]
    except json.JSONDecodeError:
        return False, "non-JSON response"
    if isinstance(payload, dict) and isinstance(payload.get("choices"), list):
        return True, ""
    return False, "unexpected response shape"


def ping(
    spec: ProviderSpec,
    key: str | None,
    timeout: float = PING_TIMEOUT_S,
    http: HttpFn | None = None,
) -> dict[str, Any]:
    """One 1-token ping; always returns a record, never raises."""
    fn = http or _http_post
    start = time.monotonic()
    alive, err = fn(f"{spec.api}/chat/completions", spec.default_model, key, timeout)
    latency_ms = round((time.monotonic() - start) * 1000, 1)
    return {
        "provider": spec.name,
        "api": spec.api,
        "model": spec.default_model,
        "alive": alive,
        "latency_ms": latency_ms,
        "error": err,
    }


def run_probe(
    config_path: Path = DEFAULT_CONFIG,
    out_path: Path = DEFAULT_OUT,
    timeout: float = PING_TIMEOUT_S,
    limit: int = MAX_ENDPOINTS,
    http: HttpFn | None = None,
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Probe up to `limit` providers concurrently and write the JSON record."""
    raw_cfg = yaml.safe_load(config_path.read_text())
    env = env if env is not None else dict(os.environ)
    cfg: dict[str, Any] = raw_cfg if isinstance(raw_cfg, dict) else {}
    resolved = substitute_env(cfg, env)
    if isinstance(resolved, dict):
        cfg = resolved
    specs = load_providers(cfg)[:limit]

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(specs)))) as pool:
        futs = [pool.submit(ping, s, resolve_key(s, env), timeout, http) for s in specs]
        for f in futs:
            results.append(f.result())
    results.sort(key=lambda r: r["provider"])
    results = attach_prices(results)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=1))
    return results


def summarize(results: list[dict[str, Any]]) -> list[str]:
    lines = []
    for r in results:
        status = "alive" if r["alive"] else "DEAD"
        err = f" ({r['error']})" if r["error"] else ""
        lines.append(f"{r['provider']:14s} {status} {r['latency_ms']:>8} ms{err}")
    return lines
