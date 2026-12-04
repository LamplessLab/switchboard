"""Empirical image and context capability probes."""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PROBE = Path("data/probe.json")
DEFAULT_OUT = Path("data/providers.yaml")
TIMEOUT_S = 8.0
MAX_REQUESTS = 6
_PNG = base64.b64encode(
    bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489")
    + bytes.fromhex("0000000b49444154789c636000020000050001a5f645400000000049454e44ae426082")
).decode()
Transport = Callable[[str, str, str | None, dict[str, Any], float], tuple[int, Any]]
Clock = Callable[[], date]


def plan(records: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Produce the deterministic per-model probe list."""
    result: list[dict[str, str]] = []
    for record in records:
        provider, api, model = record.get("provider"), record.get("api"), record.get("model")
        if isinstance(provider, str) and isinstance(api, str) and isinstance(model, str):
            result.append({"provider": provider, "api": api.rstrip("/"), "model": model})
    return sorted(result, key=lambda item: (item["provider"], item["model"]))


def parse_context_limit(payload: Any) -> int | None:
    """Extract a context limit only when explicitly present in an error response."""
    if not isinstance(payload, dict):
        return None
    text = json.dumps(payload).lower()
    if not any(word in text for word in ("context", "maximum context", "too many tokens")):
        return None
    matches = re.findall(r"(?:maximum|limit|allowed|context(?:_window)?)[^0-9]{0,30}(\d{3,})", text)
    values = [int(match) for match in matches if 0 < int(match) < 10_000_000]
    return min(values) if values else None


def image_verdict(status: int, payload: Any) -> tuple[bool | None, str]:
    """Classify an image request using response shape or explicit rejection evidence."""
    text = json.dumps(payload).lower() if isinstance(payload, (dict, list, str)) else ""
    if status == 429 or status >= 500:
        return None, f"HTTP {status}; ambiguous"
    if status >= 400:
        if any(word in text for word in ("image", "vision", "image_url", "unsupported content")):
            return False, "server rejected image input"
        return None, f"HTTP {status}; ambiguous"
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("choices"), list)
        and payload["choices"]
    ):
        return True, "image request accepted"
    return None, "unexpected response; ambiguous"


def _request(
    url: str, model: str, key: str | None, body: dict[str, Any], timeout: float
) -> tuple[int, Any]:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(  # noqa: S310
        url, data=json.dumps(body).encode(), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:  # noqa: S310
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read().decode())
        except (json.JSONDecodeError, OSError):
            return error.code, {}
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return 0, {}


def run_capabilities(
    probe_path: Path = DEFAULT_PROBE,
    out_path: Path = DEFAULT_OUT,
    *,
    dry_run: bool = False,
    transport: Transport | None = None,
    clock: Clock = date.today,
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    records = plan(json.loads(probe_path.read_text()))
    if dry_run:
        return records
    fn = transport or _request
    env = env if env is not None else dict(os.environ)

    def probe(item: dict[str, str]) -> dict[str, Any]:
        model, api = item["model"], item["api"]
        key = env.get(f"{item['provider'].upper()}_API_KEY")
        url = f"{api}/chat/completions"
        image_body = {
            "model": model,
            "max_tokens": 1,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this image."},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{_PNG}"},
                        },
                    ],
                }
            ],
        }
        try:
            status, payload = fn(url, model, key, image_body, TIMEOUT_S)
            image, evidence = image_verdict(status, payload)
            status2, payload2 = fn(
                url,
                model,
                key,
                {
                    "model": model,
                    "max_tokens": 1,
                    "messages": [{"role": "user", "content": "context check"}],
                },
                TIMEOUT_S,
            )
            context = parse_context_limit(payload2) if status2 >= 400 else None
            if context is None:
                evidence += "; context limit unknown (no explicit measured limit)"
            else:
                evidence += f"; context rejection reported limit {context}"
        except Exception as error:  # transport failures are unknown and never expose credentials
            image, evidence, context = None, f"probe failed: {type(error).__name__}", None
        return {
            **item,
            "capabilities": {
                "image": image if image is not None else "unknown",
                "context_limit": context if context is not None else "unknown",
                "checked_at": clock().isoformat(),
                "evidence": evidence[:200],
            },
        }

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(records)))) as pool:
        results = list(pool.map(probe, records))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(yaml.safe_dump({"providers": results}, sort_keys=False))
    return results
