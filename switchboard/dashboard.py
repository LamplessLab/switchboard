"""PLAN 9.1 — built-in read-only dashboard.

The dashboard reads the JSON-lines request log (the file behind
:mod:`switchboard.logging`, one JSON object per request) plus the breaker
states, and renders one aggregate snapshot. Two surfaces expose the same data:
``GET /dashboard`` serves a single self-contained HTML page (inline CSS/JS only,
no external assets) and ``GET /dashboard/stats`` serves the same snapshot as
JSON.

Design rules, following the rest of the codebase:

* stdlib only; every clock is injected (a clock callable or a fixed epoch).
* A missing or unreadable log renders zeros, never an error, and is never
  created or opened for writing.
* Malformed, non-object, or invalid log lines are skipped, never fatal.
* No credentials, hashes, request ids, or user identifiers are ever included;
  only counts and routing facts.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from html import escape
from pathlib import Path
from typing import Any

from switchboard.availability import BreakerState, breaker_transition
from switchboard.providers import CAPABILITY_CLASSES, Provider
from switchboard.routing_log import Row

DEFAULT_LOG_PATH = Path("data/routing_log.jsonl")
LOG_PATH_ENV = "SWITCHBOARD_ROUTING_LOG"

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
    """The request log path: the env override, else the default location."""
    override = os.environ.get(LOG_PATH_ENV)
    if override:
        return Path(override)
    return DEFAULT_LOG_PATH


def _as_number(value: object) -> float | None:
    """A finite float from a JSON number, or ``None`` for anything else.

    Booleans are rejected (``bool`` is an ``int`` subclass); non-finite values
    are rejected so a NaN/inf line never poisons an aggregate.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _row_from_mapping(data: Mapping[str, object]) -> Row | None:
    """Map one parsed log object onto a :class:`Row`, or ``None`` if unusable.

    The dashboard aggregates routing facts only; ``request_id`` and any other
    identifier are deliberately dropped (never stored on the row). A line is
    unusable — and skipped fail-closed — when a required field is missing or
    invalid, or when it carries no usable ``ts`` (the aggregation windows and
    spend-today bucket are all timestamp-driven, matching the sqlite ledger
    where ``ts`` was ``NOT NULL``).
    """
    klass = data.get("klass")
    if not isinstance(klass, str) or klass not in CAPABILITY_CLASSES:
        return None

    chosen_model = data.get("chosen_model")
    if not isinstance(chosen_model, str) or not chosen_model.strip():
        chosen_model = data.get("chosen_provider")
    if not isinstance(chosen_model, str) or not chosen_model.strip():
        return None

    latency_ms = _as_number(data.get("latency_ms"))
    if latency_ms is None or latency_ms < 0.0:
        return None

    outcome = data.get("outcome")
    if not isinstance(outcome, str) or not outcome.strip():
        return None

    ts = _as_number(data.get("ts"))
    if ts is None:
        return None

    spend = data.get("spend_usd")
    if spend is None:
        spend = data.get("cost_usd")
    cost_usd = _as_number(spend)
    if cost_usd is None or cost_usd < 0.0:
        return None

    return Row(
        id=0,
        ts=ts,
        request_id="",
        klass=klass,
        chosen_provider=chosen_model,
        latency_ms=latency_ms,
        fallback_chain=(),
        cost_usd=cost_usd,
        outcome=outcome,
        quality=None,
    )


def load_rows(log_path: Path | str | None = None) -> list[Row]:
    """Read every request row from the JSON-lines log; a missing log yields ``[]``.

    The file is only read when it exists, so a missing log never creates one.
    An unreadable file, a blank line, or a line that is not a JSON object with
    usable routing facts is skipped — never fatal — so the dashboard renders
    zeros (or the valid subset) rather than failing.
    """
    path = resolve_log_path() if log_path is None else Path(log_path)
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[Row] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, Mapping):
            continue
        row = _row_from_mapping(raw)
        if row is not None:
            rows.append(row)
    return rows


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
