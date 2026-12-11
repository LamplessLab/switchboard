"""Hermetic regression coverage for model quarantine and breaker routing."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml

from switchboard.availability import BreakerState
from switchboard.prices import Price
from switchboard.providers import Model, Provider
from switchboard.server import ProxyConfig, _select_candidate, make_server

TOKEN = "quarantine-test-token"
ENV = {"SWITCHBOARD_AUTH_TOKEN": TOKEN}
PRICE = Price(0.1, 0.4, "published", "https://example/pricing", "2026-12-06")
MESSAGES = [{"role": "user", "content": "hello"}]


class FakeTransport:
    def __init__(self, responses: list[tuple[int, dict[str, Any]]]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(dict(body))
        if not self.responses:
            raise AssertionError("unexpected upstream call")
        return self.responses.pop(0)


def _request(
    method: str, url: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(  # noqa: S310
        url,
        data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:  # noqa: S310
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        body = json.loads(error.read().decode())
        error.close()
        return error.code, body


def _serve(config: ProxyConfig, transport: FakeTransport) -> tuple[Any, str]:
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_404_quarantines_model_skips_routing_and_keeps_provider_visible(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("SWITCHBOARD_AUTH_TOKEN", TOKEN)
    config_path = tmp_path / "switchboard.yaml"
    raw_provider = {
        "name": "upstream",
        "kind": "remote",
        "base_url": "https://upstream.example/v1",
        "cost_tier": "free",
        "models": [
            {"name": "dead-model", "capabilities": ["text"]},
            {"name": "healthy-model", "capabilities": ["text"]},
        ],
    }
    config_path.write_text(
        yaml.safe_dump(
            {
                "providers": [raw_provider],
                "auth": {"mode": "single"},
                "spend_caps": {"ceiling_usd": 10, "window_s": 3600},
            }
        )
    )
    provider = Provider(
        name="upstream",
        kind="remote",
        base_url="https://upstream.example/v1",
        models=(
            Model("dead-model", frozenset({"text"})),
            Model("healthy-model", frozenset({"text"})),
        ),
        cost_tier="free",
    )
    transport = FakeTransport(
        [
            (404, {"error": {"message": "model not found"}}),
            (200, {"id": "ok", "choices": [{"message": {"content": "healthy"}}]}),
            (200, {"id": "ok", "choices": [{"message": {"content": "healthy"}}]}),
        ]
    )
    config = ProxyConfig(
        providers=[provider],
        sheet={"dead-model": PRICE, "healthy-model": PRICE},
        ceiling_usd=10,
        now=lambda: 1000.0,
        env=ENV,
        free_epsilon=0.0,
        config_path=str(config_path),
    )
    server, base = _serve(config, transport)
    try:
        status, payload = _request(
            "POST", f"{base}/v1/chat/completions", {"model": "auto", "messages": MESSAGES}
        )
        assert status == 200
        assert payload["model"] == "healthy-model"
        assert [call["model"] for call in transport.calls] == ["dead-model", "healthy-model"]
        assert (
            next(
                m for m in server.proxy_config.providers[0].models if m.name == "dead-model"
            ).enabled
            is False
        )

        status, catalog = _request("GET", f"{base}/api/providers")
        assert status == 200
        upstream = next(p for p in catalog["providers"] if p["name"] == "upstream")
        assert next(m for m in upstream["models"] if m["name"] == "dead-model")["enabled"] is False

        status, payload = _request(
            "POST", f"{base}/v1/chat/completions", {"model": "auto", "messages": MESSAGES}
        )
        assert status == 200
        assert payload["model"] == "healthy-model"
        assert [call["model"] for call in transport.calls] == [
            "dead-model",
            "healthy-model",
            "healthy-model",
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_explicit_model_with_open_model_breaker_has_clear_error(monkeypatch: Any) -> None:
    import switchboard.server as server_module

    provider = Provider(
        name="upstream",
        kind="remote",
        base_url="https://upstream.example/v1",
        models=(
            Model("flaky-model", frozenset({"text"})),
            Model("healthy-model", frozenset({"text"})),
        ),
        cost_tier="free",
    )
    config = ProxyConfig(
        providers=[provider],
        sheet={"flaky-model": PRICE, "healthy-model": PRICE},
        now=lambda: 1000.0,
        env=ENV,
        breaker_states={"upstream/flaky-model": BreakerState("open", 2, 1000.0)},
    )
    monkeypatch.setattr(server_module, "_resolve_model_name", lambda _payload: "flaky-model")
    try:
        _select_candidate(config, {"messages": MESSAGES})
    except LookupError as error:
        assert "flaky-model" in str(error)
        assert "model breaker open" in str(error)
    else:
        raise AssertionError("explicit model with open breaker should be rejected")


def test_healthy_model_remains_enabled_and_routable() -> None:
    healthy = Model("healthy-model", frozenset({"text"}))
    provider = Provider(
        name="upstream",
        kind="remote",
        base_url="https://upstream.example/v1",
        models=(healthy,),
        cost_tier="free",
    )
    config = ProxyConfig(providers=[provider], sheet={"healthy-model": PRICE}, now=lambda: 1000.0)
    selected = _select_candidate(config, {"messages": MESSAGES})
    assert selected.model.name == "healthy-model"
    assert selected.model.enabled is True
