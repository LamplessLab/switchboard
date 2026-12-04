"""Quality-axis persistence and legacy-schema compatibility."""

from __future__ import annotations

import sqlite3

import pytest

from switchboard.routing_log import Entry, RoutingLog, RoutingLogError

BASE = Entry(
    request_id="req-quality",
    klass="text",
    chosen_provider="local",
    latency_ms=10.0,
    ts=123.0,
)


def test_quality_is_optional_and_recorded(tmp_path) -> None:
    with RoutingLog(tmp_path / "ledger.sqlite") as log:
        first = log.record(BASE)
        second = log.record(Entry(**{**BASE.__dict__, "request_id": "req-scored", "quality": 0.75}))
        rows = {row.id: row for row in log.recent()}
    assert rows[first].quality is None
    assert rows[second].quality == 0.75


def test_quality_can_be_written_back(tmp_path) -> None:
    with RoutingLog(tmp_path / "ledger.sqlite") as log:
        row_id = log.record(BASE)
        log.update_quality(row_id, 1.0)
        assert log.recent(1)[0].quality == 1.0


@pytest.mark.parametrize("quality", [-0.01, 1.01, True, "1"])
def test_invalid_quality_is_rejected(tmp_path, quality: object) -> None:
    with (
        RoutingLog(tmp_path / "ledger.sqlite") as log,
        pytest.raises(RoutingLogError, match="quality"),
    ):
        log.record({**BASE.__dict__, "quality": quality})


def test_writeback_rejects_missing_row_and_out_of_range_score(tmp_path) -> None:
    with RoutingLog(tmp_path / "ledger.sqlite") as log:
        with pytest.raises(RoutingLogError, match="does not exist"):
            log.update_quality(1, 0.5)
        row_id = log.record(BASE)
        with pytest.raises(RoutingLogError, match="quality"):
            log.update_quality(row_id, 2.0)


def test_existing_schema_is_migrated_and_old_rows_remain_readable(tmp_path) -> None:
    path = tmp_path / "legacy.sqlite"
    connection = sqlite3.connect(path)
    connection.execute(
        """CREATE TABLE routing_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, request_id TEXT NOT NULL,
        klass TEXT NOT NULL, chosen_provider TEXT NOT NULL, latency_ms REAL NOT NULL,
        fallback_chain TEXT NOT NULL, cost_usd REAL NOT NULL, outcome TEXT NOT NULL)"""
    )
    connection.execute(
        "INSERT INTO routing_log VALUES (1, 100, 'old', 'text', 'local', 2, '[]', 0, 'ok')"
    )
    connection.commit()
    connection.close()
    with RoutingLog(path) as log:
        assert log.recent(1)[0].quality is None
        log.update_quality(1, 0.25)
        assert log.recent(1)[0].quality == 0.25
