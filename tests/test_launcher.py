"""Boot configuration validation is table-driven and fail closed."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

import pytest

from switchboard import launcher
from switchboard.cli import main
from switchboard.config import load_config
from switchboard.providers import Model, Provider, ValidationError
from switchboard.server import ProxyConfig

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


def test_serve_cli_runs_launcher_and_closes_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_config(tmp_path, VALID)
    monkeypatch.setenv("SWITCHBOARD_AUTH_TOKEN", "test-token")
    calls: list[object] = []

    class FakeServer:
        def serve_forever(self) -> None:
            calls.append("serve_forever")

        def server_close(self) -> None:
            calls.append("server_close")

    def fake_make_server(address: tuple[str, int], config: object) -> FakeServer:
        calls.extend((address, config))
        return FakeServer()

    monkeypatch.setattr(launcher, "make_server", fake_make_server)
    monkeypatch.setattr(launcher, "probe_models", lambda _plan: [])
    monkeypatch.setattr(launcher, "_write_catalog_report", lambda *_args: None)

    assert main(["serve", "--config", str(path)]) == 0
    assert calls[0] == ("127.0.0.1", 8000)
    assert isinstance(calls[1], ProxyConfig)
    assert calls[1].ceiling_usd == 3.0
    assert calls[2:] == ["serve_forever", "server_close"]


def test_serve_cli_prints_validation_error_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_config(tmp_path, VALID)
    monkeypatch.delenv("SWITCHBOARD_AUTH_TOKEN", raising=False)

    assert main(["serve", "--config", str(path)]) == 2
    assert "SWITCHBOARD_AUTH_TOKEN must be set" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("empty providers", "providers must not be empty"),
        ("missing providers", "providers must be a list"),
        ("missing auth", "auth must be"),
        ("unsupported auth", r"auth\.mode must be one of"),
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
        config["auth"] = {"mode": "multi"}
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


def _probe_config(model_map: dict[str, list[str]]) -> ProxyConfig:
    providers = [
        Provider(
            name=name,
            kind="remote",
            base_url=f"https://{name}.example/v1",
            models=tuple(Model(name) for name in models),
            cost_tier="free",
        )
        for name, models in model_map.items()
    ]
    return ProxyConfig(providers=providers, sheet={})


def _fail_probe(key: str) -> list[dict[str, object]]:
    return [
        {
            "provider": "openrouter",
            "model": "ernie-5.5-flash-preview:free",
            "model_key": key,
            "status": "error",
            "error_class": "upstream_4xx",
            "reason": "free-models-per-day",
            "checked_at": time.time(),
        }
    ]


def test_quarantine_disables_model_but_keeps_provider(monkeypatch):
    monkeypatch.setattr(
        launcher,
        "probe_models",
        lambda _plan: _fail_probe("openrouter/ernie-5.5-flash-preview:free"),
    )
    monkeypatch.setattr(launcher, "_write_catalog_report", lambda *_a: None)

    config = _probe_config({"openrouter": ["ernie-5.5-flash-preview:free"], "local": ["model-a"]})
    launcher._probe_and_quarantine(config)

    openrouter = config.providers[0]
    assert openrouter.name == "openrouter"
    model = openrouter.models[0]
    assert model.name == "ernie-5.5-flash-preview:free"
    assert model.enabled is False
    # Provider is still in the pool → dashboard keeps listing it.
    assert sorted(p.name for p in config.providers) == ["local", "openrouter"]

    # Healthy provider untouched.
    local = next(p for p in config.providers if p.name == "local")
    assert local.models[0].enabled is True


def test_all_models_quarantine_leaves_pool_untouched(monkeypatch):
    monkeypatch.setattr(
        launcher,
        "probe_models",
        lambda _plan: [
            {
                "provider": "openrouter",
                "model": "m1",
                "model_key": "openrouter/m1",
                "status": "error",
                "error_class": "upstream_4xx",
                "reason": "free-models-per-day",
                "checked_at": time.time(),
            }
        ],
    )
    monkeypatch.setattr(launcher, "_write_catalog_report", lambda *_a: None)

    config = _probe_config({"openrouter": ["m1"]})
    launcher._probe_and_quarantine(config)

    # Fail-open: a total probe failure does not blackhole routing.
    assert [m.name for m in config.providers[0].models] == ["m1"]
    assert config.providers[0].models[0].enabled is True


def test_rate_limit_does_not_disable_model(monkeypatch):
    monkeypatch.setattr(
        launcher,
        "probe_models",
        lambda plan: [
            {
                "provider": "openrouter",
                "model": "m1",
                "model_key": "openrouter/m1",
                "status": "error",
                "error_class": "upstream_5xx",
                "reason": "429 rate limit",
                "checked_at": time.time(),
            }
        ],
    )
    monkeypatch.setattr(launcher, "_write_catalog_report", lambda *_a: None)
    config = _probe_config({"openrouter": ["m1"], "local": ["m2"]})
    launcher._probe_and_quarantine(config)
    assert next(p for p in config.providers if p.name == "openrouter").models[0].enabled


def test_reprobe_restores_recovered_model(monkeypatch):
    config = _probe_config({"openrouter": ["m1"], "local": ["m2"]})
    config.providers = tuple(
        replace(provider, models=tuple(replace(model, enabled=False) for model in provider.models))
        if provider.name == "openrouter"
        else provider
        for provider in config.providers
    )
    probed: list[str] = []

    def recover(plan):
        probed.extend(entry["model_key"] for entry in plan)
        return [{"model_key": "openrouter/m1", "status": "ok"}]

    monkeypatch.setattr(launcher, "probe_models", recover)
    launcher._reprobe_quarantined(config)
    assert next(p for p in config.providers if p.name == "openrouter").models[0].enabled
    assert probed == ["openrouter/m1"]
