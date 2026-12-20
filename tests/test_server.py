"""PLAN 2.2 — bearer-token auth (single user, constant-time compare).

Table-driven behaviour tests for the OpenAI-compatible proxy auth layer:

- missing header -> 401
- wrong scheme -> 401
- wrong token -> 401 (including a near-miss, length-1-off token)
- valid token -> 200 on both /v1/models and /v1/chat/completions
- empty/unset SWITCHBOARD_AUTH_TOKEN -> 401 (fail-closed, no open mode)
- no secret leakage in error responses

Deterministic, no live network: the upstream HTTP call is injected.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from switchboard.prices import Price
from switchboard.providers import Model, Provider
from switchboard.server import ProxyConfig, make_server

TOKEN = "sk-secret-token-123"
NEAR_MISS = "sk-secret-token-12"  # length-1-off

SHEET = {
    "cheap-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
}

PROVIDERS = [
    Provider(
        name="bravo",
        kind="remote",
        base_url="https://bravo.example/v1",
        models=(Model("cheap-model", frozenset({"text", "fast"})),),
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


def _start_server(env: dict[str, str] | None, transport: FakeTransport, **overrides):
    config = ProxyConfig(
        providers=PROVIDERS,
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env=env if env is not None else {"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": "sk-bravo"},
        timeout_s=10.0,
        **overrides,
    )
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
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
    except urllib.error.HTTPError as e:
        body = json.loads(e.read().decode())
        e.close()
        return e.code, body


def _assert_unauthorized(payload: dict[str, Any]) -> None:
    err = payload["error"]
    assert err["type"] == "invalid_request_error"
    assert err["code"] == "invalid_api_key"
    assert isinstance(err["message"], str) and err["message"]


# (label, auth header value) -> expected status on GET /v1/models
_BAD_AUTH_CASES = [
    ("missing header", None),
    ("wrong scheme (Basic)", "Basic " + TOKEN),
    ("wrong scheme (lowercase bearer)", "bearer " + TOKEN),
    ("empty token", "Bearer "),
    ("wrong token", "Bearer sk-wrong"),
    ("near-miss token (length-1-off)", "Bearer " + NEAR_MISS),
]


def test_bad_auth_rejected_on_models() -> None:
    for label, auth in _BAD_AUTH_CASES:
        transport = FakeTransport()
        server, base = _start_server(None, transport)
        try:
            status, payload = _request("GET", f"{base}/v1/models", auth=auth)
            assert status == 401, f"{label}: expected 401, got {status}"
            _assert_unauthorized(payload)
            assert transport.calls == [], f"{label}: upstream must not be called"
        finally:
            server.shutdown()
            server.server_close()


def test_bad_auth_rejected_on_chat_completions() -> None:
    for label, auth in _BAD_AUTH_CASES:
        transport = FakeTransport()
        server, base = _start_server(None, transport)
        try:
            status, payload = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "cheap-model", "messages": [{"role": "user", "content": "hi"}]},
                auth=auth,
            )
            assert status == 401, f"{label}: expected 401, got {status}"
            _assert_unauthorized(payload)
            assert transport.calls == [], f"{label}: upstream must not be called"
        finally:
            server.shutdown()
            server.server_close()


def test_valid_token_allowed_on_models() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    try:
        status, payload = _request("GET", f"{base}/v1/models", auth="Bearer " + TOKEN)
        assert status == 200
        assert payload["object"] == "list"
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_valid_token_allowed_on_chat_completions() -> None:
    transport = FakeTransport(
        [
            (
                200,
                {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hi"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        ]
    )
    server, base = _start_server(None, transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "cheap-model", "messages": [{"role": "user", "content": "hello"}]},
            auth="Bearer " + TOKEN,
        )
        assert status == 200
        assert payload["choices"][0]["message"]["content"] == "hi"
        assert len(transport.calls) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("klass, budget", [("text", 4.0), ("fast", 2.0)])
def test_capability_class_timeout_budget_is_forwarded(klass: str, budget: float) -> None:
    transport = FakeTransport([(200, {"choices": []})])
    server, base = _start_server(None, transport)
    server.proxy_config.timeout_budgets = {"text": 4.0, "fast": 2.0}
    try:
        body: dict[str, Any] = {
            "model": "cheap-model",
            "messages": [{"role": "user", "content": "hello"}],
        }
        if klass != "text":
            body["x_switchboard_class"] = klass
        status, _ = _request("POST", f"{base}/v1/chat/completions", body, auth="Bearer " + TOKEN)
        assert status == 200
        assert len(transport.calls) == 1
        assert transport.calls[0].timeout == budget
    finally:
        server.shutdown()
        server.server_close()


def test_open_provider_breaker_fails_closed() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    server.proxy_config.breaker_failure_threshold = 1
    try:
        for attempt, expected_status in enumerate((502, 503)):
            status, _ = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "cheap-model", "messages": [{"role": "user", "content": "hi"}]},
                auth="Bearer " + TOKEN,
            )
            assert status == expected_status, attempt
        # First attempt failed; the open breaker rejects the second before transport.
        assert len(transport.calls) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_empty_env_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    # ensure the process env cannot supply a token (hermetic)
    monkeypatch.delenv("SWITCHBOARD_AUTH_TOKEN", raising=False)
    for env in ({"SWITCHBOARD_AUTH_TOKEN": "", "BRAVO_KEY": "sk-bravo"}, {"BRAVO_KEY": "sk-bravo"}):
        transport = FakeTransport()
        server, base = _start_server(env, transport)
        try:
            # even a "correct-looking" token is rejected when none is configured
            status, payload = _request("GET", f"{base}/v1/models", auth="Bearer " + TOKEN)
            assert status == 401
            _assert_unauthorized(payload)
            assert transport.calls == []
        finally:
            server.shutdown()
            server.server_close()


def test_no_secret_leakage_in_error_response() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    try:
        for auth in (None, "Basic " + TOKEN, "Bearer " + NEAR_MISS, "Bearer sk-wrong"):
            status, payload = _request("GET", f"{base}/v1/models", auth=auth)
            assert status == 401
            body = json.dumps(payload)
            assert TOKEN not in body
            assert NEAR_MISS not in body
            # error body carries no credential material at all
            assert "sk-" not in body
    finally:
        server.shutdown()
        server.server_close()


def test_price_override_rejected_without_token() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/dashboard/prices",
            {"model": "cheap-model", "in": 1.0, "out": 4.0},
        )
        assert status == 401
        _assert_unauthorized(payload)
    finally:
        server.shutdown()
        server.server_close()


def test_price_override_writes_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from switchboard.price_overrides import load_overrides

    target = tmp_path / "price_overrides.json"
    monkeypatch.setenv("SWITCHBOARD_PRICE_OVERRIDES", str(target))
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/dashboard/prices",
            {"model": "cheap-model", "in": 1.0, "out": 4.0},
            auth="Bearer " + TOKEN,
        )
        assert status == 200, payload
        assert payload["ok"] is True
        assert load_overrides(target) == {"cheap-model": {"in": 1.0, "out": 4.0}}
        # invalid model name rejected
        status, payload = _request(
            "POST",
            f"{base}/dashboard/prices",
            {"model": "", "in": 1.0, "out": 4.0},
            auth="Bearer " + TOKEN,
        )
        assert status == 400
        assert payload["error"]["type"] == "invalid_request_error"
        # non-numeric price rejected
        status, payload = _request(
            "POST",
            f"{base}/dashboard/prices",
            {"model": "cheap-model", "in": "free", "out": 4.0},
            auth="Bearer " + TOKEN,
        )
        assert status == 400
    finally:
        server.shutdown()
        server.server_close()


def test_pricing_uses_user_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from switchboard.price_overrides import save_overrides
    from switchboard.server import _estimate_request_cost

    target = tmp_path / "price_overrides.json"
    save_overrides(target, "cheap-model", 1.0, 4.0)
    monkeypatch.setenv("SWITCHBOARD_PRICE_OVERRIDES", str(target))
    config = ProxyConfig(
        providers=PROVIDERS,
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": "sk-bravo"},
        timeout_s=10.0,
    )
    payload = {
        "model": "cheap-model",
        "messages": [{"role": "user", "content": "abcdefghij" * 100}],
        "max_tokens": 1000,
    }
    tokens_in, tokens_out, cost = _estimate_request_cost(config, payload, "cheap-model")
    assert cost == pytest.approx(tokens_in * 1.0 / 1e6 + tokens_out * 4.0 / 1e6)


def test_price_override_accepts_admin_token_in_keys_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In keys mode the admin token unlocks the price editor via ?token= (not a user key)."""
    from switchboard.price_overrides import load_overrides

    target = tmp_path / "price_overrides.json"
    monkeypatch.setenv("SWITCHBOARD_PRICE_OVERRIDES", str(target))
    transport = FakeTransport()
    config = ProxyConfig(
        providers=PROVIDERS,
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": "sk-bravo"},
        timeout_s=10.0,
        auth_mode="keys",
        keys_file=str(tmp_path / "keys.json"),
    )
    from switchboard.auth import KeyStore

    keys_file = tmp_path / "keys.json"
    store = KeyStore(keys_file)
    issued = store.issue("alice")
    store.close()
    USER_KEY = issued.plaintext
    config.key_store = None  # server opens the file lazily
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://{server.server_address[0]}:{server.server_address[1]}"
    try:
        # admin token via query string works
        status, payload = _request(
            "POST",
            f"{base}/dashboard/prices?token={TOKEN}",
            {"model": "cheap-model", "in": 0.75, "out": 3.0},
        )
        assert status == 200, payload
        assert load_overrides(target) == {"cheap-model": {"in": 0.75, "out": 3.0}}
        # a real user key also works
        status, payload = _request(
            "POST",
            f"{base}/dashboard/prices",
            {"model": "cheap-model", "in": 0.5, "out": 2.0},
            auth="Bearer " + USER_KEY,
        )
        assert status == 200, payload
        assert load_overrides(target) == {"cheap-model": {"in": 0.5, "out": 2.0}}
        # unknown token rejected
        status, payload = _request(
            "POST",
            f"{base}/dashboard/prices?token=wrong-token",
            {"model": "cheap-model", "in": 0.5, "out": 2.0},
        )
        assert status == 401
        _assert_unauthorized(payload)
    finally:
        server.shutdown()
        server.server_close()
    # the lazily-opened store is released by server_close(), exactly once
    assert server.opened_key_store is None
    assert config.key_store is not None
    with pytest.raises(sqlite3.ProgrammingError):
        config.key_store.count()


