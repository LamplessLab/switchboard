"""PLAN 4.2 — public health metadata without credential disclosure."""

from __future__ import annotations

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
            "spend_caps": {"ceiling_usd": 10.0, "window_s": 3600.0},
            "breakers": {},
            "latency_ms": {},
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
    finally:
        server.shutdown()
        server.server_close()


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
