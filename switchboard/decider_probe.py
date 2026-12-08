"""Low-cost health probe for the OpenRouter decision model."""

from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from .decider import API_KEY_ENV, DECISION_QUESTIONS, DECISIONS_URL, DEFAULT_MODEL

TIMEOUT_S = 20.0
DEFAULT_CONFIG = Path(os.environ.get("SWITCHBOARD_CONFIG", "switchboard.yaml"))

ProbeTransport = Callable[[str, dict[str, str], dict[str, Any], float], int]


def classify_status(status: int) -> str:
    """Map an HTTP response code to the stable probe result vocabulary."""
    if status == 200:
        return "ok"
    return "402" if status == 402 else "other"


def _http_post(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> int:
    request = urllib.request.Request(  # noqa: S310
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            response.read()
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code


def probe(
    api_key: str,
    *,
    model: str = DEFAULT_MODEL,
    transport: ProbeTransport = _http_post,
    timeout: float = TIMEOUT_S,
) -> str:
    """Make one Decisions API request and return ``ok``, ``402`` or ``other``."""
    if not api_key:
        return "other"
    try:
        status = transport(
            DECISIONS_URL,
            {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            {
                "model": model,
                "state": {"request_class": "text", "message_length": 4, "capabilities": []},
                "questions": DECISION_QUESTIONS,
            },
            timeout,
        )
    except Exception:
        return "other"
    return classify_status(status)


def configured_model(config_path: Path) -> tuple[str, str, bool]:
    """Read decision model settings, with compatibility for the old flat key."""
    document = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(document, dict):
        raise ValueError("config must be a mapping")
    settings = document.get("decision_model")
    if not isinstance(settings, dict):
        model = document.get("decider_model", DEFAULT_MODEL)
        provider, enabled = "openrouter", True
    else:
        model = settings.get("model", DEFAULT_MODEL)
        provider = settings.get("provider", "openrouter")
        enabled = settings.get("enabled", True)
    if not isinstance(model, str) or not model.strip():
        raise ValueError("decision model must be a non-empty string")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("decision model provider must be a non-empty string")
    if not isinstance(enabled, bool):
        raise ValueError("decision_model.enabled must be a boolean")
    # 'auto' means use the probe's pinned known-good OpenRouter model.
    return (DEFAULT_MODEL if model.strip().lower() == "auto" else model.strip(), provider, enabled)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)
    try:
        model, provider, enabled = configured_model(args.config)
        if provider != "openrouter":
            result = "other"
        elif not enabled:
            result = "disabled"
        else:
            result = probe(os.environ.get(API_KEY_ENV, ""), model=model)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"status": "other", "error": str(exc)}))
        return 1
    print(json.dumps({"status": result, "model": model, "provider": provider}))
    return 0 if result in {"ok", "disabled"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
