"""PLAN 4.2 — public health metadata without credential disclosure."""

from __future__ import annotations

from switchboard.providers import Model, Provider
from switchboard.server import _health_lanes
from tests.test_server_proxy import FakeTransport, _request, _start_server


def test_health_reports_configured_pool_and_caps() -> None:
    server, base = _start_server(transport=FakeTransport())
    try:
        status, payload = _request("GET", f"{base}/health")
        assert status == 200
        assert payload == {
            "status": "ok",
            "upstreams": [
                {
                    "name": "bravo",
                    "kind": "remote",
                    "base_url": "https://bravo.example/v1",
                    "model_count": 1,
                },
                {
                    "name": "alpha",
                    "kind": "remote",
                    "base_url": "https://alpha.example/v1",
                    "model_count": 1,
                },
            ],
            "auth_mode": "bearer",
            "pool_context": {"window": None, "declared": 0, "models": 2},
            "spend_caps": {"ceiling_usd": 10.0, "window_s": 3600.0},
            "breakers": {},
            "provider_failures": {},
            "latency_ms": {},
            "models": [
                {
                    "model": "cheap-model",
                    "provider": "bravo",
                    "requests": 0,
                    "success_rate": 0.0,
                    "health": "unknown",
                    "latency_ms": {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0},
                },
                {
                    "model": "pricey-model",
                    "provider": "alpha",
                    "requests": 0,
                    "success_rate": 0.0,
                    "health": "unknown",
                    "latency_ms": {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0},
                },
            ],
            "lanes": [
                {
                    "name": "bravo",
                    "state": "ok",
                    "retry_in_s": 0,
                    "healthy_models": 0,
                    "total_models": 1,
                },
                {
                    "name": "alpha",
                    "state": "ok",
                    "retry_in_s": 0,
                    "healthy_models": 0,
                    "total_models": 1,
                },
            ],
        }
    finally:
        server.shutdown()
        server.server_close()


def test_health_reports_tripped_breaker() -> None:
    # A provider that fails repeatedly must show mode "open" in /health so
    # uptime monitors can see which upstream is failing fast without
    # waiting for a client-visible error.
    transport = FakeTransport(
        [(502, {"error": {"message": "bad gateway", "type": "upstream_error"}})] * 12
    )
    server, base = _start_server(transport=transport)
    try:
        # Each request failovers alpha once (rules rank the cheaper bravo
        # first); three failures trip the breaker (default threshold 3).
        for _ in range(4):
            status, _payload = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "pricey-model", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert status >= 400
        status, payload = _request("GET", f"{base}/health")
        assert status == 200
        assert payload["breakers"]["alpha"] == "open"
        alpha = next(lane for lane in payload["lanes"] if lane["name"] == "alpha")
        assert alpha["state"] == "open_breaker"
    finally:
        server.shutdown()
        server.server_close()


def test_health_lane_reports_model_quarantine_ttl_and_counts() -> None:
    provider = Provider(
        "alpha",
        "remote",
        "https://alpha.example/v1",
        (Model("m1", frozenset({"text"})), Model("m2", frozenset({"text"}))),
        "free",
    )
    lanes = _health_lanes(
        [provider],
        [
            {"provider": "alpha", "model": "m1", "health": "healthy"},
            {"provider": "alpha", "model": "m2", "health": "unknown"},
        ],
        {"alpha/m2": {"classification": "out_of_credits", "timestamp": 90.0, "age_ms": 2500.0}},
        {},
        20.0,
    )
    assert lanes == [
        {
            "name": "alpha",
            "state": "quarantined",
            "retry_in_s": 17,
            "healthy_models": 1,
            "total_models": 2,
        }
    ]


def test_health_never_returns_credentials_or_key_names() -> None:
    server, base = _start_server(
        transport=FakeTransport(),
        env={
            "SWITCHBOARD_AUTH_TOKEN": "health-secret-token",
            "BRAVO_KEY": "bravo-secret-key",
            "ALPHA_KEY": "alpha-secret-key",
        },
    )
    try:
        status, _payload = _request("GET", f"{base}/health")
        assert status == 200
        # Inspect raw bytes as well as parsed JSON: no credential values or key
        # environment variable names may appear anywhere in the response body.
        import urllib.request

        request = urllib.request.Request(f"{base}/health")  # noqa: S310
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            raw = response.read().decode()
        for secret in (
            "health-secret-token",
            "bravo-secret-key",
            "alpha-secret-key",
            "SWITCHBOARD_AUTH_TOKEN",
            "BRAVO_KEY",
            "ALPHA_KEY",
        ):
            assert secret not in raw
    finally:
        server.shutdown()
        server.server_close()


