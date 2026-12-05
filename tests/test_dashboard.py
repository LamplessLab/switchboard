"""PLAN 9.1 — dashboard tests.

Deterministic: injected clock, tmp_path JSON-lines log, no network. The cases
assert behaviour: window counts, per-model/per-class aggregates, breaker labels,
missing-log zeros, malformed-line skipping, the sqlite path being ignored, the
HTML contract (inline CSS/JS only, meta refresh every 10s), auth on both routes,
and no secret leakage.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from switchboard.availability import BreakerState
from switchboard.dashboard import (
    breaker_state_label,
    build_dashboard_data,
    collect_dashboard_data,
    load_rows,
    render_dashboard_html,
)
from switchboard.providers import Model, Provider
from switchboard.routing_log import Row
from switchboard.server import ProxyConfig, make_server

NOW = 1_700_000_000.0
TOKEN = "sk-dashboard-test-token-000"

PROVIDERS = [
    Provider(
        name="p1",
        kind="remote",
        base_url="https://p1.example/v1",
        models=(Model("m1", frozenset({"text"})),),
        cost_tier="free",
    )
]


def _row(
    ts: float,
    klass: str,
    provider: str,
    latency_ms: float,
    cost_usd: float,
    outcome: str,
) -> Row:
    return Row(
        id=1,
        ts=ts,
        request_id="req-1",
        klass=klass,
        chosen_provider=provider,
        latency_ms=latency_ms,
        fallback_chain=(),
        cost_usd=cost_usd,
        outcome=outcome,
        quality=None,
    )


def _record(
    ts: float,
    klass: str,
    provider: str,
    latency_ms: float,
    spend_usd: float,
    outcome: str,
    *,
    model: str | None = None,
) -> dict[str, object]:
    """One JSON-lines record shaped like :mod:`switchboard.logging` emits."""
    return {
        "request_id": f"req-{ts}",
        "ts": ts,
        "klass": klass,
        "chosen_provider": provider,
        "chosen_model": model if model is not None else provider,
        "latency_ms": latency_ms,
        "outcome": outcome,
        "spend_usd": spend_usd,
    }


def _write_log(path: Path, records: list[object]) -> None:
    lines = [json.dumps(record) if isinstance(record, dict) else str(record) for record in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _snapshot(rows: list[Row], *, providers=None, breaker_states=None, auth_mode: str = "bearer"):
    return build_dashboard_data(
        rows,
        providers=providers if providers is not None else PROVIDERS,
        breaker_states=breaker_states if breaker_states is not None else {},
        auth_mode=auth_mode,
        now=NOW,
    )


def _sample_rows() -> list[Row]:
    return [
        _row(NOW, "text", "p1", 10.0, 0.01, "ok"),
        _row(NOW - 10.0, "text", "p1", 20.0, 0.02, "error"),
        _row(NOW - 100_000.0, "vision", "p2", 1.0, 0.03, "ok"),
        _row(NOW - 200_000.0, "text", "p2", 5.0, 0.04, "ok"),
    ]


def test_build_dashboard_data_windows_models_classes_breakers() -> None:
    data = _snapshot(_sample_rows(), breaker_states={"p1": BreakerState("open", 3, NOW - 1.0)})
    assert data["requests_last_1h"] == 2
    assert data["requests_last_24h"] == 2
    assert data["auth_mode"] == "bearer"
    by_model = {entry["model"]: entry for entry in data["models"]}
    assert by_model["p1"] == {
        "model": "p1",
        "requests": 2,
        "avg_latency_ms": 15.0,
        "success_rate": 0.5,
    }
    assert by_model["p2"]["requests"] == 2
    assert by_model["p2"]["avg_latency_ms"] == pytest.approx(3.0)
    assert by_model["p2"]["success_rate"] == 1.0
    by_class = {entry["class"]: entry["requests"] for entry in data["classes"]}
    assert by_class == {"default": 0, "fast": 0, "long": 0, "text": 3, "vision": 1}
    assert data["breakers"] == [{"provider": "p1", "state": "open"}]
    assert data["spend_today"] == pytest.approx(0.03)


def test_breaker_state_labels() -> None:
    assert breaker_state_label(BreakerState(), NOW) == "healthy"
    assert breaker_state_label(BreakerState("open", 3, NOW - 1.0), NOW) == "open"
    assert breaker_state_label(BreakerState("open", 3, NOW - 100.0), NOW) == "degraded"
    assert breaker_state_label(BreakerState("half-open", 3, NOW - 1.0), NOW) == "degraded"
    # A cooldown longer than the elapsed time keeps the breaker open.
    assert (
        breaker_state_label(BreakerState("open", 3, NOW - 100.0), NOW, cooldown_s=1000.0) == "open"
    )


def test_missing_log_file_renders_zeros(tmp_path: Path) -> None:
    data = collect_dashboard_data(
        tmp_path / "missing.jsonl",
        providers=PROVIDERS,
        breaker_states={},
        auth_mode="bearer",
        now=NOW,
    )
    assert data["requests_last_1h"] == 0
    assert data["requests_last_24h"] == 0
    assert data["spend_today"] == 0.0
    assert data["models"] == [
        {"model": "p1", "requests": 0, "avg_latency_ms": 0.0, "success_rate": 0.0}
    ]
    assert data["breakers"] == [{"provider": "p1", "state": "healthy"}]
    assert all(entry["requests"] == 0 for entry in data["classes"])


def test_load_rows_reads_the_jsonl_log(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    _write_log(path, [_record(NOW, "text", "p1", 10.0, 0.01, "ok")])
    rows = load_rows(path)
    assert len(rows) == 1
    assert rows[0].klass == "text"
    assert rows[0].chosen_provider == "p1"
    assert rows[0].ts == NOW
    assert load_rows(tmp_path / "nope.jsonl") == []


def test_load_rows_maps_model_and_spend_aliases(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    # chosen_model wins over chosen_provider; cost_usd is accepted for spend_usd.
    record = _record(NOW, "vision", "p2", 4.0, 0.05, "ok", model="m1")
    del record["spend_usd"]
    record["cost_usd"] = 0.05
    _write_log(path, [record])
    rows = load_rows(path)
    assert len(rows) == 1
    assert rows[0].chosen_provider == "m1"
    assert rows[0].cost_usd == pytest.approx(0.05)


def test_load_rows_falls_back_to_provider_when_model_absent(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    record = _record(NOW, "text", "p1", 10.0, 0.01, "ok")
    record["chosen_model"] = None
    _write_log(path, [record])
    rows = load_rows(path)
    assert len(rows) == 1
    assert rows[0].chosen_provider == "p1"


def test_load_rows_skips_malformed_lines(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    _write_log(
        path,
        [
            "not json at all",
            "[1, 2, 3]",  # valid JSON, not an object
            {"klass": "text"},  # object, missing required fields
            _record(NOW, "text", "p1", 10.0, 0.01, "ok"),
            {
                "ts": "nope",
                "klass": "text",
                "chosen_provider": "p1",
                "latency_ms": 1.0,
                "outcome": "ok",
                "spend_usd": 0.0,
            },  # non-numeric ts
            _record(NOW - 5.0, "vision", "p2", 2.0, 0.02, "error"),
        ],
    )
    rows = load_rows(path)
    assert len(rows) == 2
    assert {row.klass for row in rows} == {"text", "vision"}


def test_load_rows_skips_rows_without_usable_timestamp(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    record = _record(NOW, "text", "p1", 10.0, 0.01, "ok")
    del record["ts"]
    _write_log(path, [record, _record(NOW, "text", "p1", 1.0, 0.0, "ok")])
    rows = load_rows(path)
    assert len(rows) == 1
    assert rows[0].ts == NOW


def test_load_rows_missing_file_does_not_create_it(tmp_path: Path) -> None:
    path = tmp_path / "absent.jsonl"
    assert load_rows(path) == []
    assert not path.exists()


def test_dashboard_ignores_stray_sqlite_file(tmp_path: Path) -> None:
    # A leftover sqlite ledger at the old path must be ignored, never opened.
    sqlite_path = tmp_path / "routing_log.sqlite"
    sqlite_path.write_bytes(b"SQLite format 3\x00 not a real ledger")
    before = sqlite_path.read_bytes()
    rows = load_rows(sqlite_path)
    assert rows == []
    # The dashboard never wrote to or mutated the stray sqlite file.
    assert sqlite_path.read_bytes() == before


def test_collect_dashboard_data_reads_log_file(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    _write_log(
        path,
        [
            _record(NOW, "text", "p1", 10.0, 0.01, "ok"),
            _record(NOW - 10.0, "text", "p1", 20.0, 0.02, "error"),
        ],
    )
    data = collect_dashboard_data(
        path,
        providers=PROVIDERS,
        breaker_states={},
        auth_mode="keys",
        now=NOW,
    )
    assert data["requests_last_1h"] == 2
    assert data["auth_mode"] == "keys"
    assert data["models"][0]["requests"] == 2
    assert data["models"][0]["success_rate"] == pytest.approx(0.5)


def test_dashboard_windows_and_spend_today(tmp_path: Path) -> None:
    path = tmp_path / "requests.jsonl"
    _write_log(
        path,
        [
            _record(NOW, "text", "p1", 10.0, 0.01, "ok"),
            _record(NOW - 10.0, "text", "p1", 20.0, 0.02, "error"),
            _record(NOW - 7_200.0, "vision", "p2", 1.0, 0.03, "ok"),
        ],
    )
    data = collect_dashboard_data(
        path, providers=PROVIDERS, breaker_states={}, auth_mode="bearer", now=NOW
    )
    assert data["requests_last_1h"] == 2
    assert data["requests_last_24h"] == 3
    # All three rows share the same calendar day as NOW, so all spend counts.
    assert data["spend_today"] == pytest.approx(0.06)


def test_render_dashboard_html_contract() -> None:
    data = _snapshot(_sample_rows())
    html = render_dashboard_html(data)
    assert html.startswith("<!DOCTYPE html>")
    assert "<style>" in html and "</style>" in html
    assert "<script>" in html and "</script>" in html
    assert '<meta http-equiv="refresh" content="10">' in html
    assert "Requests last 1h: 2" in html
    assert "Requests last 24h: 2" in html
    assert "<td>p1</td><td>2</td><td>15.0</td><td>50%</td>" in html
    assert "<td>p2</td><td>2</td><td>3.0</td><td>100%</td>" in html
    assert "<td>text</td><td>3</td>" in html
    assert "<td>vision</td><td>1</td>" in html
    assert "Spend today: 0.0300 USD" in html
    assert "Auth mode: bearer" in html
    assert "<link" not in html
    assert "src=" not in html
    assert "href=" not in html
    assert "http://" not in html


def test_render_dashboard_html_shows_breaker_state() -> None:
    data = _snapshot(_sample_rows(), breaker_states={"p1": BreakerState("open", 3, NOW - 1.0)})
    html = render_dashboard_html(data)
    assert "<td>p1</td><td>open</td>" in html


def test_dashboard_data_has_no_secrets() -> None:
    data = _snapshot(_sample_rows())
    blob = json.dumps(data)
    for forbidden in (TOKEN, "req-1", "Bearer "):
        assert forbidden not in blob


def _get(url: str, auth: str | None = None) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url)  # noqa: S310
    if auth is not None:
        req.add_header("Authorization", f"Bearer {auth}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            body = resp.read().decode()
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        headers = {k.lower(): v for k, v in exc.headers.items()}
        return exc.code, headers, body


def _make_config() -> ProxyConfig:
    return ProxyConfig(
        providers=PROVIDERS,
        sheet={},
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: NOW,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN},
        timeout_s=10.0,
    )


def _start(config: ProxyConfig):
    server = make_server(("127.0.0.1", 0), config, transport=lambda *a: (500, {}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def test_dashboard_routes_require_auth() -> None:
    server, url = _start(_make_config())
    try:
        status, _, _ = _get(f"{url}/dashboard")
        assert status == 401
        status, _, _ = _get(f"{url}/dashboard/stats")
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_html_and_stats_match_log_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "requests.jsonl"
    _write_log(
        log_path,
        [
            _record(NOW, "text", "p1", 10.0, 0.01, "ok"),
            _record(NOW - 10.0, "text", "p1", 20.0, 0.02, "error"),
        ],
    )
    monkeypatch.setenv("SWITCHBOARD_ROUTING_LOG", str(log_path))
    server, url = _start(_make_config())
    try:
        status, headers, html_body = _get(f"{url}/dashboard", auth=TOKEN)
        assert status == 200
        assert "text/html" in headers.get("content-type", "")
        assert "Requests last 1h: 2" in html_body
        assert "Spend today: 0.0300 USD" in html_body
        assert "<td>p1</td><td>2</td><td>15.0</td><td>50%</td>" in html_body
        assert 'http-equiv="refresh"' in html_body
        assert 'content="10"' in html_body
        assert "<link" not in html_body and "src=" not in html_body
        assert TOKEN not in html_body

        status, headers, body = _get(f"{url}/dashboard/stats", auth=TOKEN)
        assert status == 200
        assert headers["content-type"] == "application/json"
        data = json.loads(body)
        assert data["requests_last_1h"] == 2
        assert data["requests_last_24h"] == 2
        assert data["models"][0]["success_rate"] == pytest.approx(0.5)
        assert data["spend_today"] == pytest.approx(0.03)
        assert "req-" not in body
        assert f"const DASHBOARD_DATA = {json.dumps(data)};" in html_body
        for heading in ("Models", "Classes", "Breakers", "Spend today", "Auth mode"):
            assert heading in html_body
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_missing_log_renders_zeros_over_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SWITCHBOARD_ROUTING_LOG", raising=False)
    monkeypatch.setattr("switchboard.dashboard.DEFAULT_LOG_PATH", tmp_path / "nope.jsonl")
    server, url = _start(_make_config())
    try:
        status, _, body = _get(f"{url}/dashboard/stats", auth=TOKEN)
        assert status == 200
        data = json.loads(body)
        assert data["requests_last_1h"] == 0
        assert data["spend_today"] == 0.0
        status, _, body = _get(f"{url}/dashboard", auth=TOKEN)
        assert status == 200
        assert "Spend today: 0.0000 USD" in body
    finally:
        server.shutdown()
        server.server_close()