def _start_managed_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A server bound to an on-disk config, so the management API can write."""
    import yaml

    monkeypatch.setenv("SWITCHBOARD_AUTH_TOKEN", TOKEN)
    path = tmp_path / "switchboard.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "auth": {"mode": "single"},
                "spend_caps": {"ceiling_usd": 10.0, "window_s": 3600},
                "providers": [
                    {
                        "name": "bravo",
                        "kind": "remote",
                        "base_url": "https://bravo.example/v1",
                        "cost_tier": "free",
                        "key_env": "BRAVO_KEY",
                        "models": [{"name": "cheap-model", "capabilities": ["text", "fast"]}],
                    }
                ],
            }
        )
    )
    config = ProxyConfig(
        providers=PROVIDERS,
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": "sk-bravo"},
        timeout_s=10.0,
        config_path=str(path),
    )
    server = make_server(("127.0.0.1", 0), config, transport=FakeTransport())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = server.server_address
    return server, f"http://{address[0]}:{address[1]}", path


def test_model_patch_edits_context_window_and_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    server, base, path = _start_managed_server(tmp_path, monkeypatch)
    url = f"{base}/api/providers/bravo/models/cheap-model"
    auth = "Bearer " + TOKEN
    try:
        status, payload = _request("PATCH", url, {"context_window": 131072}, auth=auth)
        assert status == 200, payload
        assert payload["context_window"] == 131072
        model = yaml.safe_load(path.read_text())["providers"][0]["models"][0]
        assert model["context_window"] == 131072

        # The live pool reloaded: /health's pool context sees the declaration.
        _status, health = _request("GET", f"{base}/health")
        assert health["pool_context"] == {"window": 131072, "declared": 1, "models": 1}

        status, payload = _request("PATCH", url, {"enabled": False}, auth=auth)
        assert status == 200, payload
        assert payload["enabled"] is False
        model = yaml.safe_load(path.read_text())["providers"][0]["models"][0]
        assert model["enabled"] is False

        # null clears the declaration; the model goes back to unbounded.
        status, _payload = _request(
            "PATCH", url, {"context_window": None, "enabled": True}, auth=auth
        )
        assert status == 200
        model = yaml.safe_load(path.read_text())["providers"][0]["models"][0]
        assert "context_window" not in model
        assert model["enabled"] is True

        for bad in ({"context_window": True}, {"context_window": -5}, {"enabled": "yes"}):
            status, _payload = _request("PATCH", url, bad, auth=auth)
            assert status == 400, bad
        status, _payload = _request("PATCH", url, {"temperature": 0.2}, auth=auth)
        assert status == 400
        status, _payload = _request("PATCH", url, {}, auth=auth)
        assert status == 400
        status, _payload = _request(
            "PATCH", f"{base}/api/providers/bravo/models/nope", {"enabled": True}, auth=auth
        )
        assert status == 400
    finally:
        server.shutdown()
        server.server_close()


def test_external_config_edit_reloads_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config edit made outside the API (sync-free --write, an editor) is picked up."""
    import yaml

    server, base, path = _start_managed_server(tmp_path, monkeypatch)
    try:
        doc = yaml.safe_load(path.read_text())
        doc["providers"].append(
            {
                "name": "cli",
                "kind": "exec",
                "command": ["kilo", "run", "{prompt}"],
                "models_command": ["kilo", "models"],
                "cost_tier": "free",
                "models": [{"name": "kilo-auto/free", "capabilities": ["text"]}],
            }
        )
        path.write_text(yaml.safe_dump(doc))

        _status, health = _request("GET", f"{base}/health")
        names = [entry["name"] for entry in health["upstreams"]]
        assert "cli" in names
        cli = next(entry for entry in health["upstreams"] if entry["name"] == "cli")
        assert cli["kind"] == "exec"
        assert cli["base_url"] == ""

        # A broken edit never takes the server down: the last good pool stays.
        path.write_text("providers: [")
        status, _health = _request("GET", f"{base}/health")
        assert status == 200
    finally:
        server.shutdown()
        server.server_close()


