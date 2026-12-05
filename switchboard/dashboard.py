"""PLAN 9.1 — built-in read-only dashboard.

The dashboard reads the routing ledger (the sqlite file behind
:mod:`switchboard.routing_log`) plus the breaker states, and renders one
aggregate snapshot. Two surfaces expose the same data: ``GET /dashboard``
serves a single self-contained HTML page (inline CSS/JS only, no external
assets) and ``GET /dashboard/stats`` serves the same snapshot as JSON.

Design rules, following the rest of the codebase:

* stdlib only; every clock is injected (a clock callable or a fixed epoch).
* A missing or unreadable log renders zeros, never an error.
* No credentials, hashes, request ids, or user identifiers are ever included;
  only counts and routing facts.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from html import escape
from pathlib import Path
from typing import Any

from switchboard.availability import BreakerState, breaker_transition
from switchboard.providers import CAPABILITY_CLASSES, Provider
from switchboard.routing_log import RoutingLog, Row

DEFAULT_LOG_PATH = Path("data/routing_log.sqlite")
LOG_PATH_ENV = "SWITCHBOARD_ROUTING_LOG"

# The ledger reader fetches up to this many rows; a deployment log is bounded
# by the number of requests served, so this is far above any real count.
_ALL_ROWS_LIMIT = 1_000_000

Clock = Callable[[], float]

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="10">
<title>switchboard dashboard</title>
<style>
__CSS__
</style>
</head>
<body>
<h1>switchboard dashboard</h1>
<section id="requests">
<h2>Requests</h2>
<p id="req-1h">Requests last 1h: __REQ_1H__</p>
<p id="req-24h">Requests last 24h: __REQ_24H__</p>
</section>
<section id="models">
<h2>Models</h2>
<table>
<thead>
<tr><th>model</th><th>requests</th><th>avg latency (ms)</th><th>success rate</th></tr>
</thead>
<tbody>
__MODELS_ROWS__
</tbody>
</table>
</section>
<section id="classes">
<h2>Classes</h2>
<table>
<thead><tr><th>class</th><th>requests</th></tr></thead>
<tbody>
__CLASSES_ROWS__
</tbody>
</table>
</section>
<section id="breakers">
<h2>Breakers</h2>
<table>
<thead><tr><th>provider</th><th>state</th></tr></thead>
<tbody>
__BREAKERS_ROWS__
</tbody>
</table>
</section>
<section id="spend">
<h2>Spend today</h2>
<p id="spend-today">Spend today: __SPEND__ USD</p>
</section>
<section id="auth">
<h2>Auth mode</h2>
<p id="auth-mode">Auth mode: __AUTH_MODE__</p>
</section>
<script>
const DASHBOARD_DATA = __DATA__;
(function () {
  var data = DASHBOARD_DATA;
  function setText(id, text) {
    var el = document.getElementById(id);
    if (el) { el.textContent = text; }
  }
  setText('req-1h', 'Requests last 1h: ' + data.requests_last_1h);
  setText('req-24h', 'Requests last 24h: ' + data.requests_last_24h);
  setText('spend-today', 'Spend today: ' + data.spend_today.toFixed(4) + ' USD');
  setText('auth-mode', 'Auth mode: ' + data.auth_mode);
})();
</script>
</body>
</html>
"""

_CSS = """\
body {
  font-family: system-ui, sans-serif;
  margin: 2rem;
  color: #111;
}
h1 {
  font-size: 1.5rem;
}
table {
  border-collapse: collapse;
  margin-top: 0.5rem;
}
th, td {
  border: 1px solid #ccc;
  padding: 0.25rem 0.5rem;
  text-align: left;
}
th {
  background: #f2f2f2;
}
"""


def resolve_log_path() -> Path:
    """The routing log path: the env override, else the default location."""
    override = os.environ.get(LOG_PATH_ENV)
    if override:
        return Path(override)
    return DEFAULT_LOG_PATH


def load_rows(log_path: Path | str | None = None) -> list[Row]:
    """Read every routing row; a missing or unreadable log yields ``[]``.

    The file is only opened when it exists, so a missing log never creates
    one. An unreadable or non-ledger file is treated as no rows (the
    dashboard renders zeros rather than failing).
    """
    path = resolve_log_path() if log_path is None else Path(log_path)
    if not path.is_file():
        return []
    try:
        log = RoutingLog(path)
    except (OSError, sqlite3.Error):
        return []
    try:
        return log.recent(_ALL_ROWS_LIMIT)
    except (OSError, sqlite3.Error):
        return []
    finally:
        log.close()


def _resolve_now(now: Clock | float) -> float:
    current = now() if callable(now) else now
    return float(current)


def breaker_state_label(
    state: BreakerState,
    now: float,
    *,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
) -> str:
    """Map a breaker state to the dashboard label: healthy/open/degraded.

    An ``open`` breaker whose cooldown has elapsed resolves to ``half-open``
    (degraded); an unexpired ``open`` stays open.
    """
    resolved = breaker_transition(
        state,
        now=now,
        failure_threshold=failure_threshold,
        cooldown_s=cooldown_s,
    )
    if resolved.mode == "open":
        return "open"
    if resolved.mode == "half-open":
        return "degraded"
    return "healthy"


