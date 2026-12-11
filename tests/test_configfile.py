"""Config-file mutations: add/remove providers and models, toggles, context.

Each mutation must round-trip through YAML, keep the rest of the document
verbatim, and never leave a file the server would refuse to load.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from switchboard.configfile import (
    add_provider,
    read_doc,
    remove_model,
    remove_provider,
    set_model_context_window,
    set_model_enabled,
)
from switchboard.providers import ValidationError

BASE = {
    "providers": [
        {
            "name": "p1",
            "kind": "remote",
            "base_url": "https://example/v1",
            "cost_tier": "free",
            "key_env": "P1_KEY",
            "models": [
                {
                    "name": "m1",
                    "capabilities": ["text", "default"],
                    "context_window": 8192,
                    "rank": 10,
                },
                {"name": "m2", "capabilities": ["text"], "rank": 5},
            ],
        }
    ],
    "auth": {"mode": "single"},
    "spend_caps": {"ceiling_usd": 1.0, "window_s": 3600},
}


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "switchboard.yaml"
    path.write_text(yaml.safe_dump(BASE, sort_keys=False))
    return path


def test_add_provider_persists_and_keeps_rest(config_path: Path) -> None:
    add_provider(
        config_path,
        {
            "name": "p2",
            "kind": "remote",
            "base_url": "https://two/v1",
            "cost_tier": "cheap",
            "models": [{"name": "x", "capabilities": ["text"], "rank": 1}],
        },
    )
    doc = read_doc(config_path)
    assert [p["name"] for p in doc["providers"]] == ["p1", "p2"]
    assert doc["auth"] == {"mode": "single"}
    assert doc["spend_caps"]["ceiling_usd"] == 1.0


def test_add_provider_rejects_duplicate(config_path: Path) -> None:
    with pytest.raises(ValidationError, match="already exists"):
        add_provider(
            config_path,
            {
                "name": "p1",
                "kind": "remote",
                "base_url": "https://dup/v1",
                "models": [{"name": "x", "capabilities": ["text"], "rank": 1}],
            },
        )


def test_remove_provider(config_path: Path) -> None:
    add_provider(
        config_path,
        {
            "name": "p2",
            "kind": "remote",
            "base_url": "https://two/v1",
            "cost_tier": "cheap",
            "models": [{"name": "x", "capabilities": ["text"], "rank": 1}],
        },
    )
    remove_provider(config_path, "p2")
    assert [p["name"] for p in read_doc(config_path)["providers"]] == ["p1"]


def test_remove_provider_missing(config_path: Path) -> None:
    with pytest.raises(ValidationError, match="not found"):
        remove_provider(config_path, "nope")


def test_remove_model(config_path: Path) -> None:
    remove_model(config_path, "p1", "m2")
    models = read_doc(config_path)["providers"][0]["models"]
    assert [m["name"] for m in models] == ["m1"]


def test_remove_model_missing(config_path: Path) -> None:
    with pytest.raises(ValidationError, match="not found"):
        remove_model(config_path, "p1", "nope")


def test_remove_last_model_points_at_provider_removal(config_path: Path) -> None:
    remove_model(config_path, "p1", "m2")
    with pytest.raises(ValidationError, match="no models left"):
        remove_model(config_path, "p1", "m1")


def test_set_model_enabled_roundtrip(config_path: Path) -> None:
    set_model_enabled(config_path, "p1", "m1", False)
    assert read_doc(config_path)["providers"][0]["models"][0]["enabled"] is False
    set_model_enabled(config_path, "p1", "m1", True)
    assert read_doc(config_path)["providers"][0]["models"][0]["enabled"] is True


def test_set_model_context_window_set_and_clear(config_path: Path) -> None:
    set_model_context_window(config_path, "p1", "m2", 32000)
    assert read_doc(config_path)["providers"][0]["models"][1]["context_window"] == 32000
    set_model_context_window(config_path, "p1", "m2", None)
    assert "context_window" not in read_doc(config_path)["providers"][0]["models"][1]


def test_set_model_context_window_rejects_non_positive(config_path: Path) -> None:
    with pytest.raises(ValidationError):
        set_model_context_window(config_path, "p1", "m2", 0)
