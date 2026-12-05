"""Hosted-pool prober — config parsing (table-driven)."""

from __future__ import annotations

import pytest

from scripts.probe_models import ModelRef, key_from_dotenv, load_pool


def test_load_pool_every_configured_model(tmp_path) -> None:
    config = tmp_path / "lampless.yaml"
    config.write_text(
        "providers:\n"
        "  - name: siliconflow\n"
        "    kind: remote\n"
        "    models:\n"
        "      - name: XingChenAGI/Xing4.1-Preview\n"
        "      - name: deepseek-ai/DeepSeek-V4.1-Flash\n"
        "  - name: nvidia-nim\n"
        "    kind: remote\n"
        "    models:\n"
        "      - name: mistralai/mistral-large-4-1t-a52b\n",
        encoding="utf-8",
    )
    pool = load_pool(config)
    assert pool == [
        ModelRef("siliconflow", "XingChenAGI/Xing4.1-Preview"),
        ModelRef("siliconflow", "deepseek-ai/DeepSeek-V4.1-Flash"),
        ModelRef("nvidia-nim", "mistralai/mistral-large-4-1t-a52b"),
    ]


def test_load_pool_missing_config_fails_closed(tmp_path) -> None:
    with pytest.raises(SystemExit, match="config not found"):
        load_pool(tmp_path / "nope.yaml")


def test_load_pool_empty_config_fails_closed(tmp_path) -> None:
    config = tmp_path / "empty.yaml"
    config.write_text("providers: []\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="no models found"):
        load_pool(config)


def test_key_from_dotenv_reads_value(tmp_path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "OTHER=x\nSWITCHBOARD_API_KEY=secret-key-123\n# SWITCHBOARD_API_KEY=commented\n",
        encoding="utf-8",
    )
    assert key_from_dotenv(dotenv, "SWITCHBOARD_API_KEY") == "secret-key-123"


def test_key_from_dotenv_missing_key_fails_closed(tmp_path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text("OTHER=x\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="not found"):
        key_from_dotenv(dotenv, "SWITCHBOARD_API_KEY")
