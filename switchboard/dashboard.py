"""PLAN 9.1 — built-in read-only dashboard.

The dashboard reads the JSON-lines request log (one JSON object per
served request, written by the hub's request logger; the path comes from
``SWITCHBOARD_LOG_FILE``, defaulting to ``server.log`` in the cwd) plus
the breaker states, and renders one aggregate snapshot. Two surfaces
expose the same data: ``GET /dashboard`` serves a single self-contained
HTML page (inline CSS/JS only, no external assets) and
``GET /dashboard/stats`` serves the same snapshot as JSON.

Design rules, following the rest of the codebase:

* stdlib only; every clock is injected (a clock callable or a fixed epoch).
* A missing or unreadable log renders zeros, never an error.
* Malformed log lines are skipped, never fatal.
* No credentials, hashes, request ids, or user identifiers are ever included;
  only counts and routing facts.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any

from switchboard.availability import BreakerState, breaker_transition
from switchboard.providers import CAPABILITY_CLASSES, Provider
from switchboard.routing_log import OUTCOMES

LOG_PATH_ENV = "SWITCHBOARD_LOG_FILE"
DEFAULT_LOG_PATH = Path("server.log")

Clock = Callable[[], float]

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="10">
<title>switchboard — router console</title>
<style>
__CSS__
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <span class="dot"></span>SWITCHBOARD<span class="sep">//</span>ROUTER CONSOLE
  </div>
  <div class="sub">router.lampless.cn &middot; auto-refresh 10s</div>
</header>
<main>
<section class="kpis">
  <div class="kpi">
    <div class="kpi-label">24H REQUESTS</div>
    <div class="kpi-value" id="req-24h">__REQ_24H__</div>
  </div>
  <div class="kpi">
    <div class="kpi-label">1H REQUESTS</div>
    <div class="kpi-value" id="req-1h">__REQ_1H__</div>
  </div>
  <div class="kpi">
    <div class="kpi-label">SPEND TODAY</div>
    <div class="kpi-value" id="spend-today">__SPEND__ USD</div>
  </div>
  <div class="kpi">
    <div class="kpi-label">AUTH MODE</div>
    <div class="kpi-value small" id="auth-mode">__AUTH_MODE__</div>
  </div>
</section>
<section class="panel">
  <h2>MODELS</h2>
  <table class="grid">
    <thead>
      <tr><th>model</th><th>requests</th><th>avg latency</th><th>success</th><th>share</th></tr>
    </thead>
    <tbody>__MODELS_ROWS__</tbody>
  </table>
</section>
<section class="panel">
  <h2>BREAKERS</h2>
  <table class="grid breakers">
    <thead><tr><th>provider</th><th>state</th></tr></thead>
    <tbody>__BREAKERS_ROWS__</tbody>
  </table>
</section>
<section class="panel">
  <h2>CLASSES</h2>
  <div class="chips" id="classes">__CLASSES_ROWS__</div>
</section>
</main>
<footer class="foot">self-hosted &middot; read-only &middot; no secrets rendered</footer>
<script>
const DASHBOARD_DATA = __DATA__;
(function () {
  var data = DASHBOARD_DATA;
  function setText(id, text) {
    var el = document.getElementById(id);
    if (el) { el.textContent = text; }
  }
  setText('req-1h', String(data.requests_last_1h));
  setText('req-24h', String(data.requests_last_24h));
  setText('spend-today', data.spend_today.toFixed(4) + ' USD');
  setText('auth-mode', data.auth_mode);
  var total = data.requests_last_24h || 0;
  document.querySelectorAll('table.grid tbody tr').forEach(function (row) {
    var cells = row.querySelectorAll('td');
    if (cells.length === 4) {
      var n = parseInt(cells[1].textContent, 10) || 0;
      var pct = total > 0 ? Math.round((n / total) * 100) : 0;
      var bar = document.createElement('td');
      bar.className = 'share';
      var track = document.createElement('div');
      track.className = 'track';
      var fill = document.createElement('div');
      fill.className = 'fill';
      fill.style.width = pct + '%';
      track.appendChild(fill);
      bar.appendChild(track);
      row.appendChild(bar);
    }
  });
  document.querySelectorAll('table.breakers tbody td:nth-child(2)').forEach(function (cell) {
    var s = cell.textContent.trim().toLowerCase();
    cell.className = 'pill ' + (s === 'healthy' ? 'ok' : s === 'open' ? 'bad' : 'warn');
  });
})();
</script>
</body>
</html>
"""

