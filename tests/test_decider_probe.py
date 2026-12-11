"""Table-driven tests for the decider health probe."""

from __future__ import annotations

import json
import plistlib
from typing import Any

import pytest

from scripts.decider_health import main as health_main
from scripts.decider_probe_launchd import LABEL, render_plist
from switchboard.decider import DECISION_QUESTIONS, DECISIONS_URL, DEFAULT_MODEL
from switchboard.decider_probe import (
    classify_status,
    configured_model,
    probe,
)
from switchboard.scripts.probe_decider_model import configured_model as script_configured_model
from switchboard.scripts.probe_decider_model import main as cron_main


@pytest.mark.parametrize(
    ("status", "expected"),
    [(200, "ok"), (204, "other"), (402, "402"), (400, "other"), (500, "other")],
)
def test_classify_status(status: int, expected: str) -> None:
    assert classify_status(status) == expected


def test_probe_sends_one_token_request_and_classifies_response() -> None:
    seen: dict[str, Any] = {}

    def transport(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> int:
        seen.update(url=url, headers=headers, body=body, timeout=timeout)
        return 200

    assert probe("test-key", transport=transport) == "ok"
    assert seen["url"] == DECISIONS_URL
    assert seen["headers"]["Authorization"] == "Bearer test-key"
    assert seen["body"] == {
        "model": DEFAULT_MODEL,
        "state": {"request_class": "text", "message_length": 4, "capabilities": []},
        "questions": DECISION_QUESTIONS,
    }


def test_probe_maps_transport_errors_and_missing_key_to_other() -> None:
    def broken(*_args: Any) -> int:
        raise OSError("offline")

    assert probe("test-key", transport=broken) == "other"
    assert probe("") == "other"


def test_script_configured_model_uses_shared_configured_model(tmp_path: Any) -> None:
    config = tmp_path / "switchboard.yaml"
    config.write_text(
        "decision_model:\n  model: auto\n  provider: openrouter\n  enabled: true\n",
        encoding="utf-8",
    )
    assert script_configured_model(config) == (DEFAULT_MODEL, "openrouter", True)


def test_cron_entrypoint_emits_structured_json(
    monkeypatch: Any, tmp_path: Any, capsys: Any
) -> None:
    config = tmp_path / "switchboard.yaml"
    config.write_text(
        "decision_model:\n  model: vendor/model\n  provider: openrouter\n  enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(
        "switchboard.scripts.probe_decider_model.probe",
        lambda model, api_key, timeout: (True, 17, None),
    )

    assert cron_main(["--config", str(config)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["model"] == "vendor/model"
    assert record["provider"] == "openrouter"
    assert record["status"] == "ok"
    assert record["latency_ms"] == 17
    assert record["error_class"] is None
    assert record["ts"]


def test_cron_entrypoint_exits_nonzero_when_probe_fails(
    monkeypatch: Any, tmp_path: Any, capsys: Any
) -> None:
    config = tmp_path / "switchboard.yaml"
    config.write_text(
        "decision_model:\n  model: vendor/model\n  provider: openrouter\n  enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(
        "switchboard.scripts.probe_decider_model.probe",
        lambda model, api_key, timeout: (False, 8, "HTTP402"),
    )

    assert cron_main(["--config", str(config)]) == 1
    record = json.loads(capsys.readouterr().out)
    assert record["error_class"] == "HTTP402"
    assert record["status"] == "402"


def test_health_entrypoint_reads_nested_schema_and_resolves_auto(
    monkeypatch: Any, tmp_path: Any, capsys: Any
) -> None:
    config = tmp_path / "switchboard.yaml"
    config.write_text(
        "decision_model:\n  model: auto\n  provider: openrouter\n  enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr("switchboard.decider_probe.probe", lambda *args, **kwargs: "ok")

    assert health_main(["--config", str(config)]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record == {"status": "ok", "model": DEFAULT_MODEL, "provider": "openrouter"}


def test_configured_model_reads_nested_schema_and_resolves_auto(tmp_path: Any) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("decision_model:\n  model: auto\n  provider: openrouter\n  enabled: true\n")

    assert configured_model(path) == (DEFAULT_MODEL, "openrouter", True)


def test_configured_model_falls_back_to_legacy_flat_key(tmp_path: Any) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("decider_model: legacy/model\n")

    assert configured_model(path) == ("legacy/model", "openrouter", True)


def test_decider_probe_launchd_plist_schedule_and_paths(tmp_path: Any) -> None:
    payload = plistlib.loads(render_plist(tmp_path))
    hosted = tmp_path / "switchboard-hosted"
    assert payload["Label"] == LABEL
    assert payload["ProgramArguments"] == ["/bin/bash", str(hosted / "decider_probe_wrapper.sh")]
    assert payload["StartCalendarInterval"] == {"Weekday": 1, "Hour": 3, "Minute": 40}
    assert payload["StandardOutPath"] == str(hosted / "decider_probe.log")
    assert payload["StandardErrorPath"] == str(hosted / "decider_probe.log")
