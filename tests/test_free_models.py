"""Free-model maintenance: listing parsers, sync planning, and `sync-free`."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import yaml

from switchboard.cli import main
from switchboard.free_models import (
    apply_sync,
    free_models,
    http_model_ids,
    is_free_model,
    parse_model_listing,
    plan_sync,
)
from switchboard.providers import parse_providers

# --- is_free_model -------------------------------------------------------


def test_is_free_model_accepts_every_free_suffix() -> None:
    for model_id in (
        "free",
        "opencode/big-pickle:free",
        "kilo/kilo-auto/free",
        "hy4flash-free",
        "recursive/flint-v1.1-free",
    ):
        assert is_free_model(model_id), model_id


def test_is_free_model_rejects_prose_and_paid_ids() -> None:
    for model_id in (
        "gpt-4o",
        "Free usage limit reached",  # prose must not match
        "freeway",
        "free-tier-notes",
        "claude-sonnet-4",
    ):
        assert not is_free_model(model_id), model_id


# --- parse_model_listing -------------------------------------------------


def test_parse_model_listing_skips_banners_and_ansi() -> None:
    text = (
        "\x1b[1m> build · kilo-auto/free\x1b[0m\n"
        "\n"
        "Available models:\n"
        "  kilo/nvidia/nemotron-3.5-lightning:free\n"
        "kilo/muse-ember-1.1:free   fast\n"
        "kilo/nvidia/nemotron-3.5-lightning:free\n"  # duplicate
    )
    # The banner line starts with ">", which is not an id token, so it drops.
    assert parse_model_listing(text) == [
        "Available",
        "kilo/nvidia/nemotron-3.5-lightning:free",
        "kilo/muse-ember-1.1:free",
    ]
    assert free_models(text) == [
        "kilo/nvidia/nemotron-3.5-lightning:free",
        "kilo/muse-ember-1.1:free",
    ]


def test_free_models_keeps_only_free_ids_in_order() -> None:
    text = "paid/model\nalpha:free\nbeta-free\ngamma\n"
    assert free_models(text) == ["alpha:free", "beta-free"]


# --- http_model_ids ------------------------------------------------------


def test_http_model_ids_reads_openai_payload() -> None:
    seen: dict[str, Any] = {}

    def fetch(url: str, headers, timeout: float) -> bytes:
        seen.update(url=url, headers=dict(headers), timeout=timeout)
        return json.dumps({"data": [{"id": "a"}, {"id": "b"}, {"nope": 1}]}).encode()

    ids = http_model_ids("https://api.example.com/v1/", "secret", 5.0, fetch=fetch)
    assert ids == ["a", "b"]
    assert seen["url"] == "https://api.example.com/v1/models"
    assert seen["headers"]["Authorization"] == "Bearer secret"


def test_http_model_ids_keyless_and_malformed() -> None:
    def fetch(url: str, headers, timeout: float) -> bytes:
        assert "Authorization" not in headers
        return b'{"object": "list"}'

    assert http_model_ids("http://127.0.0.1:1/v1", None, 1.0, fetch=fetch) == []


# --- plan_sync / apply_sync ----------------------------------------------


def _doc(*models: dict[str, object]) -> dict:
    return {
        "providers": [
            {
                "name": "cli",
                "kind": "exec",
                "cost_tier": "free",
                "command": ["echo", "{prompt}"],
                "models": list(models),
            }
        ]
    }


def test_plan_sync_diffs_listed_against_configured() -> None:
    providers = parse_providers(
        {
            "providers": [
                {
                    "name": "cli",
                    "kind": "exec",
                    "cost_tier": "free",
                    "command": ["echo", "{prompt}"],
                    "models": [
                        {"name": "keep-free", "capabilities": ["text", "default"]},
                        {"name": "gone-free", "capabilities": ["text", "default"]},
                        {
                            "name": "parked-free",
                            "capabilities": ["text", "default"],
                            "enabled": False,
                        },
                    ],
                }
            ]
        }
    )
    plans = plan_sync(providers, {"cli": ["keep-free", "new-free", "new2-free"], "skip": ["x"]})
    assert len(plans) == 1  # providers without a listing are skipped
    plan = plans[0]
    assert plan.add == ("new-free", "new2-free")
    assert plan.missing == ("gone-free",)
    assert plan.disabled == ("parked-free",)


def test_plan_sync_ignores_matching_listings_but_adds_others() -> None:
    providers = parse_providers(_doc({"name": "existing", "capabilities": ["text", "default"]}))
    plans = plan_sync(
        providers,
        {"cli": ["openrouter/scaledown/toolcall:free", "okay:free"]},
        ["*/scaledown/toolcall*:free"],
    )
    assert plans[0].add == ("okay:free",)
    assert plans[0].ignored == ("openrouter/scaledown/toolcall:free",)


def test_apply_sync_adds_free_models_and_optionally_disables() -> None:
    doc = _doc(
        {"name": "keep-free", "capabilities": ["text", "default"]},
        {"name": "gone-free", "capabilities": ["text", "default"]},
    )
    providers = parse_providers(doc)
    plans = plan_sync(providers, {"cli": ["keep-free", "new-free"]})

    counts = apply_sync(doc, plans, disable_missing=True)
    assert counts == {"added": 1, "disabled": 1}
    models = {m["name"]: m for m in doc["providers"][0]["models"]}
    assert models["new-free"]["cost_tier"] == "free"
    assert models["new-free"]["capabilities"] == ["text", "default"]
    assert models["gone-free"]["enabled"] is False

    # Idempotent: a second pass has nothing to do.
    doc2 = _doc(*doc["providers"][0]["models"])
    again = plan_sync(parse_providers(doc2), {"cli": ["keep-free", "new-free"]})
    assert again[0].add == ()
    assert again[0].missing == ()


# --- CLI `sync-free` -----------------------------------------------------


LISTING = [sys.executable, "-c", "print('alpha-free'); print('beta-free'); print('paid')"]


def _write_cli_config(tmp_path: Path, *, models: list[str]) -> Path:
    cfg = tmp_path / "switchboard.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "providers": [
                    {
                        "name": "fake-cli",
                        "kind": "exec",
                        "cost_tier": "free",
                        "command": ["echo", "{prompt}"],
                        "models_command": LISTING,
                        "models": [
                            {"name": m, "capabilities": ["text", "default"]} for m in models
                        ],
                    }
                ]
            }
        )
    )
    return cfg


def test_sync_free_dry_run_reports_without_writing(tmp_path: Path, capsys) -> None:
    cfg = _write_cli_config(tmp_path, models=["alpha-free", "gone-free"])
    before = cfg.read_text()
    assert main(["sync-free", "--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert out["providers"][0]["add"] == ["beta-free"]
    assert out["providers"][0]["missing"] == ["gone-free"]
    assert out["summary"]["add"] == 1
    assert cfg.read_text() == before


def test_sync_free_cli_ignore_merges_with_config(tmp_path: Path, capsys) -> None:
    cfg = _write_cli_config(tmp_path, models=["alpha-free"])
    doc = yaml.safe_load(cfg.read_text())
    doc["sync_ignore_models"] = ["alpha-free"]
    cfg.write_text(yaml.safe_dump(doc))
    assert main(["sync-free", "--config", str(cfg), "--ignore", "beta-*"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["providers"][0]["add"] == []
    assert out["providers"][0]["ignored"] == ["alpha-free", "beta-free"]


def test_sync_ignore_config_round_trips_yaml(tmp_path: Path) -> None:
    from switchboard.configfile import read_doc, write_doc

    cfg = _write_cli_config(tmp_path, models=["alpha-free"])
    doc = yaml.safe_load(cfg.read_text())
    doc["sync_ignore_models"] = ["*/toolcall*:free"]
    cfg.write_text(yaml.safe_dump(doc))
    loaded = read_doc(cfg)
    write_doc(cfg, loaded)
    assert read_doc(cfg)["sync_ignore_models"] == ["*/toolcall*:free"]


def test_sync_free_write_applies_plan(tmp_path: Path, capsys) -> None:
    cfg = _write_cli_config(tmp_path, models=["alpha-free", "gone-free"])
    argv = ["sync-free", "--config", str(cfg), "--write", "--disable-missing"]
    assert main(argv) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["summary"]["added"] == 1
    assert out["summary"]["disabled"] == 1

    doc = yaml.safe_load(cfg.read_text())
    models = {m["name"]: m for m in doc["providers"][0]["models"]}
    assert models["beta-free"]["cost_tier"] == "free"
    assert models["gone-free"]["enabled"] is False
    # The written config still loads under the provider schema.
    assert len(parse_providers(doc)[0].models) == 3


def test_sync_free_all_treats_every_listed_model_as_free(tmp_path: Path, capsys) -> None:
    cfg = _write_cli_config(tmp_path, models=["alpha-free"])
    doc = yaml.safe_load(cfg.read_text())
    doc["providers"][0]["models_command"] = [sys.executable, "-c", "print('plain-model')"]
    cfg.write_text(yaml.safe_dump(doc))
    assert main(["sync-free", "--config", str(cfg), "--all"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["providers"][0]["add"] == ["plain-model"]


def test_sync_free_unknown_provider_is_an_error(tmp_path: Path) -> None:
    cfg = _write_cli_config(tmp_path, models=["alpha-free"])
    assert main(["sync-free", "--config", str(cfg), "--provider", "nope"]) == 2


def test_sync_free_reports_a_failing_models_command(tmp_path: Path, capsys) -> None:
    cfg = _write_cli_config(tmp_path, models=["alpha-free"])
    doc = yaml.safe_load(cfg.read_text())
    doc["providers"][0]["models_command"] = [sys.executable, "-c", "import sys; sys.exit(3)"]
    cfg.write_text(yaml.safe_dump(doc))
    assert main(["sync-free", "--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["providers"] == []
    assert "exited 3" in out["errors"]["fake-cli"]


# --- `add --models-command` ----------------------------------------------


def test_add_models_command_only_for_exec(tmp_path: Path) -> None:
    cfg = tmp_path / "switchboard.yaml"
    cfg.write_text("providers: []\n")
    http_argv = [
        "add",
        "demo",
        "--base-url",
        "https://api.example.com/v1",
        "--models",
        "m,text",
        "--models-command",
        "demo models",
        "--config",
        str(cfg),
    ]
    assert main(http_argv) == 2

    exec_argv = [
        "add",
        "cli",
        "--kind",
        "exec",
        "--command",
        "echo {prompt}",
        "--models-command",
        "kilo models",
        "--models",
        "m,text",
        "--config",
        str(cfg),
    ]
    assert main(exec_argv) == 0
    doc = yaml.safe_load(cfg.read_text())
    assert doc["providers"][0]["models_command"] == ["kilo", "models"]
