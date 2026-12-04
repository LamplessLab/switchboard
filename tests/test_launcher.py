"""Boot configuration validation is table-driven and fail closed."""

from __future__ import annotations

from pathlib import Path

import pytest

from switchboard.config import load_config
from switchboard.providers import ValidationError

VALID = {
    "providers": [
        {
            "name": "local",
            "kind": "local",
            "base_url": "http://localhost:11434/v1",
            "models": [{"name": "model-a", "capabilities": ["text"]}],
            "cost_tier": "free",
        }
    ],
    "auth": {"mode": "single"},
    "spend_caps": {"ceiling_usd": 3.0, "window_s": 3600},
}


def _write_config(tmp_path: Path, config: object) -> Path:
    path = tmp_path / "switchboard.yaml"
    import yaml

    path.write_text(yaml.safe_dump(config))
    return path


def test_valid_config_loads_runtime_settings(tmp_path: Path) -> None:
    path = _write_config(tmp_path, VALID)

    config = load_config(path, env={"SWITCHBOARD_AUTH_TOKEN": "test-token"})

    assert [provider.name for provider in config.providers] == ["local"]
    assert config.ceiling_usd == 3.0
    assert config.window_s == 3600.0
    assert config.env == {"SWITCHBOARD_AUTH_TOKEN": "test-token"}


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("empty providers", "providers must not be empty"),
        ("missing providers", "providers must be a list"),
        ("missing auth", "auth must be"),
        ("unsupported auth", "only single-token auth is supported"),
        ("missing token", "SWITCHBOARD_AUTH_TOKEN must be set"),
        ("missing spend caps", "spend_caps must define"),
        ("invalid ceiling", "spend_caps.ceiling_usd must be"),
        ("negative window", "spend_caps.window_s must be"),
        ("unknown field", "unknown top-level field"),
    ],
)
def test_invalid_config_fails_closed(tmp_path: Path, change: str, error: str) -> None:
    config = {**VALID, "spend_caps": dict(VALID["spend_caps"])}
    env = {"SWITCHBOARD_AUTH_TOKEN": "test-token"}
    if change == "empty providers":
        config["providers"] = []
    elif change == "missing providers":
        del config["providers"]
    elif change == "missing auth":
        del config["auth"]
    elif change == "unsupported auth":
        config["auth"] = {"mode": "keys"}
    elif change == "missing token":
        env = {}
    elif change == "missing spend caps":
        del config["spend_caps"]
    elif change == "invalid ceiling":
        config["spend_caps"]["ceiling_usd"] = "many"
    elif change == "negative window":
        config["spend_caps"]["window_s"] = -1
    elif change == "unknown field":
        config["typo"] = True

    with pytest.raises(ValidationError, match=error):
        load_config(_write_config(tmp_path, config), env=env)