_CSS = """\
:root {
  --ink: #0e1116;
  --panel: #141a22;
  --line: #242e3a;
  --text: #d7dee8;
  --dim: #7d8a9c;
  --coral: #ff6b52;
  --lime: #a3e635;
  --amber: #f0b429;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--ink);
  color: var(--text);
  font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
  font-size: 14px;
}
.topbar {
  border-bottom: 1px solid var(--line);
  padding: 1rem 2rem;
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 1rem;
  flex-wrap: wrap;
}
.brand {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.95rem;
  letter-spacing: 0.14em;
  font-weight: 600;
}
.brand .dot {
  display: inline-block;
  width: 8px; height: 8px;
  border-radius: 50%;
  background: var(--coral);
  margin-right: 0.6em;
  animation: pulse 2s infinite;
}
@keyframes pulse { 50% { opacity: 0.35; } }
.brand .sep { color: var(--coral); margin: 0 0.35em; }
.sub {
  font-family: ui-monospace, monospace;
  font-size: 0.7rem;
  letter-spacing: 0.12em;
  color: var(--dim);
  text-transform: uppercase;
}
main { max-width: 980px; margin: 0 auto; padding: 2rem 1rem 4rem; }
.kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 1px;
  background: var(--line);
  border: 1px solid var(--line);
  margin-bottom: 1.5rem;
}
.kpi {
  background: var(--panel);
  padding: 1rem 1.25rem;
}
.kpi-label {
  font-family: ui-monospace, monospace;
  font-size: 0.65rem;
  letter-spacing: 0.16em;
  color: var(--dim);
  margin-bottom: 0.5rem;
}
.kpi-value {
  font-family: ui-monospace, monospace;
  font-size: 1.7rem;
  font-weight: 600;
  color: var(--text);
}
.kpi-value.small { font-size: 1.05rem; }
.panel {
  border: 1px solid var(--line);
  background: var(--panel);
  padding: 1.25rem 1.5rem;
  margin-bottom: 1.5rem;
}
.panel h2 {
  font-family: ui-monospace, monospace;
  font-size: 0.7rem;
  letter-spacing: 0.18em;
  color: var(--dim);
  font-weight: 600;
  margin: 0 0 1rem;
}
table.grid {
  width: 100%;
  border-collapse: collapse;
  font-family: ui-monospace, monospace;
  font-size: 0.8rem;
}
table.grid th {
  text-align: left;
  font-weight: 500;
  color: var(--dim);
  letter-spacing: 0.08em;
  text-transform: uppercase;
  font-size: 0.65rem;
  border-bottom: 1px solid var(--line);
  padding: 0 0.75rem 0.6rem;
}
table.grid td {
  padding: 0.5rem 0.75rem;
  border-bottom: 1px solid var(--line);
  white-space: nowrap;
}
table.grid tbody tr:last-child td { border-bottom: none; }
td.share { width: 24%; }
.track {
  background: #1b232e;
  border-radius: 2px;
  height: 6px;
  overflow: hidden;
}
.fill {
  background: var(--coral);
  height: 100%;
  border-radius: 2px;
}
.pill {
  display: inline-block;
  padding: 0.1rem 0.6rem;
  border-radius: 2px;
  font-size: 0.7rem;
  letter-spacing: 0.1em;
  text-transform: uppercase;
  border: 1px solid transparent;
}
.pill.ok { color: var(--lime); border-color: var(--lime); }
.pill.bad { color: var(--coral); border-color: var(--coral); }
.pill.warn { color: var(--amber); border-color: var(--amber); }
.chips { display: flex; flex-wrap: wrap; gap: 0.5rem; }
.chip {
  font-family: ui-monospace, monospace;
  font-size: 0.8rem;
  border: 1px solid var(--line);
  border-radius: 3px;
  padding: 0.35rem 0.75rem;
  background: #1b232e;
}
.chip .k { color: var(--text); }
.chip .v { color: var(--dim); margin-left: 0.6em; }
.foot {
  border-top: 1px solid var(--line);
  font-family: ui-monospace, monospace;
  font-size: 0.65rem;
  letter-spacing: 0.14em;
  color: var(--dim);
  text-transform: uppercase;
  padding: 1rem 2rem;
  text-align: center;
}
"""