# ---- PLAN 10.1: provider rotation & 429 throttle ----


def _ok_response() -> tuple[int, dict[str, Any]]:
    return (200, {"id": "x", "object": "chat.completion", "choices": [], "usage": {}})


def _cand(provider: str, rank: int = 0):
    from switchboard.routing import Candidate

    return Candidate(
        provider=provider,
        cost_tier="free",
        model=Model(f"m-{provider}", frozenset({"text"}), rank=rank),
    )


def test_rotation_pick_weighted_cycle() -> None:
    from switchboard.server import _rotation_pick

    a, b = _cand("a", 0), _cand("b", 3)
    picks = [_rotation_pick([a, b], i, True)[0].provider for i in range(8)]
    # weights: a=1, b=3 -> cycle [a, b, b, b]
    assert picks == ["a", "b", "b", "b", "a", "b", "b", "b"]
    # cursor advances monotonically
    prev = 0
    for _ in range(4):
        _, nxt = _rotation_pick([a, b], prev, True)
        assert nxt == prev + 1
        prev = nxt
    # unweighted is strict round-robin
    unweighted = [_rotation_pick([a, b], i, False)[0].provider for i in range(4)]
    assert unweighted == ["a", "b", "a", "b"]


def test_filter_throttled_drops_only_throttled() -> None:
    from switchboard.server import _filter_throttled

    a, b = _cand("a"), _cand("b")
    now = 1000.0
    assert _filter_throttled([a, b], {}, now) == [a, b]
    assert _filter_throttled([a, b], {"a": now + 60}, now) == [b]
    # fail-open: an all-throttled pool keeps the input rather than dead-ending
    assert _filter_throttled([a], {"a": now + 60}, now) == [a]


