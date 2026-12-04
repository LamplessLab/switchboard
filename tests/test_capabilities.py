from __future__ import annotations

import json

import pytest

from switchboard.capabilities import image_verdict, parse_context_limit, run_capabilities


@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (200, {"choices": [{"message": {"content": "image"}}]}, True),
        (400, {"error": {"message": "image_url is not supported"}}, False),
        (429, {"error": {"message": "rate limit"}}, None),
        (200, {"unexpected": True}, None),
    ],
)
def test_image_verdicts(status, payload, expected):
    assert image_verdict(status, payload)[0] is expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"error": {"message": "maximum context length is 8192 tokens"}}, 8192),
        ({"error": {"message": "too many tokens; limit: 4096"}}, 4096),
        ({"error": {"message": "invalid request"}}, None),
        (None, None),
    ],
)
def test_context_limit_parsing(payload, expected):
    assert parse_context_limit(payload) == expected


def test_transport_failures_propagate_unknown(tmp_path):
    probe = tmp_path / "probe.json"
    probe.write_text(
        json.dumps([{"provider": "p", "api": "https://example.test/v1", "model": "m"}])
    )
    result = run_capabilities(
        probe,
        tmp_path / "providers.yaml",
        transport=lambda *_: (429, {}),
        clock=lambda: __import__("datetime").date(2026, 1, 2),
    )
    assert result[0]["capabilities"]["image"] == "unknown"
    assert result[0]["capabilities"]["context_limit"] == "unknown"


def test_dry_run_writes_nothing(tmp_path):
    probe, out = tmp_path / "probe.json", tmp_path / "providers.yaml"
    probe.write_text(
        json.dumps([{"provider": "p", "api": "https://example.test/v1", "model": "m"}])
    )
    assert len(run_capabilities(probe, out, dry_run=True)) == 1
    assert not out.exists()
