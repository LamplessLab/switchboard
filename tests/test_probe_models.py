"""Hosted-pool prober — config parsing (table-driven)."""

from __future__ import annotations

import pytest
import urllib.error

from scripts.probe_models import ModelRef, key_from_dotenv, load_pool, ping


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


def test_ping_retries_breaker_routing_503(monkeypatch) -> None:
    import scripts.probe_models as probe_models

    calls = 0

    def urlopen(_request, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.HTTPError(
                "https://router/v1/chat/completions",
                503,
                "breaker open",
                {},
                __import__("io").BytesIO(b'{"error":{"type":"routing_error"}}'),
            )
        return __import__("contextlib").nullcontext(
            type("Response", (), {"read": lambda self: b"{}"})()
        )

    monkeypatch.setattr(probe_models.urllib.request, "urlopen", urlopen)
    ok, _latency, detail = ping("https://router", "key", ModelRef("p", "m"))
    assert ok
    assert detail == ""
    assert calls == 2
