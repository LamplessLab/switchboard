"""Hosted-pool prober — config parsing (table-driven)."""

from __future__ import annotations

import urllib.error

import pytest

from scripts.probe_models import ModelRef, key_from_dotenv, load_pool, ping


def test_load_pool_every_configured_model(tmp_path) -> None:
    config = tmp_path / "lampless.yaml"
    config.write_text(
        "providers:\n"
        "  - name: siliconflow\n"
        "    kind: remote\n"
        "    models:\n"
        "      - name: XingChenAGI/Xing4.1-Preview\n"
        "        enabled: false\n"
        "      - name: deepseek-ai/DeepSeek-V4.1-Flash\n"
        "  - name: nvidia-nim\n"
        "    kind: remote\n"
        "    models:\n"
        "      - name: mistralai/mistral-large-4-1t-a52b\n",
        encoding="utf-8",
    )
    pool = load_pool(config)
    assert pool == [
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
    headers = []

    def urlopen(request, timeout):
        nonlocal calls
        calls += 1
        headers.append(request.get_header("X-switchboard-no-breaker"))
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
    assert headers == ["1", "1"]


def test_ping_retries_timeout_once_with_60_seconds(monkeypatch) -> None:
    import contextlib

    import scripts.probe_models as probe_models

    calls = []

    def urlopen(_request, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise TimeoutError("cold start")
        return contextlib.nullcontext(
            type("Response", (), {"read": lambda self: b'{"model":"m"}'})()
        )

    monkeypatch.setattr(probe_models.urllib.request, "urlopen", urlopen)
    ok, _latency, detail = ping("https://router", "key", ModelRef("p", "m"), 45)
    assert ok and detail == ""
    assert calls == [45, 60.0]


@pytest.mark.parametrize(
    ("response_body", "expected_ok", "expected_detail"),
    [
        (b'{"model":"m"}', True, ""),
        (b'{"model":"served-model"}', False, "substituted:served-model"),
        (b'{"choices":[]}', True, ""),
    ],
)
def test_ping_detects_failover_substitution(
    monkeypatch, response_body: bytes, expected_ok: bool, expected_detail: str
) -> None:
    import contextlib

    import scripts.probe_models as probe_models

    response = type("Response", (), {"read": lambda self: response_body})()
    monkeypatch.setattr(
        probe_models.urllib.request,
        "urlopen",
        lambda _request, timeout: contextlib.nullcontext(response),
    )
    ok, _latency, detail = ping("https://router", "key", ModelRef("p", "m"))
    assert ok is expected_ok
    assert detail == expected_detail


def test_main_bounds_concurrency_and_writes_json(tmp_path, monkeypatch, capsys) -> None:
    import json
    import threading
    import time

    import scripts.probe_models as probe_models

    config = tmp_path / "models.yaml"
    config.write_text(
        "providers:\n  - name: p\n    models:\n"
        + "".join(f"      - name: m{i}\n" for i in range(8)),
        encoding="utf-8",
    )
    report_path = tmp_path / "report.json"
    lock = threading.Lock()
    active = peak = 0

    def fake_ping(_base_url, _key, ref, _timeout):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.01)
        with lock:
            active -= 1
        return ref.model != "m3", 0.25, "failed" if ref.model == "m3" else ""

    monkeypatch.setattr(probe_models, "ping", fake_ping)
    monkeypatch.setattr(probe_models, "health_preflight", lambda *_args: ({}, [], {}))
    monkeypatch.setenv("SWITCHBOARD_API_KEY", "key")
    code = probe_models.main(
        ["--config", str(config), "--concurrency", "3", "--json", str(report_path)]
    )

    assert peak <= 3
    assert code == 1
    assert "summary: 7 native ok, 0 substituted, 1 ERR" in capsys.readouterr().out
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert len(report) == 8
    assert report[3] == {
        "model": "m3",
        "chosen_model": "m3",
        "provider": "p",
        "ok": False,
        "status": "error",
        "latency_s": 0.25,
        "detail": "failed",
    }


def test_main_reports_effective_model_diversity(tmp_path, monkeypatch, capsys) -> None:
    import scripts.probe_models as probe_models

    config = tmp_path / "models.yaml"
    config.write_text(
        "providers:\n  - name: p\n    models:\n"
        + "".join(f"      - name: m{i}\n" for i in range(10)),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        probe_models,
        "ping",
        lambda _base, _key, ref, _timeout: (
            True,
            0.1,
            "substituted:shared" if ref.model != "m0" else "",
        ),
    )
    monkeypatch.setattr(probe_models, "health_preflight", lambda *_args: ({}, [], {}))
    monkeypatch.setenv("SWITCHBOARD_API_KEY", "key")

    assert probe_models.main(["--config", str(config), "--concurrency", "1"]) == 0
    output = capsys.readouterr().out
    assert "diversity: 2 effective model(s) across 10 probed models: m0, shared" in output
    assert "diversity: only 2 effective model(s) serving 10 probed models (m0, shared)" in output


def test_main_success_exit_code_with_serial_mode(tmp_path, monkeypatch) -> None:
    import scripts.probe_models as probe_models

    config = tmp_path / "models.yaml"
    config.write_text("providers:\n  - name: p\n    models:\n      - name: m\n", encoding="utf-8")
    monkeypatch.setattr(probe_models, "ping", lambda *_args: (True, 0.1, ""))
    monkeypatch.setattr(probe_models, "health_preflight", lambda *_args: ({}, [], {}))
    monkeypatch.setenv("SWITCHBOARD_API_KEY", "key")
    assert probe_models.main(["--config", str(config), "--concurrency", "1"]) == 0


def test_summary_counts_substitution_separately_and_threshold_controls_exit() -> None:
    import scripts.probe_models as probe_models

    results = [
        {"status": "ok"},
        {"status": "substituted"},
        {"status": "error"},
    ]
    counts = probe_models.summarize_results(results)
    assert counts == {"native": 1, "substituted": 1, "errors": 1}
    assert not probe_models.run_is_unhealthy(counts, 10)
    assert probe_models.run_is_unhealthy({"native": 0, "substituted": 0, "errors": 10}, 10)
    assert probe_models.run_is_unhealthy({"native": 8, "substituted": 0, "errors": 2}, 10)


def test_health_preflight_parses_lanes_and_provider_failures(monkeypatch) -> None:
    import json

    import scripts.probe_models as probe_models

    payload = {
        "breakers": {"cmdc": "closed"},
        "lanes": [
            {
                "name": "cmdc",
                "state": "out_of_credits",
                "healthy_models": 0,
                "total_models": 8,
                "retry_in_s": 0,
            }
        ],
        "provider_failures": {"cmdc": {"classification": "out_of_credits"}},
    }
    response = type(
        "Response",
        (),
        {
            "__enter__": lambda self: self,
            "__exit__": lambda *args: None,
            "read": lambda self: json.dumps(payload).encode(),
        },
    )()
    monkeypatch.setattr(probe_models.urllib.request, "urlopen", lambda *_args, **_kwargs: response)
    states, lanes, failures = probe_models.health_preflight("https://router", "key")
    assert states == {"cmdc": "closed"}
    assert lanes == [
        {
            "name": "cmdc",
            "state": "out_of_credits",
            "healthy_models": 0,
            "total_models": 8,
            "retry_in_s": 0,
        }
    ]
    assert failures["cmdc"]["classification"] == "out_of_credits"


def test_unhealthy_lane_note_requires_one_non_ok_error_lane() -> None:
    import scripts.probe_models as probe_models

    lanes = [{"name": "cmdc", "state": "needs_auth"}]
    results = [{"provider": "cmdc", "status": "error"}, {"provider": "cmdc", "status": "error"}]
    assert probe_models.unhealthy_lane_note(results, lanes) == "needs_auth"
    assert (
        probe_models.unhealthy_lane_note(
            [*results, {"provider": "other", "status": "error"}], lanes
        )
        is None
    )
    assert probe_models.unhealthy_lane_note([{"provider": "cmdc", "status": "ok"}], lanes) is None
