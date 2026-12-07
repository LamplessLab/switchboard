from __future__ import annotations

from pathlib import Path

import switchboard
from switchboard.cli import build_parser, main


def test_version_is_set():
    assert switchboard.__version__


def test_cli_parses_probe():
    args = build_parser().parse_args(["probe", "--out", "x.json"])
    assert args.cmd == "probe"
    assert args.out == "x.json"


def test_cli_serve_missing_config_fails() -> None:
    # serve with a nonexistent config path must exit non-zero (not hang)
    assert main(["serve", "--config", "/nonexistent/switchboard.yaml"]) != 0


def test_cli_no_command_prints_help(capsys):
    assert main([]) == 0
    assert "adaptive LLM switchboard" in capsys.readouterr().out


def _write_pool_config(tmp_path: Path) -> Path:
    import yaml

    path = tmp_path / "switchboard.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "providers": [
                    {
                        "name": "local",
                        "kind": "local",
                        "base_url": "http://localhost:11434/v1",
                        "cost_tier": "free",
                        "models": [{"name": "model-a", "capabilities": ["text"]}],
                    }
                ]
            }
        )
    )
    return path


def test_cli_context_sets_and_clears(tmp_path, capsys) -> None:
    import json

    import yaml

    path = _write_pool_config(tmp_path)
    argv = ["context", "model-a", "--provider", "local", "--config", str(path)]

    assert main([*argv, "131072"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": True,
        "action": "context",
        "provider": "local",
        "model": "model-a",
        "context_window": 131072,
    }
    model = yaml.safe_load(path.read_text())["providers"][0]["models"][0]
    assert model["context_window"] == 131072

    assert main([*argv, "auto"]) == 0
    model = yaml.safe_load(path.read_text())["providers"][0]["models"][0]
    assert model.get("context_window") is None


def test_cli_context_rejects_bad_tokens(tmp_path, capsys) -> None:
    path = _write_pool_config(tmp_path)
    argv = ["context", "model-a", "--provider", "local", "--config", str(path)]
    for bad in ("abc", "0", "-5"):
        assert main([*argv, bad]) == 2
        assert "positive integer or 'auto'" in capsys.readouterr().err
