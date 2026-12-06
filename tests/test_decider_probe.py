"""Table-driven tests for the decider health probe."""

from __future__ import annotations

from typing import Any

import pytest

from switchboard.decider import DEFAULT_MODEL
from switchboard.decider_probe import COMPLETIONS_URL, classify_status, configured_model, probe


@pytest.mark.parametrize(
    ("status", "expected"),
    [(200, "ok"), (204, "ok"), (402, "402"), (400, "other"), (500, "other")],
)
def test_classify_status(status: int, expected: str) -> None:
    assert classify_status(status) == expected


def test_probe_sends_one_token_request_and_classifies_response() -> None:
    seen: dict[str, Any] = {}

    def transport(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> int:
        seen.update(url=url, headers=headers, body=body, timeout=timeout)
        return 200

    assert probe("test-key", transport=transport) == "ok"
    assert seen["url"] == COMPLETIONS_URL
    assert seen["headers"]["Authorization"] == "Bearer test-key"
    assert seen["body"]["max_tokens"] == 1


def test_probe_maps_transport_errors_and_missing_key_to_other() -> None:
    def broken(*_args: Any) -> int:
        raise OSError("offline")

    assert probe("test-key", transport=broken) == "other"
    assert probe("") == "other"


def test_configured_model_reads_nested_schema_and_resolves_auto(tmp_path: Any) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("decision_model:\n  model: auto\n  provider: openrouter\n  enabled: true\n")

    assert configured_model(path) == (DEFAULT_MODEL, "openrouter", True)


def test_configured_model_falls_back_to_legacy_flat_key(tmp_path: Any) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("decider_model: legacy/model\n")

    assert configured_model(path) == ("legacy/model", "openrouter", True)