def test_health_reports_pool_without_resolved_keys() -> None:
    server, base = _start_server(transport=FakeTransport(), env={})
    try:
        status, payload = _request("GET", f"{base}/health")
        assert status == 200
        assert payload["status"] == "ok"
        assert len(payload["upstreams"]) == 2
    finally:
        server.shutdown()
        server.server_close()


def _write_log(path, records):
    import json

    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


def test_health_models_section_reflects_server_log(tmp_path, monkeypatch):
    # Per-model health + latency percentiles are computed over the persistent
    # request log, not just the in-memory window, so they survive restarts.
    log_path = tmp_path / "server.log"
    _write_log(
        log_path,
        [
            # cheap-model: two ok, one error -> degraded, p50/p95 from latencies.
            {
                "ts": 1000.0,
                "klass": "fast",
                "chosen_model": "cheap-model",
                "latency_ms": 100.0,
                "outcome": "ok",
                "spend_usd": 0.0,
            },
            {
                "ts": 1001.0,
                "klass": "fast",
                "chosen_model": "cheap-model",
                "latency_ms": 300.0,
                "outcome": "ok",
                "spend_usd": 0.0,
            },
            {
                "ts": 1002.0,
                "klass": "fast",
                "chosen_model": "cheap-model",
                "latency_ms": 500.0,
                "outcome": "error",
                "spend_usd": 0.0,
            },
            # pricey-model: one ok -> healthy.
            {
                "ts": 1003.0,
                "klass": "text",
                "chosen_model": "pricey-model",
                "latency_ms": 900.0,
                "outcome": "ok",
                "spend_usd": 0.0,
            },
        ],
    )
    monkeypatch.setenv("SWITCHBOARD_LOG_FILE", str(log_path))
    server, base = _start_server(transport=FakeTransport())
    try:
        status, payload = _request("GET", f"{base}/health")
        assert status == 200
        models = {entry["model"]: entry for entry in payload["models"]}

        cheap = models["cheap-model"]
        assert cheap["provider"] == "bravo"
        assert cheap["requests"] == 3
        assert cheap["health"] == "degraded"
        assert cheap["success_rate"] == 2 / 3
        assert cheap["latency_ms"]["n"] == 3
        assert cheap["latency_ms"]["p50"] == 300.0
        assert cheap["latency_ms"]["p95"] == 480.0

        pricey = models["pricey-model"]
        assert pricey["provider"] == "alpha"
        assert pricey["requests"] == 1
        assert pricey["health"] == "healthy"
        assert pricey["success_rate"] == 1.0
        assert pricey["latency_ms"] == {"p50": 900.0, "p95": 900.0, "p99": 900.0, "n": 1}
    finally:
        server.shutdown()
        server.server_close()


def test_health_models_section_never_leaks_credentials(tmp_path, monkeypatch):
    # The models section is derived from routing facts only; no credential
    # values or key env names may appear even with a populated log.
    log_path = tmp_path / "server.log"
    _write_log(
        log_path,
        [
            {
                "ts": 1000.0,
                "klass": "fast",
                "chosen_model": "cheap-model",
                "latency_ms": 120.0,
                "outcome": "ok",
                "spend_usd": 0.0,
            }
        ],
    )
    monkeypatch.setenv("SWITCHBOARD_LOG_FILE", str(log_path))
    server, base = _start_server(
        transport=FakeTransport(),
        env={
            "SWITCHBOARD_AUTH_TOKEN": "health-secret-token",
            "BRAVO_KEY": "bravo-secret-key",
            "ALPHA_KEY": "alpha-secret-key",
        },
    )
    try:
        import urllib.request

        request = urllib.request.Request(f"{base}/health")  # noqa: S310
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            raw = response.read().decode()
        for secret in (
            "health-secret-token",
            "bravo-secret-key",
            "alpha-secret-key",
            "SWITCHBOARD_AUTH_TOKEN",
            "BRAVO_KEY",
            "ALPHA_KEY",
        ):
            assert secret not in raw
    finally:
        server.shutdown()
        server.server_close()
