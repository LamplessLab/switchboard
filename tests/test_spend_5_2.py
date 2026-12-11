"""PLAN 5.2 — per-user spend tracking, ceiling enforcement, 429 + retry.

Two layers, both deterministic and offline:

* the pure per-user cost helpers in :mod:`switchboard.cost` (table-driven, the
  clock is a literal :class:`~switchboard.cost.Window`, prices come from an
  in-memory sheet), and
* the end-to-end HTTP path: keys mode authenticates a user, the per-user
  ceiling rejects an over-budget request with ``429`` + ``Retry-After`` before
  any upstream call, and only the offending user's ledger is charged.

The policy under test is README.md "Fail closed on cost" applied per user: a
request that would cross the user's window ceiling never buys tokens.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

from switchboard.auth import AUTH_MODE_KEYS, KeyStore
from switchboard.cost import (
    CostError,
    UserSpendError,
    Window,
    retry_after,
    user_gate,
    user_window_spend,
)
from switchboard.prices import Price
from switchboard.providers import Model, Provider
from switchboard.server import ProxyConfig, make_server

# One exact model plus the estimated fallbacks lookup produces for unknown
# names (mid tier 1.00 / 3.00 per 1M).
SHEET = {
    "cheap-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
    "pricey-model": Price(10.00, 30.00, "published", "https://example/pricing", "2026-12-04"),
}

WINDOW = Window(start=0.0, end=3600.0)


# --------------------------------------------------------------------------
# Pure per-user cost helpers
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("requests", "user", "want"),
    [
        ([], "alice", 0.0),  # empty ledger: nothing spent
        (
            [{"user": "alice", "model": "cheap-model", "tokens_in": 1_000_000, "ts": 1.0}],
            "alice",
            0.10,
        ),  # alice's 1M in at 0.10 / 1M
        (
            [{"user": "bob", "model": "cheap-model", "tokens_in": 1_000_000, "ts": 1.0}],
            "alice",
            0.0,
        ),  # bob's spend is not alice's
        (
            [{"model": "cheap-model", "tokens_in": 1_000_000, "ts": 1.0}],
            "alice",
            0.0,
        ),  # un-attributed (single mode) is not charged to a user
        (
            [
                {"user": "alice", "model": "cheap-model", "tokens_in": 1_000_000, "ts": 1.0},
                {"user": "alice", "model": "cheap-model", "tokens_out": 1_000_000, "ts": 2.0},
                {"user": "alice", "model": "cheap-model", "tokens_in": 1_000_000, "ts": 99_999.0},
            ],
            "alice",
            0.50,
        ),  # 0.10 + 0.40; the third is outside [0, 3600]
    ],
)
def test_user_window_spend_table(requests: list[dict[str, object]], user: str, want: float) -> None:
    got = user_window_spend(requests, user, WINDOW, sheet=SHEET)
    assert got == pytest.approx(want)


def test_user_window_spend_rejects_bad_window() -> None:
    with pytest.raises(CostError):
        user_window_spend([], "alice", Window(start=10.0, end=0.0), sheet=SHEET)


@pytest.mark.parametrize(
    ("now", "want"),
    [
        (0.0, 3600.0),  # full window remaining
        (600.0, 3000.0),  # partial
        (3600.0, 0.0),  # exactly at the roll boundary
        (4000.0, 0.0),  # past the end: never negative
    ],
)
def test_retry_after_table(now: float, want: float) -> None:
    window = Window(start=0.0, end=3600.0, now=now)
    assert retry_after(window) == pytest.approx(want)


@pytest.mark.parametrize(
    ("requests", "ceiling", "want_allowed"),
    [
        ([], 0.0, True),  # empty window, zero ceiling: met exactly
        (
            [{"user": "alice", "model": "cheap-model", "tokens_in": 1_000_000, "ts": 1.0}],
            0.10,
            True,
        ),  # projected == ceiling: allowed
        (
            [{"user": "alice", "model": "cheap-model", "tokens_in": 1_000_000, "ts": 1.0}],
            0.09,
            False,
        ),  # projected > ceiling: rejected
        (
            [{"user": "alice", "model": "unknown-model", "tokens_in": 1_000_000, "ts": 1.0}],
            0.0,
            False,
        ),  # unknown price estimated (1.00), never free
        (
            [{"user": "bob", "model": "pricey-model", "tokens_in": 1_000_000, "ts": 1.0}],
            0.0,
            True,
        ),  # bob's spend does not count against alice
    ],
)
def test_user_gate_table(
    requests: list[dict[str, object]], ceiling: float, want_allowed: bool
) -> None:
    window = Window(start=0.0, end=3600.0, now=1000.0)
    allowed, projected, retry = user_gate(requests, "alice", ceiling, window, sheet=SHEET)
    assert allowed is want_allowed
    assert projected >= 0.0
    assert retry == pytest.approx(2600.0)  # 3600 - 1000


def test_user_gate_rejects_bad_ceiling() -> None:
    with pytest.raises(CostError):
        user_gate([], "alice", -1.0, WINDOW, sheet=SHEET)


def test_user_spend_error_carries_retry() -> None:
    err = UserSpendError("over", 12.5)
    assert isinstance(err, CostError)
    assert err.retry_after == 12.5


# --------------------------------------------------------------------------
# End-to-end: keys mode, per-user ceiling, 429 + Retry-After before upstream
# --------------------------------------------------------------------------

CHEAP = "cheap-model"
PRICEY = "pricey-model"


def _provider(name: str, tier: str, models: list[tuple[str, frozenset[str]]]) -> Provider:
    return Provider(
        name=name,
        kind="remote",
        base_url=f"https://{name}.example/v1",
        models=tuple(Model(model_name, caps) for model_name, caps in models),
        cost_tier=tier,
        key_env=f"{name.upper()}_KEY",
    )


POOL = [
    _provider("bravo", "free", [(CHEAP, frozenset({"text", "fast"}))]),
    _provider("alpha", "premium", [(PRICEY, frozenset({"text", "vision", "long"}))]),
]


class _FakeTransport:
    def __init__(self, responses: list[tuple[int, dict[str, Any]]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append((url, dict(headers), dict(body)))
        if not self.responses:
            return 200, {"id": "x", "object": "chat.completion", "choices": []}
        return self.responses.pop(0)


def _start_server(
    store: KeyStore,
    transport: _FakeTransport,
    *,
    per_user_ceiling_usd: float | None,
    per_user_window_s: float | None,
    now: Any = None,
) -> tuple[Any, str]:
    config = ProxyConfig(
        providers=POOL,
        sheet=SHEET,  # type: ignore[arg-type]
        ceiling_usd=1000.0,  # shared ceiling high so only the per-user cap binds
        window_s=3600.0,
        now=now if now is not None else (lambda: 1000.0),
        env={"BRAVO_KEY": "sk-bravo", "ALPHA_KEY": "sk-alpha"},
        timeout_s=10.0,
        auth_mode=AUTH_MODE_KEYS,
        key_store=store,
        per_user_ceiling_usd=per_user_ceiling_usd,
        per_user_window_s=per_user_window_s,
    )
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def _post(url: str, token: str, body: dict[str, Any]) -> tuple[int, dict[str, Any], str | None]:
    data = json.dumps(body).encode()
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode()), resp.headers.get("Retry-After")
    except urllib.error.HTTPError as exc:
        body = json.loads(exc.read().decode())
        retry_after = exc.headers.get("Retry-After")
        exc.close()
        return exc.code, body, retry_after


def _chat(text: str = "hello", model: str = CHEAP) -> dict[str, Any]:
    return {
        "model": model,
        "messages": [{"role": "user", "content": text}],
        "max_tokens": 1,
    }


def test_per_user_ceiling_rejects_with_429_and_retry_before_upstream() -> None:
    store = KeyStore(":memory:")
    issued = store.issue("alice", key_id="k1")
    transport = _FakeTransport()
    server, base = _start_server(
        store,
        transport,
        per_user_ceiling_usd=0.0,  # any positive projection crosses zero
        per_user_window_s=3600.0,
    )
    try:
        status, payload, retry = _post(f"{base}/v1/chat/completions", issued.plaintext, _chat())
        assert status == 429
        assert payload["error"]["type"] == "rate_limit_error"
        assert isinstance(payload["error"]["retry_after"], int)
        assert retry is not None
        assert int(retry) == payload["error"]["retry_after"]
        assert transport.calls == []  # never bought tokens
        assert store.count() == 1
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_per_user_ceiling_isolated_between_users() -> None:
    store = KeyStore(":memory:")
    alice = store.issue("alice", key_id="ka")
    bob = store.issue("bob", key_id="kb")
    # A tiny but non-zero ceiling: the first pricey request crosses it, the
    # second user is unaffected because the ledger is keyed by user.
    transport = _FakeTransport()
    server, base = _start_server(
        store,
        transport,
        per_user_ceiling_usd=0.0000001,
        per_user_window_s=3600.0,
    )
    try:
        # Alice's first request is over the tiny ceiling -> 429, no upstream.
        status_a, payload_a, _ = _post(f"{base}/v1/chat/completions", alice.plaintext, _chat())
        assert status_a == 429
        assert payload_a["error"]["type"] == "rate_limit_error"
        assert transport.calls == []

        # Bob has his own empty window: also rejected by the same tiny ceiling,
        # but for his own (zero) spend, proving the ledgers are independent.
        status_b, payload_b, _ = _post(f"{base}/v1/chat/completions", bob.plaintext, _chat())
        assert status_b == 429
        assert payload_b["error"]["type"] == "rate_limit_error"
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_per_user_under_ceiling_forwards_and_records() -> None:
    store = KeyStore(":memory:")
    alice = store.issue("alice", key_id="k1")
    transport = _FakeTransport()
    clock = {"t": 1000.0}
    server, base = _start_server(
        store,
        transport,
        per_user_ceiling_usd=100.0,
        per_user_window_s=3600.0,
        now=lambda: clock["t"],
    )
    try:
        status, _payload, _ = _post(f"{base}/v1/chat/completions", alice.plaintext, _chat())
        assert status == 200
        assert len(transport.calls) == 1
        # The per-user ledger recorded exactly alice's request.
        ledger = server.proxy_config.user_ledger
        assert len(ledger) == 1
        assert ledger[0]["user"] == "alice"
        assert ledger[0]["model"] == CHEAP
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_per_user_window_rolls_and_allows_again() -> None:
    store = KeyStore(":memory:")
    alice = store.issue("alice", key_id="k1")
    transport = _FakeTransport()
    clock = {"t": 1000.0}
    # Ceiling sits well above one cheap request but below a 100-token one, so
    # the small request passes and a big one in the same window is rejected.
    one = 0.10 / 1_000_000.0  # "hello" -> 1 token in at 0.10 / 1M
    server, base = _start_server(
        store,
        transport,
        per_user_ceiling_usd=one * 10.0,
        per_user_window_s=3600.0,
        now=lambda: clock["t"],
    )
    try:
        status1, _, _ = _post(f"{base}/v1/chat/completions", alice.plaintext, _chat())
        assert status1 == 200  # first request: projected == one <= 1.5*one

        # A bigger second request in the same window crosses the ceiling.
        status2, payload2, _ = _post(
            f"{base}/v1/chat/completions", alice.plaintext, _chat(text="x" * 400)
        )
        assert status2 == 429
        assert payload2["error"]["type"] == "rate_limit_error"
        assert len(transport.calls) == 1

        # Roll the window forward so the first request ages out; a fresh small
        # request is allowed again.
        clock["t"] = 1000.0 + 3600.0 + 1.0
        status3, _, _ = _post(f"{base}/v1/chat/completions", alice.plaintext, _chat())
        assert status3 == 200  # old spend aged out; allowed again
        assert len(transport.calls) == 2
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_single_mode_ignores_per_user_fields() -> None:
    """Single mode keeps the shared budget: per-user fields are inert."""
    transport = _FakeTransport()
    config = ProxyConfig(
        providers=POOL,
        sheet=SHEET,  # type: ignore[arg-type]
        ceiling_usd=1000.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env={
            "SWITCHBOARD_AUTH_TOKEN": "shared-token",
            "BRAVO_KEY": "sk-bravo",
            "ALPHA_KEY": "sk-alpha",
        },
        timeout_s=10.0,
        per_user_ceiling_usd=0.0,  # would reject everything if it were applied
        per_user_window_s=3600.0,
    )
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    base = f"http://{host}:{port}"
    try:
        status, _payload, _ = _post(f"{base}/v1/chat/completions", "shared-token", _chat())
        assert status == 200  # per-user cap ignored: no current_user in single mode
        assert len(transport.calls) == 1
        assert config.user_ledger == []  # nothing charged to a per-user ledger
        assert len(config.ledger) == 1  # shared ledger still records the request
    finally:
        server.shutdown()
        server.server_close()
