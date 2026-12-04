"""PLAN 2.3 — routing ledger tests.

Table-driven and deterministic: a ``tmp_path`` sqlite file, an injected clock
that returns a literal, no sleeps, no network, no module state. A case asserts
the *row* — what was stored and what was refused — not how the module got
there.

The cases are written against the policy in PLAN.md 2.3 and README.md: every
request leaves one row (request, class, provider, latency, fallback chain, cost,
outcome), the vocabularies are closed (fail closed), the schema is idempotent,
and a credential-looking field never reaches the database.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from switchboard.routing_log import (
    CREDENTIAL_TOKENS,
    OUTCOMES,
    Entry,
    RoutingLog,
    RoutingLogError,
)

# A literal clock: the log never reads the wall clock, so the timestamp is
# exactly what the test put in.
CLOCK = lambda: 1_700_000_000.0  # noqa: E731

BASE = {
    "request_id": "req-1",
    "klass": "text",
    "chosen_provider": "siliconflow",
    "latency_ms": 123.5,
    "fallback_chain": ["siliconflow", "openai"],
    "cost_usd": 0.0042,
    "outcome": "ok",
}


def _log(tmp_path: Path, **kwargs: object) -> RoutingLog:
    return RoutingLog(tmp_path / "ledger.sqlite", clock=CLOCK, **kwargs)  # type: ignore[arg-type]


def test_record_round_trips_every_field(tmp_path: Path) -> None:
    with _log(tmp_path) as log:
        row_id = log.record(Entry(**BASE, ts=1_700_000_000.0))  # type: ignore[arg-type]
        assert row_id == 1
        row = log.recent(10)[0]
    assert row.id == row_id
    assert row.ts == 1_700_000_000.0
    assert row.request_id == "req-1"
    assert row.klass == "text"
    assert row.chosen_provider == "siliconflow"
    assert row.latency_ms == 123.5
    assert row.cost_usd == 0.0042
    assert row.outcome == "ok"


def test_fallback_chain_order_is_preserved(tmp_path: Path) -> None:
    chain = ["a", "b", "c", "d"]
    with _log(tmp_path) as log:
        log.record(Entry(**{**BASE, "fallback_chain": chain}))  # type: ignore[arg-type]
        row = log.recent(1)[0]
    assert row.fallback_chain == tuple(chain)


def test_recent_returns_newest_first_and_honours_limit(tmp_path: Path) -> None:
    with _log(tmp_path) as log:
        for index in range(5):
            log.record(Entry(**{**BASE, "request_id": f"req-{index}"}))  # type: ignore[arg-type]
        rows = log.recent(2)
        assert [row.request_id for row in rows] == ["req-4", "req-3"]
        assert len(log.recent(0)) == 0
        assert len(log.recent()) == 5


def test_schema_is_idempotent_across_opens(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    with RoutingLog(path, clock=CLOCK) as first:
        first.record(Entry(**BASE))  # type: ignore[arg-type]
    with RoutingLog(path, clock=CLOCK) as second:
        second.record(Entry(**BASE))  # type: ignore[arg-type]
        rows = second.recent(10)
    assert len(rows) == 2
    assert sorted(row.id for row in rows) == [1, 2]


def test_clock_supplies_ts_when_entry_has_none(tmp_path: Path) -> None:
    with _log(tmp_path) as log:
        log.record(Entry(**BASE))  # type: ignore[arg-type]
        assert log.recent(1)[0].ts == 1_700_000_000.0


def test_missing_clock_and_ts_fails_closed(tmp_path: Path) -> None:
    with (
        RoutingLog(tmp_path / "ledger.sqlite") as log,
        pytest.raises(RoutingLogError, match="no clock"),
    ):
        log.record(Entry(**BASE))  # type: ignore[arg-type]


@pytest.mark.parametrize("outcome", sorted(OUTCOMES))
def test_every_known_outcome_is_accepted(tmp_path: Path, outcome: str) -> None:
    with _log(tmp_path) as log:
        log.record(Entry(**{**BASE, "outcome": outcome}))  # type: ignore[arg-type]
        assert log.recent(1)[0].outcome == outcome


@pytest.mark.parametrize("outcome", ["", "OK", "success", "failed", "denied "])
def test_unknown_outcome_is_rejected(tmp_path: Path, outcome: str) -> None:
    with _log(tmp_path) as log:
        with pytest.raises(RoutingLogError, match="outcome"):
            log.record(Entry(**{**BASE, "outcome": outcome}))  # type: ignore[arg-type]
        assert log.recent(10) == []


@pytest.mark.parametrize("klass", ["", "TEXT", "audio", "embedding", "text "])
def test_unknown_class_is_rejected(tmp_path: Path, klass: str) -> None:
    with _log(tmp_path) as log:
        with pytest.raises(RoutingLogError, match="klass"):
            log.record(Entry(**{**BASE, "klass": klass}))  # type: ignore[arg-type]
        assert log.recent(10) == []


@pytest.mark.parametrize(
    "cost",
    [0.0, 0.0042, 1.0, 12.3456789, 1e-9, 1_000_000.0],
)
def test_cost_is_preserved_exactly(tmp_path: Path, cost: float) -> None:
    with _log(tmp_path) as log:
        log.record(Entry(**{**BASE, "cost_usd": cost}))  # type: ignore[arg-type]
        assert log.recent(1)[0].cost_usd == cost


@pytest.mark.parametrize(
    "field",
    [
        "token",
        "api_key",
        "apiKey",
        "X-API-Key",
        "authorization",
        "Authorization",
        "secret",
        "client_secret",
        "access_token",
        "password",
    ],
)
def test_credential_looking_field_is_rejected(tmp_path: Path, field: str) -> None:
    entry = {**BASE, field: "sk-should-never-be-stored"}
    with _log(tmp_path) as log:
        with pytest.raises(RoutingLogError, match="auth material"):
            log.record(entry)
        assert log.recent(10) == []


def test_bearer_shaped_value_is_rejected(tmp_path: Path) -> None:
    with _log(tmp_path) as log:
        with pytest.raises(RoutingLogError, match="auth material"):
            log.record({**BASE, "note": "Bearer sk-live-123"})
        assert log.recent(10) == []


def test_nested_credential_is_rejected(tmp_path: Path) -> None:
    entry = {**BASE, "headers": {"X-Api-Key": "sk-nested"}}
    with _log(tmp_path) as log:
        with pytest.raises(RoutingLogError, match="auth material"):
            log.record(entry)
        assert log.recent(10) == []


def test_credential_never_reaches_the_database(tmp_path: Path) -> None:
    """The secret string is nowhere in the file, even after a rejected write."""
    path = tmp_path / "ledger.sqlite"
    with RoutingLog(path, clock=CLOCK) as log:
        with pytest.raises(RoutingLogError):
            log.record({**BASE, "api_key": "sk-live-supersecret"})
        log.record(Entry(**BASE))  # type: ignore[arg-type]
    raw = path.read_bytes()
    assert b"sk-live-supersecret" not in raw
    assert b"sk-" not in raw


def test_credential_tokens_are_documented() -> None:
    assert {"token", "api_key", "authorization", "secret"} <= CREDENTIAL_TOKENS


def test_rejects_non_mapping_entry(tmp_path: Path) -> None:
    with _log(tmp_path) as log, pytest.raises(RoutingLogError, match="Entry or a mapping"):
        log.record("not-an-entry")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "change",
    [
        {"request_id": ""},
        {"chosen_provider": ""},
        {"latency_ms": "fast"},
        {"latency_ms": True},
        {"cost_usd": None},
        {"fallback_chain": "siliconflow"},
        {"fallback_chain": [1, 2]},
    ],
)
def test_malformed_fields_fail_closed(tmp_path: Path, change: dict[str, object]) -> None:
    with _log(tmp_path) as log, pytest.raises(RoutingLogError):
        log.record({**BASE, **change})
        assert log.recent(10) == []


def test_recent_rejects_negative_limit(tmp_path: Path) -> None:
    with _log(tmp_path) as log, pytest.raises(RoutingLogError, match="limit"):
        log.recent(-1)


def test_one_connection_per_instance_no_module_state(tmp_path: Path) -> None:
    first = _log(tmp_path)
    second = _log(tmp_path)
    try:
        assert first is not second
        first.record(Entry(**BASE))  # type: ignore[arg-type]
        second.record(Entry(**BASE))  # type: ignore[arg-type]
        assert len(second.recent(10)) == 2
    finally:
        first.close()
        second.close()


def test_close_is_idempotent(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.close()
    log.close()


def test_stored_chain_is_json_array_in_the_file(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite"
    with RoutingLog(path, clock=CLOCK) as log:
        log.record(Entry(**{**BASE, "fallback_chain": ["x", "y"]}))  # type: ignore[arg-type]
    conn = sqlite3.connect(path)
    try:
        raw = conn.execute("SELECT fallback_chain FROM routing_log").fetchone()[0]
    finally:
        conn.close()
    assert json.loads(raw) == ["x", "y"]
