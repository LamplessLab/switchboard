"""Low-cost health probe for the OpenRouter decision model."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from .decider import API_KEY_ENV, DEFAULT_MODEL

COMPLETIONS_URL = "https://openrouter.ai/api/v1/chat/completions"
TIMEOUT_S = 20.0

ProbeTransport = Callable[[str, dict[str, str], dict[str, Any], float], int]


def classify_status(status: int) -> str:
    """Map an HTTP response code to the stable probe result vocabulary."""
    if 200 <= status < 300:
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
    """Make one real, one-token completion and return ``ok``, ``402`` or ``other``."""
    if not api_key:
        return "other"
    try:
        status = transport(
            COMPLETIONS_URL,
            {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            {"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
            timeout,
        )
    except Exception:
        return "other"
    return classify_status(status)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    args = parser.parse_args(argv)
    del args
    result = probe(os.environ.get(API_KEY_ENV, ""))
    print(f"decider probe: {result}")
    if result != "ok":
        print(f"decider probe failed: {result}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
