"""Table-driven tests for the decider health probe."""

from __future__ import annotations

import json
from typing import Any

import pytest

from switchboard.decider_probe import COMPLETIONS_URL, classify_status, probe
from switchboard.scripts.probe_decider_model import configured_model, main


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


def test_configured_model_reads_decider_slug(tmp_path: Any) -> None:
    config = tmp_path / "switchboard.yaml"
    config.write_text("decider_model: vendor/model\n", encoding="utf-8")
    assert configured_model(config) == "vendor/model"


def test_cron_entrypoint_emits_structured_json(
    monkeypatch: Any, tmp_path: Any, capsys: Any
) -> None:
    config = tmp_path / "switchboard.yaml"
    config.write_text("decider_model: vendor/model\n", encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(
        "switchboard.scripts.probe_decider_model.probe",
        lambda model, api_key, timeout: (True, 17, None),
    )

    assert main(["--config", str(config)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["model"] == "vendor/model"
    assert record["ok"] is True
    assert record["latency_ms"] == 17
    assert record["error_class"] is None
    assert record["ts"]


def test_cron_entrypoint_exits_nonzero_when_probe_fails(
    monkeypatch: Any, tmp_path: Any, capsys: Any
) -> None:
    config = tmp_path / "switchboard.yaml"
    config.write_text("decider_model: vendor/model\n", encoding="utf-8")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(
        "switchboard.scripts.probe_decider_model.probe",
        lambda model, api_key, timeout: (False, 8, "HTTP402"),
    )

    assert main(["--config", str(config)]) == 1
    assert json.loads(capsys.readouterr().out)["error_class"] == "HTTP402"