@dataclass(frozen=True)
class RequestRecord:
    """One kept JSON-lines request record.

    Only the fields the dashboard aggregates survive parsing: ``ts``,
    ``klass``, the chosen model (``chosen_model``, kept as ``model``),
    ``latency_ms``, ``outcome`` and ``spend_usd``. Request ids and every
    credential-shaped field are dropped here, never carried forward.
    """

    ts: float
    klass: str
    model: str
    latency_ms: float
    outcome: str
    spend_usd: float


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def parse_request_record(raw: object) -> RequestRecord | None:
    """Parse one log line's JSON value; ``None`` when the line is skipped.

    A record is kept only when it is a JSON object with a usable
    ``chosen_model`` (the model the request was routed to) and valid
    ``ts``, ``klass``, ``latency_ms`` and ``outcome``; ``spend_usd``
    defaults to ``0.0`` when absent.
    """
    if not isinstance(raw, Mapping):
        return None
    model = raw.get("chosen_model")
    if not isinstance(model, str) or not model.strip():
        return None
    ts = _finite_number(raw.get("ts"))
    if ts is None:
        return None
    klass = raw.get("klass")
    if not isinstance(klass, str) or klass not in CAPABILITY_CLASSES:
        return None
    latency_ms = _finite_number(raw.get("latency_ms"))
    if latency_ms is None or latency_ms < 0.0:
        return None
    outcome = raw.get("outcome")
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        return None
    spend_usd = _finite_number(raw.get("spend_usd", 0.0))
    if spend_usd is None or spend_usd < 0.0:
        return None
    return RequestRecord(
        ts=ts,
        klass=klass,
        model=model,
        latency_ms=latency_ms,
        outcome=outcome,
        spend_usd=spend_usd,
    )


def resolve_log_path() -> Path:
    """The request-log path: the env override, else ``server.log``."""
    override = os.environ.get(LOG_PATH_ENV)
    if override:
        return Path(override)
    return DEFAULT_LOG_PATH


def load_rows(log_path: Path | str | None = None) -> list[RequestRecord]:
    """Read every kept request record from the JSON-lines log.

    A missing or unreadable file yields ``[]``. Each line is parsed as
    JSON; blank lines and lines that are not JSON objects, or that fail
    :func:`parse_request_record`, are skipped.
    """
    path = resolve_log_path() if log_path is None else Path(log_path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    records: list[RequestRecord] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        record = parse_request_record(raw)
        if record is not None:
            records.append(record)
    return records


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
    records: Iterable[RequestRecord],
    *,
    providers: Sequence[Provider],
    breaker_states: Mapping[str, BreakerState],
    auth_mode: str,
    now: Clock | float,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
) -> dict[str, Any]:
    """Aggregate request records into the dashboard snapshot."""
    current = _resolve_now(now)
    record_list = list(records)

    cutoff_1h = current - 3600.0
    cutoff_24h = current - 86400.0
    requests_last_1h = sum(1 for record in record_list if record.ts >= cutoff_1h)
    requests_last_24h = sum(1 for record in record_list if record.ts >= cutoff_24h)
    day_start = current - (current % 86400.0)
    spend_today = float(sum(record.spend_usd for record in record_list if record.ts >= day_start))

    # Models: the configured models (provider order, then model order),
    # then any model seen in the log.
    model_names: list[str] = []
    for provider in providers:
        for model in provider.models:
            if model.name not in model_names:
                model_names.append(model.name)
    for record in record_list:
        if record.model not in model_names:
            model_names.append(record.model)

    models: list[dict[str, Any]] = []
    for name in model_names:
        group = [record for record in record_list if record.model == name]
        requests = len(group)
        if requests:
            avg_latency_ms = sum(record.latency_ms for record in group) / requests
            ok_count = sum(1 for record in group if record.outcome == "ok")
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
        count = sum(1 for record in record_list if record.klass == klass)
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
    """Load the request log (if any) and aggregate the snapshot."""
    records = load_rows(log_path)
    return build_dashboard_data(
        records,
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
            f'<span class="chip"><span class="k">{escape(str(entry["class"]))}</span>'
            f'<span class="v">{int(entry["requests"])}</span></span>'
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
