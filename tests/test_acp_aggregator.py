"""PLAN 8.1 — ACP / local-terminal aggregator tests.

Table-driven, deterministic: the upstream HTTP call is injected and the clock is
a literal, so there is no network and no sleep. Covers the pure translation
functions and the in-process router (auth, capability routing, fail-closed cost
gate, no upstream call on rejection, no secret leakage).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from switchboard.acp_aggregator import (
    SESSION_COMPLETED,
    SESSION_REJECTED,
    ACPConfig,
    ACPError,
    ACPRouter,
    translate_acp_error,
    translate_acp_request,
    translate_acp_response,
)
from switchboard.prices import Price
from switchboard.providers import Model, Provider

TOKEN = "sk-acp-token-123"
NEAR_MISS = "sk-acp-token-12"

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


def _config(env: dict[str, str] | None = None, **overrides: Any) -> ACPConfig:
    base: dict[str, Any] = {
        "providers": PROVIDERS,
        "sheet": SHEET,
        "ceiling_usd": 10.0,
        "window_s": 3600.0,
        "now": lambda: 1000.0,
        "env": env
        if env is not None
        else {"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": "sk-bravo"},
        "timeout_s": 10.0,
    }
    base.update(overrides)
    return ACPConfig(**base)


# ---------------------------------------------------------------------------
# Pure translation: request
# ---------------------------------------------------------------------------

_REQUEST_CASES = [
    (
        "string prompt",
        {"model": "cheap-model", "prompt": "hi", "max_tokens": 5},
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
            "prompt": [
                {"type": "text", "text": "describe"},
                {"type": "image", "source": {"data": "x"}},
            ],
            "max_tokens": 5,
        },
        {
            "messages": [{"role": "user", "content": "describe"}],
            "max_tokens": 5,
            "stream": False,
            "x_switchboard_class": "vision",
        },
    ),
    (
        "auto model omitted",
        {"model": "auto", "prompt": "hi", "max_tokens": 5},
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
    assert translate_acp_request(body) == expected, label


_BAD_REQUEST_CASES = [
    ("missing prompt", {"max_tokens": 5}),
    ("model empty", {"model": "  ", "prompt": "hi"}),
    ("max_tokens negative", {"prompt": "hi", "max_tokens": -1}),
    ("max_tokens not number", {"prompt": "hi", "max_tokens": "5"}),
]


@pytest.mark.parametrize("label,body", _BAD_REQUEST_CASES)
def test_translate_request_rejects(label: str, body: dict[str, Any]) -> None:
    with pytest.raises(ACPError):
        translate_acp_request(body)


# ---------------------------------------------------------------------------
# Pure translation: response
# ---------------------------------------------------------------------------

_RESPONSE_CASES = [
    (
        "standard reply",
        {
            "choices": [{"message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        },
        {
            "session_id": "s1",
            "status": SESSION_COMPLETED,
            "model": "cheap-model",
            "output": "hi",
            "usage": {"input_tokens": 3, "output_tokens": 2},
        },
    ),
    (
        "empty choices yields empty output",
        {"choices": []},
        {
            "session_id": "s1",
            "status": SESSION_COMPLETED,
            "model": "cheap-model",
            "output": "",
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    ),
]


@pytest.mark.parametrize("label,payload,expected", _RESPONSE_CASES)
def test_translate_response(label: str, payload: dict[str, Any], expected: dict[str, Any]) -> None:
    got = translate_acp_response(payload, "cheap-model", session_id="s1")
    assert got == expected, label


def test_translate_response_rejects_unknown_status() -> None:
    with pytest.raises(ACPError):
        translate_acp_response({}, "cheap-model", session_id="s1", status="bogus")


def test_translate_error_shape() -> None:
    env = translate_acp_error(ACPError("nope", code="unroutable"), session_id="s1")
    assert env["session_id"] == "s1"
    assert env["status"] == SESSION_REJECTED
    assert env["error"]["code"] == "unroutable"


# ---------------------------------------------------------------------------
# Router behaviour
# ---------------------------------------------------------------------------


def test_authorize_constant_time_check() -> None:
    router = ACPRouter(_config())
    assert router.authorize(TOKEN) is True
    assert router.authorize(NEAR_MISS) is False
    assert router.authorize(None) is False
    assert router.authorize("") is False


def test_route_success_envelope() -> None:
    transport = FakeTransport(
        [
            (
                200,
                {
                    "choices": [{"message": {"content": "hi"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )
        ]
    )
    router = ACPRouter(_config(), transport=transport)
    env = router.route({"model": "cheap-model", "prompt": "hello"}, session_id="s1")
    assert env["status"] == SESSION_COMPLETED
    assert env["output"] == "hi"
    assert len(transport.calls) == 1
    # upstream got the OpenAI-shaped forward
    assert transport.calls[0].body["messages"] == [{"role": "user", "content": "hello"}]


def test_route_rejects_bad_request_before_upstream() -> None:
    transport = FakeTransport()
    router = ACPRouter(_config(), transport=transport)
    env = router.route({"model": "cheap-model"}, session_id="s1")  # missing prompt
    assert env["status"] == SESSION_REJECTED
    assert transport.calls == []


def test_route_over_ceiling_fails_closed_before_upstream() -> None:
    transport = FakeTransport()
    router = ACPRouter(_config(ceiling_usd=0.0), transport=transport)
    env = router.route({"model": "cheap-model", "prompt": "hello"}, session_id="s1")
    assert env["status"] == SESSION_REJECTED
    assert env["error"]["code"] == "spend_ceiling_exceeded"
    assert transport.calls == []


def test_route_unknown_model_unroutable_before_upstream() -> None:
    transport = FakeTransport()
    router = ACPRouter(_config(), transport=transport)
    env = router.route({"model": "does-not-exist", "prompt": "hi"}, session_id="s1")
    assert env["status"] == SESSION_REJECTED
    assert env["error"]["code"] == "unroutable"
    assert transport.calls == []


def test_route_no_transport_is_rejected() -> None:
    router = ACPRouter(_config())
    env = router.route({"model": "cheap-model", "prompt": "hi"}, session_id="s1")
    assert env["status"] == SESSION_REJECTED
    assert env["error"]["code"] == "no_transport"


def test_route_transport_failure_is_fail_closed() -> None:
    def boom(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float):
        raise RuntimeError("network down")

    router = ACPRouter(_config(), transport=boom)
    env = router.route({"model": "cheap-model", "prompt": "hi"}, session_id="s1")
    assert env["status"] == SESSION_REJECTED
    assert env["error"]["code"] == "upstream_error"


def test_route_empty_env_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SWITCHBOARD_AUTH_TOKEN", raising=False)
    for env in ({"SWITCHBOARD_AUTH_TOKEN": "", "BRAVO_KEY": "sk-bravo"}, {"BRAVO_KEY": "sk-bravo"}):
        router = ACPRouter(_config(env=env))
        assert router.authorize(TOKEN) is False


def test_route_no_secret_leakage_in_rejection() -> None:
    router = ACPRouter(_config(env={"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": "sk-bravo"}))
    env = router.route({"model": "does-not-exist", "prompt": "hi"}, session_id="s1")
    body = repr(env)
    assert TOKEN not in body
    assert "sk-bravo" not in body