def build_dashboard_data(
    rows: Iterable[Row],
    *,
    providers: Sequence[Provider],
    breaker_states: Mapping[str, BreakerState],
    auth_mode: str,
    now: Clock | float,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
) -> dict[str, Any]:
    """Aggregate routing rows into the dashboard snapshot."""
    current = _resolve_now(now)
    row_list = list(rows)

    cutoff_1h = current - 3600.0
    cutoff_24h = current - 86400.0
    requests_last_1h = sum(1 for row in row_list if row.ts >= cutoff_1h)
    requests_last_24h = sum(1 for row in row_list if row.ts >= cutoff_24h)
    day_start = current - (current % 86400.0)
    spend_today = float(sum(row.cost_usd for row in row_list if row.ts >= day_start))

    model_names: list[str] = [provider.name for provider in providers]
    for row in row_list:
        if row.chosen_provider not in model_names:
            model_names.append(row.chosen_provider)

    models: list[dict[str, Any]] = []
    for name in model_names:
        group = [row for row in row_list if row.chosen_provider == name]
        requests = len(group)
        if requests:
            avg_latency_ms = sum(row.latency_ms for row in group) / requests
            ok_count = sum(1 for row in group if row.outcome == "ok")
            success_rate = ok_count / requests
        else:
            avg_latency_ms = 0.0
            success_rate = 0.0
        models.append(
            {
                "model": name,
                "requests": requests,
                "avg_latency_ms": avg_latency_ms,
                "success_rate": success_rate,
            }
        )

    classes: list[dict[str, Any]] = []
    for klass in sorted(CAPABILITY_CLASSES):
        count = sum(1 for row in row_list if row.klass == klass)
        classes.append({"class": klass, "requests": count})

    provider_names = list(dict.fromkeys([*(p.name for p in providers), *breaker_states]))
    breakers: list[dict[str, Any]] = []
    for name in provider_names:
        state = breaker_states.get(name, BreakerState())
        breakers.append(
            {
                "provider": name,
                "state": breaker_state_label(
                    state,
                    current,
                    failure_threshold=failure_threshold,
                    cooldown_s=cooldown_s,
                ),
            }
        )

    return {
        "auth_mode": auth_mode,
        "requests_last_1h": requests_last_1h,
        "requests_last_24h": requests_last_24h,
        "models": models,
        "classes": classes,
        "breakers": breakers,
        "spend_today": spend_today,
    }


def collect_dashboard_data(
    log_path: Path | str | None = None,
    *,
    providers: Sequence[Provider],
    breaker_states: Mapping[str, BreakerState],
    auth_mode: str,
    now: Clock | float,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
) -> dict[str, Any]:
    """Load the routing log (if any) and aggregate the snapshot."""
    rows = load_rows(log_path)
    return build_dashboard_data(
        rows,
        providers=providers,
        breaker_states=breaker_states,
        auth_mode=auth_mode,
        now=now,
        failure_threshold=failure_threshold,
        cooldown_s=cooldown_s,
    )


def _model_rows(models: Sequence[Mapping[str, Any]]) -> list[str]:
    rows: list[str] = []
    for entry in models:
        rows.append(
            "<tr>"
            f"<td>{escape(str(entry['model']))}</td>"
            f"<td>{int(entry['requests'])}</td>"
            f"<td>{float(entry['avg_latency_ms']):.1f}</td>"
            f"<td>{float(entry['success_rate']):.0%}</td>"
            "</tr>"
        )
    return rows


def _class_rows(classes: Sequence[Mapping[str, Any]]) -> list[str]:
    rows: list[str] = []
    for entry in classes:
        rows.append(
            f"<tr><td>{escape(str(entry['class']))}</td><td>{int(entry['requests'])}</td></tr>"
        )
    return rows


def _breaker_rows(breakers: Sequence[Mapping[str, Any]]) -> list[str]:
    rows: list[str] = []
    for entry in breakers:
        rows.append(
            "<tr>"
            f"<td>{escape(str(entry['provider']))}</td>"
            f"<td>{escape(str(entry['state']))}</td>"
            "</tr>"
        )
    return rows


def render_dashboard_html(data: Mapping[str, Any]) -> str:
    """Render the single self-contained HTML page for a snapshot."""
    models = data.get("models") or []
    classes = data.get("classes") or []
    breakers = data.get("breakers") or []
    replacements = {
        "__CSS__": _CSS,
        "__REQ_1H__": str(data.get("requests_last_1h", 0)),
        "__REQ_24H__": str(data.get("requests_last_24h", 0)),
        "__MODELS_ROWS__": "\n".join(_model_rows(models)),
        "__CLASSES_ROWS__": "\n".join(_class_rows(classes)),
        "__BREAKERS_ROWS__": "\n".join(_breaker_rows(breakers)),
        "__SPEND__": f"{float(data.get('spend_today', 0.0)):.4f}",
        "__AUTH_MODE__": str(data.get("auth_mode", "")),
        "__DATA__": json.dumps(data),
    }
    html = _HTML_TEMPLATE
    for token, value in replacements.items():
        html = html.replace(token, value)
    return html