def _two_free_providers() -> list[Provider]:
    return [
        Provider(
            name="alpha",
            kind="remote",
            base_url="https://alpha.example/v1",
            models=(Model("alpha-model", frozenset({"text"})),),
            cost_tier="free",
            key_env="ALPHA_KEY",
        ),
        Provider(
            name="bravo",
            kind="remote",
            base_url="https://bravo.example/v1",
            models=(Model("cheap-model", frozenset({"text", "fast"})),),
            cost_tier="free",
            key_env="BRAVO_KEY",
        ),
    ]


def _start_rotation_server(transport: FakeTransport, **overrides):
    config = ProxyConfig(
        providers=_two_free_providers(),
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env={
            "SWITCHBOARD_AUTH_TOKEN": TOKEN,
            "BRAVO_KEY": "sk-bravo",
            "ALPHA_KEY": "sk-alpha",
        },
        timeout_s=10.0,
        rotation_enabled=True,
        **overrides,
    )
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    return server, f"http://{host}:{port}"


def test_rotation_round_robins_free_tier_across_requests() -> None:
    transport = FakeTransport([_ok_response(), _ok_response()])
    server, base = _start_rotation_server(transport)
    try:
        for _ in range(2):
            status, payload = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
                auth="Bearer " + TOKEN,
            )
            assert status == 200, payload
    finally:
        server.shutdown()
        server.server_close()
    urls = [call.url for call in transport.calls]
    assert any("alpha.example" in u for u in urls)
    assert any("bravo.example" in u for u in urls)


