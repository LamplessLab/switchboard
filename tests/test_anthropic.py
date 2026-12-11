"""PLAN 8.1 — Anthropic Messages surface tests.

Table-driven, deterministic: the upstream HTTP call is injected and the clock is
a literal, so there is no network and no sleep. Covers the pure translation
functions and the HTTP behaviour (auth, capability routing, fail-closed cost
gate, no upstream call on rejection, no secret leakage).
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

import pytest

from switchboard.anthropic import (
    AnthropicConfig,
    make_anthropic_server,
    translate_error,
    translate_request,
    translate_response,
)
from switchboard.prices import Price
from switchboard.providers import Model, Provider

TOKEN = "sk-anthropic-token-123"
NEAR_MISS = "sk-anthropic-token-12"

SHEET = {
    "cheap-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
}

PROVIDERS = [
    Provider(
        name="bravo",
        kind="remote",
        base_url="https://bravo.example/v1",
        models=(Model("cheap-model", frozenset({"text", "fast", "vision"})),),
        cost_tier="free",
        key_env="BRAVO_KEY",
    ),
]


@dataclass
class Call:
    url: str
    headers: dict[str, str]
    body: dict[str, Any]
    timeout: float


class FakeTransport:
    def __init__(self, responses: list[tuple[int, dict[str, Any]]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[Call] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(Call(url=url, headers=dict(headers), body=dict(body), timeout=timeout))
        if not self.responses:
            raise AssertionError("unexpected upstream call")
        return self.responses.pop(0)


def _start_server(env: dict[str, str] | None, transport: FakeTransport):
    config = AnthropicConfig(
        providers=PROVIDERS,
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env=env if env is not None else {"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": "sk-bravo"},
        timeout_s=10.0,
    )
    server = make_anthropic_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def _request(
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
    auth: str | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if auth is not None:
        headers["Authorization"] = auth
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read().decode())
        exc.close()
        return exc.code, body


# ---------------------------------------------------------------------------
# Pure translation: request
# ---------------------------------------------------------------------------

_REQUEST_CASES = [
    (
        "plain string prompt",
        {"model": "cheap-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5},
        {
            "model": "cheap-model",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 5,
            "stream": False,
            "x_switchboard_class": "text",
        },
    ),
    (
        "image block routes to vision",
        {
            "model": "cheap-model",
            "max_tokens": 5,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe"},
                        {"type": "image", "source": {"data": "x"}},
                    ],
                }
            ],
        },
        {
            "model": "cheap-model",
            "messages": [{"role": "user", "content": "describe"}],
            "max_tokens": 5,
            "stream": False,
            "x_switchboard_class": "vision",
        },
    ),
    (
        "system string prepended",
        {
            "model": "cheap-model",
            "system": "be terse",
            "max_tokens": 5,
            "messages": [{"role": "user", "content": "hi"}],
        },
        {
            "model": "cheap-model",
            "messages": [
                {"role": "system", "content": "be terse"},
                {"role": "user", "content": "hi"},
            ],
            "max_tokens": 5,
            "stream": False,
            "x_switchboard_class": "text",
        },
    ),
    (
        "auto model omitted",
        {"model": "auto", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]},
        {
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 5,
            "stream": False,
            "x_switchboard_class": "text",
        },
    ),
]


@pytest.mark.parametrize("label,body,expected", _REQUEST_CASES)
def test_translate_request(label: str, body: dict[str, Any], expected: dict[str, Any]) -> None:
    assert translate_request(body) == expected, label


_BAD_REQUEST_CASES = [
    ("model empty", {"model": "  ", "messages": []}),
    ("max_tokens negative", {"max_tokens": -1, "messages": []}),
    ("max_tokens not number", {"max_tokens": "5", "messages": []}),
    ("messages not list", {"messages": {"role": "user"}}),
]


@pytest.mark.parametrize("label,body", _BAD_REQUEST_CASES)
def test_translate_request_rejects(label: str, body: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        translate_request(body)


# ---------------------------------------------------------------------------
# Pure translation: response
# ---------------------------------------------------------------------------

_RESPONSE_CASES = [
    (
        "standard reply",
        {
            "id": "m1",
            "choices": [
                {"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        },
        "cheap-model",
        {
            "id": "m1",
            "type": "message",
            "role": "assistant",
            "model": "cheap-model",
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 3, "output_tokens": 2},
        },
    ),
    (
        "length finish maps to max_tokens",
        {"choices": [{"message": {"content": "cut"}, "finish_reason": "length"}]},
        "cheap-model",
        {
            "id": "msg_switchboard",
            "type": "message",
            "role": "assistant",
            "model": "cheap-model",
            "content": [{"type": "text", "text": "cut"}],
            "stop_reason": "max_tokens",
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    ),
    (
        "empty choices yields empty content",
        {"choices": []},
        "cheap-model",
        {
            "id": "msg_switchboard",
            "type": "message",
            "role": "assistant",
            "model": "cheap-model",
            "content": [{"type": "text", "text": ""}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    ),
]


@pytest.mark.parametrize("label,payload,model,expected", _RESPONSE_CASES)
def test_translate_response(
    label: str, payload: dict[str, Any], model: str, expected: dict[str, Any]
) -> None:
    assert translate_response(payload, model) == expected, label


def test_translate_error_shape() -> None:
    err = translate_error("boom", "api_error", 500)
    assert err["type"] == "error"
    assert err["error"]["type"] == "api_error"
    assert err["error"]["status"] == 500


# ---------------------------------------------------------------------------
# HTTP behaviour
# ---------------------------------------------------------------------------

_BAD_AUTH_CASES = [
    ("missing header", None),
    ("wrong scheme", "Basic " + TOKEN),
    ("empty token", "Bearer "),
    ("wrong token", "Bearer sk-wrong"),
    ("near-miss token", "Bearer " + NEAR_MISS),
]


def test_bad_auth_rejected() -> None:
    for label, auth in _BAD_AUTH_CASES:
        transport = FakeTransport()
        server, base = _start_server(None, transport)
        try:
            status, payload = _request(
                "POST",
                f"{base}/v1/messages",
                {"model": "cheap-model", "messages": [{"role": "user", "content": "hi"}]},
                auth=auth,
            )
            assert status == 401, f"{label}: {status}"
            assert payload["type"] == "error"
            assert transport.calls == [], f"{label}: upstream must not be called"
        finally:
            server.shutdown()
            server.server_close()


def test_valid_token_routes_and_translates() -> None:
    transport = FakeTransport(
        [
            (
                200,
                {
                    "id": "m1",
                    "choices": [
                        {"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
                    ],
                },
            )
        ]
    )
    server, base = _start_server(None, transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/messages",
            {
                "model": "cheap-model",
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 5,
            },
            auth="Bearer " + TOKEN,
        )
        assert status == 200
        assert payload["type"] == "message"
        assert payload["content"][0]["text"] == "hi"
        assert payload["stop_reason"] == "end_turn"
        assert len(transport.calls) == 1
        # upstream received the OpenAI-shaped forward, not the Anthropic shape
        assert transport.calls[0].body["messages"] == [{"role": "user", "content": "hello"}]
    finally:
        server.shutdown()
        server.server_close()


def test_empty_env_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWITCHBOARD_AUTH_TOKEN", raising=False)
    for env in ({"SWITCHBOARD_AUTH_TOKEN": "", "BRAVO_KEY": "sk-bravo"}, {"BRAVO_KEY": "sk-bravo"}):
        transport = FakeTransport()
        server, base = _start_server(env, transport)
        try:
            status, _payload = _request(
                "POST",
                f"{base}/v1/messages",
                {"model": "cheap-model", "messages": [{"role": "user", "content": "hi"}]},
                auth="Bearer " + TOKEN,
            )
            assert status == 401
            assert transport.calls == []
        finally:
            server.shutdown()
            server.server_close()


def test_over_ceiling_fails_closed_before_upstream() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    server.proxy_config.ceiling_usd = 0.0  # any positive projection is over
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/messages",
            {
                "model": "cheap-model",
                "messages": [{"role": "user", "content": "hello"}],
                "max_tokens": 5,
            },
            auth="Bearer " + TOKEN,
        )
        assert status == 429
        assert payload["type"] == "error"
        assert transport.calls == [], "cost gate must reject before any upstream call"
    finally:
        server.shutdown()
        server.server_close()


def test_unknown_model_is_unroutable_before_upstream() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    try:
        status, _ = _request(
            "POST",
            f"{base}/v1/messages",
            {"model": "does-not-exist", "messages": [{"role": "user", "content": "hi"}]},
            auth="Bearer " + TOKEN,
        )
        assert status == 503
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_no_secret_leakage_in_error_response() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    try:
        for auth in (None, "Basic " + TOKEN, "Bearer " + NEAR_MISS, "Bearer sk-wrong"):
            status, payload = _request(
                "POST",
                f"{base}/v1/messages",
                {"model": "cheap-model", "messages": [{"role": "user", "content": "hi"}]},
                auth=auth,
            )
            assert status == 401
            body = json.dumps(payload)
            assert TOKEN not in body
            assert NEAR_MISS not in body
            assert "sk-" not in body
    finally:
        server.shutdown()
        server.server_close()
