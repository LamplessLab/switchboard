#!/usr/bin/env python3
"""Cron-friendly OpenRouter decision model quota and availability probe."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "switchboard.yaml"
COMPLETIONS_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "perplexity/pplx-decider-v1.3:free"


def configured_model(path: Path) -> str:
    """Read and validate the configured decider slug."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    model = document.get("decider_model", DEFAULT_MODEL) if isinstance(document, dict) else None
    if not isinstance(model, str) or not model.strip():
        raise ValueError("decider_model must be a non-empty model slug")
    return model.strip()


def probe(model: str, api_key: str, timeout: float = 20.0) -> tuple[bool, int, str | None]:
    """Send a minimal completion and return success, latency, and error class."""
    started = time.perf_counter()
    if not api_key:
        return False, 0, "MissingAPIKey"
    request = urllib.request.Request(
        COMPLETIONS_URL,
        data=json.dumps(
            {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1}
        ).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    error_class: str | None = None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            response.read()
            if not 200 <= response.status < 300:
                error_class = f"HTTP{response.status}"
    except urllib.error.HTTPError as exc:
        error_class = f"HTTP{exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        error_class = type(exc).__name__
    return error_class is None, round((time.perf_counter() - started) * 1000), error_class


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--timeout", type=float, default=20.0)
    args = parser.parse_args(argv)
    model = ""
    started = time.perf_counter()
    try:
        model = configured_model(args.config)
        ok, latency_ms, error_class = probe(
            model, os.environ.get("OPENROUTER_API_KEY", ""), args.timeout
        )
    except Exception as exc:
        ok = False
        latency_ms = round((time.perf_counter() - started) * 1000)
        error_class = type(exc).__name__
    print(
        json.dumps(
            {
                "model": model,
                "ok": ok,
                "latency_ms": latency_ms,
                "error_class": error_class,
                "ts": datetime.now(UTC).isoformat(),
            },
            separators=(",", ":"),
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