def test_implicit_substitutions_use_multiple_healthy_models() -> None:
    from switchboard.server import _select_candidate

    config = ProxyConfig(
        providers=_two_free_providers(),
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        rotation_enabled=True,
    )
    effective = {
        _select_candidate(config, {"messages": [{"role": "user", "content": "hi"}]}).name
        for _ in range(8)
    }
    assert len(effective) > 1


def test_429_throttles_provider_and_rotates_to_next() -> None:
    transport = FakeTransport(
        [
            (429, {"error": {"message": "rate limited", "type": "rate_limit_error"}}),
            _ok_response(),
            _ok_response(),
        ]
    )
    server, base = _start_rotation_server(transport, rotation_backoff_s=60.0)
    try:
        # First request: alpha (first rotation slot) returns 429 -> failover to
        # bravo, and alpha is parked for the backoff window.
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            auth="Bearer " + TOKEN,
        )
        assert status == 200, payload
        # Second request: alpha is throttled, so routing goes straight to bravo.
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            auth="Bearer " + TOKEN,
        )
        assert status == 200, payload
    finally:
        server.shutdown()
        server.server_close()
    alphas = [c for c in transport.calls if "alpha.example" in c.url]
    bravos = [c for c in transport.calls if "bravo.example" in c.url]
    assert len(alphas) == 1
    assert len(bravos) == 2


def test_models_list_reports_pool_context() -> None:
    server, base = _start_server(None, FakeTransport())
    try:
        status, payload = _request("GET", f"{base}/v1/models", auth="Bearer " + TOKEN)
        assert status == 200
        assert payload["pool_context"] == {"window": None, "declared": 0, "models": 1}
    finally:
        server.shutdown()
        server.server_close()


def test_models_list_can_hide_pool() -> None:
    server, base = _start_server(None, FakeTransport(), expose_models=False)
    try:
        status, payload = _request("GET", f"{base}/v1/models", auth="Bearer " + TOKEN)
        assert status == 200
        assert [entry["id"] for entry in payload["data"]] == ["auto"]
        assert "pool_context" not in payload
        assert "cheap-model" not in json.dumps(payload)
    finally:
        server.shutdown()
        server.server_close()


def test_chat_completions_rejects_non_list_messages() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"messages": "nope"},
            auth="Bearer " + TOKEN,
        )
        assert status == 400
        assert payload["error"]["type"] == "invalid_request_error"
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_messages_surface_requires_auth() -> None:
    transport = FakeTransport()
    server, base = _start_server(None, transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/messages",
            {"model": "auto", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 401
        _assert_unauthorized(payload)
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_messages_surface_served_on_main_server() -> None:
    transport = FakeTransport(
        [
            (
                200,
                {
                    "id": "chatcmpl-9",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hello from upstream"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 4},
                },
            )
        ]
    )
    server, base = _start_server(None, transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/messages",
            {"model": "auto", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
            auth="Bearer " + TOKEN,
        )
        assert status == 200
        assert payload["type"] == "message"
        assert payload["content"] == [{"type": "text", "text": "hello from upstream"}]
        assert payload["usage"]["input_tokens"] == 3
        assert len(transport.calls) == 1
    finally:
        server.shutdown()
        server.server_close()
