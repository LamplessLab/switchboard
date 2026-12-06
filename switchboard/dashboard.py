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
from switchboard.price_overrides import load_overrides
from switchboard.providers import CAPABILITY_CLASSES, Provider
from switchboard.routing_log import OUTCOMES

LOG_PATH_ENV = "SWITCHBOARD_LOG_FILE"
DEFAULT_LOG_PATH = Path("server.log")

RECENT_REQUEST_LIMIT = 50

Clock = Callable[[], float]

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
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
  <div class="right">
    <span class="clock" id="clock">--:--:--</span>
    <span class="sub">router.lampless.cn</span>
    <button class="refresh-btn" id="refresh-btn" type="button">Refresh</button>
  </div>
</header>
<main>
<section class="kpis">
  <div class="kpi orange">
    <div class="kpi-label">TOTAL RUNS &middot; 24H</div>
    <div class="kpi-value" id="req-24h">__REQ_24H__</div>
    <svg class="spark" id="spark-24h" viewBox="0 0 100 24" preserveAspectRatio="none"></svg>
  </div>
  <div class="kpi orange">
    <div class="kpi-label">RUNS &middot; 1H</div>
    <div class="kpi-value" id="req-1h">__REQ_1H__</div>
    <svg class="spark" id="spark-1h" viewBox="0 0 100 24" preserveAspectRatio="none"></svg>
  </div>
  <div class="kpi violet">
    <div class="kpi-label">TOTAL TOKENS &middot; 24H</div>
    <div class="kpi-value" id="tokens-24h">0</div>
    <div class="kpi-note" id="tokens-split">in 0 &middot; out 0</div>
  </div>
  <div class="kpi green">
    <div class="kpi-label">SUCCESS RATE</div>
    <div class="kpi-value" id="success-rate">—</div>
    <div class="kpi-note" id="auth-mode">__AUTH_MODE__</div>
  </div>
  <div class="kpi violet">
    <div class="kpi-label">SPEND TODAY</div>
    <div class="kpi-value" id="spend-today">__SPEND__</div>
    <div class="segbar orange kpi-seg" id="spend-seg"></div>
    <div class="kpi-note">USD estimated &middot; ceiling $50 / 24h</div>
  </div>
</section>
<section class="charts">
  <div class="panel chart-wide">
    <h2><span class="slashes">//</span>REQUESTS OVER TIME <span class="hint">24h &middot; hourly</span></h2>
    <div class="chart-box"><div id="line-chart"></div></div>
    <div class="chart-legend" id="line-legend"></div>
  </div>
  <div class="panel chart-narrow">
    <h2><span class="slashes">//</span>MODEL SHARE <span class="hint">24h traffic</span></h2>
    <div class="donut-box">
      <svg id="donut" viewBox="0 0 140 140"></svg>
      <div class="donut-center">
        <div class="dc-value" id="donut-total">__REQ_24H__</div>
        <div class="dc-label">requests</div>
      </div>
    </div>
    <div class="donut-legend" id="donut-legend"></div>
  </div>
</section>
<section class="panel">
  <h2><span class="slashes">//</span>BREAKERS <span class="hint">per upstream</span></h2>
  <div class="breaker-grid" id="breaker-grid"></div>
</section>
<section class="panel">
  <h2><span class="slashes">//</span>TOP MODELS <span class="hint">by 24h requests</span></h2>
  <div id="top-models"></div>
</section>
<section class="panel">
  <h2><span class="slashes">//</span>CALL HISTORY <span class="hint">last 50 requests</span></h2>
  <div class="hist-box" id="call-history"></div>
</section>
<section class="panel prices-panel">
  <h2><span class="slashes">//</span>PRICE OVERRIDES <span class="hint">USD per 1M tokens · user-set</span></h2>
  <div id="overrides-list"></div>
  <form id="price-form" class="price-form">
    <input id="po-model" type="text" placeholder="model (vendor/Name)" autocomplete="off">
    <input id="po-in" type="number" step="any" min="0" placeholder="in $/M">
    <input id="po-out" type="number" step="any" min="0" placeholder="out $/M">
    <button type="submit" id="po-save">SAVE</button>
  </form>
  <div class="form-note" id="po-status"></div>
</section>
<section class="panel">
  <h2><span class="slashes">//</span>CLASSES</h2>
  <div class="chips" id="classes">__CLASSES_ROWS__</div>
</section>
</main>
<footer class="foot">self-hosted &middot; manual refresh &middot; no secrets rendered</footer>
<script>
const DASHBOARD_DATA = __DATA__;
(function () {
  var NS = "http" + "://www.w3.org/2000/svg";
  function el(tag, attrs, text) {
    var node = document.createElementNS(NS, tag);
    for (var key in attrs || {}) { node.setAttribute(key, attrs[key]); }
    if (text !== undefined) { node.textContent = text; }
    return node;
  }
  function fmtHour(ts) {
    var d = new Date(ts * 1000);
    return String(d.getHours()).padStart(2, "0") + ":00";
  }
  function fmtMs(ms) {
    return ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : Math.round(ms) + "ms";
  }
  function fmtTok(n) {
    n = Number(n) || 0;
    if (n >= 1000000) { return (n / 1000000).toFixed(2) + "M"; }
    if (n >= 1000) { return (n / 1000).toFixed(1) + "k"; }
    return String(n);
  }
  var data = DASHBOARD_DATA;

  function setText(id, text) {
    var node = document.getElementById(id);
    if (node) { node.textContent = text; }
  }
  setText("req-1h", String(data.requests_last_1h));
  setText("req-24h", String(data.requests_last_24h));
  setText("spend-today", data.spend_today.toFixed(4) + " USD");
  setText("auth-mode", data.auth_mode);
  setText("tokens-24h", fmtTok(data.tokens_total_24h));
  setText("tokens-split", "in " + fmtTok(data.tokens_in_24h) + " \u00b7 out " + fmtTok(data.tokens_out_24h));

  var series = data.series_24h || [];
  var total = data.requests_last_24h || 0;
  var okCount = 0, allCount = 0;
  series.forEach(function (b) {
    allCount += b.requests;
    okCount += Math.round(b.requests * b.success_rate);
  });
  setText("success-rate", allCount ? Math.round((okCount / allCount) * 100) + "%" : "—");

  // Spend-vs-ceiling segmented bar (Command Code usage-limit style).
  (function () {
    var seg = document.getElementById("spend-seg");
    if (!seg) { return; }
    var CEILING = 50;
    var pct = Math.min(100, (Number(data.spend_today) || 0) / CEILING * 100);
    var n = 20, lit = Math.round(pct / 100 * n), html = "";
    for (var i = 0; i < n; i++) {
      html += "<span class='seg" + (i < lit ? " fill" : "") + "'></span>";
    }
    seg.innerHTML = html;
  })();

  function segbar(pct, n) {
    n = n || 20;
    var lit = Math.round((pct / 100) * n), html = "";
    for (var i = 0; i < n; i++) {
      html += "<span class='seg" + (i < lit ? " fill" : "") + "'></span>";
    }
    return "<span class='segbar'>" + html + "</span>";
  }

  function sparkline(svgId, values, color) {
    var svg = document.getElementById(svgId);
    if (!svg || !values.length) { return; }
    var max = Math.max.apply(null, values.concat([1]));
    var n = values.length;
    var slot = 100 / n;
    values.forEach(function (v, i) {
      var h = Math.max(0.6, (v / max) * 20);
      svg.appendChild(el("rect", {
        x: (i * slot + slot * 0.12).toFixed(2),
        y: (23.5 - h).toFixed(2),
        width: (slot * 0.62).toFixed(2),
        height: h.toFixed(2),
        rx: "0.5",
        fill: v ? color : "#e5e7eb"
      }));
    });
  }
  sparkline("spark-24h", series.map(function (b) { return b.requests; }), "#f97316");
  var last12 = series.slice(-12).map(function (b) { return b.requests; });
  var oneH = last12.length > 1
    ? last12
    : series.map(function (b) { return b.requests; });
  sparkline("spark-1h", oneH, "#f97316");

  // Requests-over-time line chart with hover tooltip.
  (function () {
    var box = document.getElementById("line-chart");
    if (!box || !series.length) { return; }
    var W = 720, H = 220, P = 34;
    var svg = el("svg", { viewBox: "0 0 " + W + " " + H, width: "100%" });
    var maxV = Math.max.apply(null, series.map(function (b) { return b.requests; }).concat([1]));
    function X(i) { return P + (i / (series.length - 1)) * (W - 2 * P); }
    function Y(v) { return H - P - (v / maxV) * (H - 2 * P); }
    var linePts = series.map(function (b, i) { return X(i) + "," + Y(b.requests); }).join(" ");
    var areaD = "M" + X(0) + "," + (H - P) + " L" + linePts.replace(/ /g, " L") +
      " L" + X(series.length - 1) + "," + (H - P) + " Z";
    svg.appendChild(el("path", { d: areaD, fill: "rgba(124,58,237,0.07)" }));
    svg.appendChild(el("polyline", {
      points: linePts, fill: "none", stroke: "#7c3aed",
      "stroke-width": "2", "stroke-linejoin": "round"
    }));
    [0, 6, 12, 18, 23].forEach(function (i) {
      svg.appendChild(el("text", {
        x: X(i), y: H - 10, "text-anchor": "middle",
        fill: "#9ca3af", "font-size": "10",
        "font-family": "Inter, ui-sans-serif, sans-serif"
      }, fmtHour(series[i].ts)));
      svg.appendChild(el("line", {
        x1: X(i), y1: P, x2: X(i), y2: H - P,
        stroke: "#eef2f7", "stroke-width": "1"
      }));
    });
    [0.25, 0.5, 0.75, 1].forEach(function (f) {
      svg.appendChild(el("line", {
        x1: P, y1: Y(maxV * f), x2: W - P, y2: Y(maxV * f),
        stroke: "#f1f5f9", "stroke-width": "1"
      }));
      svg.appendChild(el("text", {
        x: P - 6, y: Y(maxV * f) + 3, "text-anchor": "end",
        fill: "#9ca3af", "font-size": "9",
        "font-family": "Inter, ui-sans-serif, sans-serif"
      }, String(Math.round(maxV * f))));
    });
    var tip = document.createElement("div");
    tip.className = "tip";
    box.appendChild(tip);
    series.forEach(function (b, i) {
      var dot = el("circle", {
        cx: X(i), cy: Y(b.requests), r: "3",
        fill: b.requests ? "#7c3aed" : "#e5e7eb",
        stroke: "#ffffff", "stroke-width": "1.5"
      });
      dot.addEventListener("mouseenter", function (e) {
        tip.innerHTML = "<b>" + fmtHour(b.ts) + "</b><br>" + b.requests +
          " req &middot; " + (b.requests ? fmtMs(b.avg_latency_ms) : "—") +
          " avg &middot; " + Math.round(b.success_rate * 100) + "% ok";
        var rect = box.getBoundingClientRect();
        tip.style.left = Math.min(e.clientX - rect.left + 12, rect.width - 170) + "px";
        tip.style.top = (e.clientY - rect.top - 8) + "px";
        tip.style.opacity = "1";
      });
      dot.addEventListener("mouseleave", function () { tip.style.opacity = "0"; });
      svg.appendChild(dot);
    });
    box.appendChild(svg);
    var legend = document.getElementById("line-legend");
    if (legend) {
      legend.innerHTML =
        "<span><i style=\'background:#7c3aed\'></i>requests</span>" +
        "<span class=\'dim\'>avg latency " +
        (total ? fmtMs(series.reduce(function (a, b) {
          return a + (b.requests ? b.avg_latency_ms : 0);
        }, 0) / total) : "—") + "</span>";
    }
  })();

  // Model-share donut chart.
  (function () {
    var svg = document.getElementById("donut");
    if (!svg) { return; }
    var entries = (data.models || []).filter(function (m) { return m.requests > 0; })
      .sort(function (a, b) { return b.requests - a.requests; });
    if (!entries.length) {
      svg.appendChild(el("circle", {
        cx: 70, cy: 70, r: 54, fill: "none",
        stroke: "#e5e7eb", "stroke-width": 16,
      }));
      return;
    }
    var R = 54, C = 2 * Math.PI * R;
    var COLORS = [
      "#7c3aed", "#a78bfa", "#c4b5fd", "#8b5cf6", "#6d28d9",
      "#f97316", "#fb923c", "#fdba74", "#10b981", "#34d399",
      "#38bdf8", "#f472b6", "#f59e0b", "#94a3b8", "#cbd5e1",
    ];
    var offset = 0;
    entries.forEach(function (m, i) {
      var frac = m.requests / total;
      svg.appendChild(el("circle", {
        cx: 70, cy: 70, r: R, fill: "none",
        stroke: COLORS[i % COLORS.length], "stroke-width": 16,
        "stroke-dasharray": (frac * C).toFixed(2) + " " + C.toFixed(2),
        "stroke-dashoffset": (-offset * C).toFixed(2),
        transform: "rotate(-90 70 70)"
      }));
      offset += frac;
    });
    var legend = document.getElementById("donut-legend");
    if (legend) {
      legend.innerHTML = entries.slice(0, 8).map(function (m, i) {
        return "<div class='dl-row'>" +
          "<span class=\'dl-dot\' style=\'background:" + COLORS[i % COLORS.length] + "\'></span>" +
          "<span class=\'dl-name\' title=\'" + m.model + "\'>" + m.model + "</span>" +
          "<span class=\'dl-n\'>" + m.requests + "</span>" +
          "<span class=\'dl-p\'>" + Math.round(m.requests / total * 100) + "%</span></div>";
      }).join("");
    }
  })();

  // Breaker status cards.
  (function () {
    var grid = document.getElementById("breaker-grid");
    if (!grid) { return; }
    grid.innerHTML = (data.breakers || []).map(function (b) {
      var state = String(b.state).toLowerCase();
      var cls = state === "healthy" ? "ok" : state === "open" ? "bad" : "warn";
      return "<div class=\'bcard " + cls + "\'>" +
        "<span class=\'bring\'></span>" +
        "<span class=\'bname\' title=\'" + b.provider + "\'>" + b.provider + "</span>" +
        "<span class=\'bstate\'>" + state + "</span></div>";
    }).join("");
  })();

  // Top-models breakdown — Command Code style rows with segmented share bars.
  (function () {
    var box = document.getElementById("top-models");
    if (!box) { return; }
    var entries = (data.models || []).filter(function (m) { return m.requests > 0; })
      .sort(function (a, b) { return b.requests - a.requests; }).slice(0, 10);
    if (!entries.length) {
      box.innerHTML = "<div class='empty'>no routed requests in the last 24h</div>";
      return;
    }
    var head = "<div class='trow-head'>" +
      "<span>Model</span><span style='text-align:right'>Runs</span>" +
      "<span style='text-align:right'>Tokens</span><span>Share of usage</span>" +
      "<span style='text-align:right'>Health</span></div>";
    box.innerHTML = head + entries.map(function (m) {
      var share = total ? (m.requests / total) * 100 : 0;
      var ok = Math.round(m.success_rate * 100);
      var lat = m.avg_latency_ms ? fmtMs(m.avg_latency_ms) : "—";
      var warn = ok < 80 ? " low" : "";
      var pctLabel = share >= 10 ? share.toFixed(0) : share.toFixed(1);
      return "<div class='trow" + warn + "'>" +
        "<span class='tname' title='" + m.model + "'>" + m.model + "</span>" +
        "<span class='tn'>" + m.requests + "</span>" +
        "<span class='ttok'>" + fmtTok(m.tokens || 0) + "</span>" +
        "<span class='tshare'>" + segbar(share) + "<span class='tpct'>" + pctLabel + "%</span></span>" +
        "<span class='tmeta'>" + ok + "% ok &middot; " + lat + "</span></div>";
    }).join("");
  })();

  // Call history table — recent requests, Command Code usage style.
  (function () {
    var box = document.getElementById("call-history");
    if (!box) { return; }
    var rows = data.recent_requests || [];
    if (!rows.length) {
      box.innerHTML = "<div class='empty'>no requests yet</div>";
      return;
    }
    var html = "<table class='hist'><thead><tr>" +
      "<th>Time</th><th>Cost</th><th>Input</th><th>Output</th>" +
      "<th>Latency</th><th>Model</th><th>Status</th>" +
      "</tr></thead><tbody>";
    rows.forEach(function (r) {
      var d = new Date(r.ts * 1000);
      var time = String(d.getMonth() + 1).padStart(2, "0") + "-" +
        String(d.getDate()).padStart(2, "0") + " " +
        String(d.getHours()).padStart(2, "0") + ":" +
        String(d.getMinutes()).padStart(2, "0");
      var ok = r.outcome === "ok";
      html += "<tr>" +
        "<td class='mono'>" + time + "</td>" +
        "<td class='mono'>$" + Number(r.spend_usd).toFixed(4) + "</td>" +
        "<td class='mono'>" + fmtTok(r.tokens_in) + "</td>" +
        "<td class='mono'>" + fmtTok(r.tokens_out) + "</td>" +
        "<td class='mono'>" + fmtMs(r.latency_ms) + "</td>" +
        "<td class='tname' title='" + r.model + "'>" + r.model + "</td>" +
        "<td class='" + (ok ? "ok" : "bad") + "'>" + r.outcome + "</td>" +
        "</tr>";
    });
    box.innerHTML = html + "</tbody></table>";
  })();

  // Price override editor — user-set USD in/out per 1M tokens.
  (function () {
    var list = document.getElementById("overrides-list");
    var overrides = data.price_overrides || [];
    if (list) {
      list.innerHTML = overrides.length
        ? overrides.map(function (o) {
            return "<div class='orow'><span class='oname' title='" + o.model + "'>" +
              o.model + "</span>" +
              "<span class='oprice mono'>in $" + Number(o.in).toFixed(4) +
              " &middot; out $" + Number(o.out).toFixed(4) + " / 1M</span></div>";
          }).join("")
        : "<div class='empty'>no user-set prices — sheet prices apply</div>";
    }
    var form = document.getElementById("price-form");
    var status = document.getElementById("po-status");
    if (!form || !status) { return; }
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var model = document.getElementById("po-model").value.trim();
      var usdIn = parseFloat(document.getElementById("po-in").value);
      var usdOut = parseFloat(document.getElementById("po-out").value);
      if (!model || !isFinite(usdIn) || !isFinite(usdOut) || usdIn < 0 || usdOut < 0) {
        status.textContent = "// model + in/out price required (>= 0)";
        status.className = "form-note bad";
        return;
      }
      var token = "";
      try {
        token = new URLSearchParams(window.location.search).get("token") || "";
      } catch (err) { /* no query */ }
      fetch("dashboard/prices" + (token ? "?token=" + encodeURIComponent(token) : ""), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: model, in: usdIn, out: usdOut })
      }).then(function (res) {
        if (!res.ok) { throw new Error("HTTP " + res.status); }
        return res.json();
      }).then(function (payload) {
        status.textContent = "// saved: " + payload.model + " — takes effect on next request, no restart";
        status.className = "form-note ok";
      }).catch(function (err) {
        status.textContent = "// save failed: " + err.message;
        status.className = "form-note bad";
      });
    });
  })();

  var refreshBtn = document.getElementById("refresh-btn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", function () { window.location.reload(); });
  }

  function tick() {
    var node = document.getElementById("clock");
    if (node) {
      var d = new Date();
      node.textContent = [d.getHours(), d.getMinutes(), d.getSeconds()]
        .map(function (n) { return String(n).padStart(2, "0"); }).join(":");
    }
  }
  tick();
  setInterval(tick, 1000);
})();
</script>
</body>
</html>
"""

_CSS = """\
:root {
  --bg: #fafafa;
  --panel: #ffffff;
  --line: #e5e7eb;
  --line-soft: #f1f5f9;
  --ink: #111827;
  --dim: #6b7280;
  --faint: #9ca3af;
  --violet: #7c3aed;
  --violet-soft: #ede9fe;
  --orange: #f97316;
  --green: #10b981;
  --red: #dc2626;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--ink);
  font-family: Inter, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
  font-size: 14px;
  -webkit-font-smoothing: antialiased;
}
.topbar {
  background: var(--panel);
  border-bottom: 1px solid var(--line);
  padding: 0.85rem 1.75rem;
  display: flex; align-items: center; justify-content: space-between;
  gap: 1rem; flex-wrap: wrap;
  position: sticky; top: 0; z-index: 10;
}
.brand { font-size: 0.92rem; font-weight: 600; letter-spacing: 0.02em; display: flex; align-items: center; gap: 0.5rem; }
.brand .dot { display: inline-block; width: 8px; height: 8px; border-radius: 2px; background: var(--violet); }
.brand .sep { color: var(--violet); font-weight: 700; margin: 0 0.2em; }
.right { display: flex; align-items: center; gap: 1rem; }
.clock { font-size: 0.82rem; color: var(--ink); font-variant-numeric: tabular-nums; }
.sub { font-size: 0.66rem; letter-spacing: 0.12em; text-transform: uppercase; color: var(--faint); }
.refresh-btn {
  border: 1px solid var(--line); background: var(--panel); color: var(--ink);
  font-size: 0.7rem; font-weight: 600; letter-spacing: 0.08em; text-transform: uppercase;
  padding: 0.4rem 0.8rem; border-radius: 6px; cursor: pointer;
}
.refresh-btn:hover { background: var(--line-soft); }
main { max-width: 1120px; margin: 0 auto; padding: 1.75rem 1.25rem 4rem; }

.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 0.9rem; margin-bottom: 1.5rem; }
.kpi { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 1.1rem 1.2rem 1rem; }
.kpi-label {
  font-size: 0.64rem; letter-spacing: 0.14em; text-transform: uppercase; color: var(--dim);
  font-weight: 600; display: flex; align-items: center; gap: 0.45rem; margin-bottom: 0.55rem;
}
.kpi-label::before { content: ""; width: 9px; height: 9px; border-radius: 2px; background: var(--faint); display: inline-block; }
.kpi.violet .kpi-label::before { background: var(--violet); }
.kpi.orange .kpi-label::before { background: var(--orange); }
.kpi.green .kpi-label::before { background: var(--green); }
.kpi-value { font-size: 2.25rem; font-weight: 700; letter-spacing: -0.02em; line-height: 1.05; font-variant-numeric: tabular-nums; }
.kpi-note { font-size: 0.68rem; color: var(--faint); margin-top: 0.45rem; font-variant-numeric: tabular-nums; }
.spark { width: 100%; height: 30px; display: block; margin-top: 0.6rem; }
.kpi-seg { margin-top: 0.75rem; }

.segbar { display: flex; gap: 3px; height: 12px; align-items: stretch; }
.segbar .seg { flex: 1 1 0; border-radius: 2px; background: var(--line); min-width: 0; }
.segbar .seg.fill { background: var(--violet); }
.segbar.orange .seg.fill { background: var(--orange); }

.panel {
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
  padding: 1.2rem 1.4rem 1.35rem; margin-bottom: 1.2rem;
}
.panel h2 {
  font-size: 0.72rem; letter-spacing: 0.12em; text-transform: uppercase; color: var(--ink);
  font-weight: 600; margin: 0 0 1rem;
  display: flex; justify-content: space-between; align-items: baseline;
}
.slashes { color: var(--violet); margin-right: 0.5em; font-weight: 700; }
.hint { color: var(--faint); letter-spacing: 0.06em; font-weight: 500; text-transform: none; }

.charts { display: grid; grid-template-columns: 2fr 1fr; gap: 1.2rem; margin-bottom: 1.2rem; }
@media (max-width: 860px) { .charts { grid-template-columns: 1fr; } }
.chart-box { position: relative; }
.chart-box svg { display: block; }
.tip {
  position: absolute; pointer-events: none; background: var(--ink); color: #fff;
  padding: 0.45rem 0.65rem; font-size: 0.7rem; line-height: 1.5;
  border-radius: 6px; opacity: 0; transition: opacity 0.12s; white-space: nowrap; z-index: 5;
}
.chart-legend { display: flex; gap: 1.4rem; margin-top: 0.6rem; font-size: 0.7rem; color: var(--dim); }
.chart-legend span { display: inline-flex; align-items: center; gap: 0.4rem; }
.chart-legend i { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
.chart-legend .dim { color: var(--faint); }

.donut-box { position: relative; width: 150px; margin: 0 auto; }
.donut-box svg { display: block; }
.donut-center {
  position: absolute; inset: 0; display: flex; flex-direction: column;
  align-items: center; justify-content: center; pointer-events: none;
}
.dc-value { font-size: 1.3rem; font-weight: 700; font-variant-numeric: tabular-nums; }
.dc-label { font-size: 0.6rem; letter-spacing: 0.14em; color: var(--faint); text-transform: uppercase; }
.donut-legend { margin-top: 0.9rem; }
.dl-row {
  display: grid; grid-template-columns: 10px 1fr auto auto; gap: 0.5rem;
  align-items: center; font-size: 0.74rem; padding: 0.25rem 0.3rem; border-radius: 4px;
}
.dl-dot { width: 8px; height: 8px; border-radius: 2px; }
.dl-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--ink); }
.dl-n { color: var(--dim); font-variant-numeric: tabular-nums; }
.dl-p { color: var(--dim); width: 2.8em; text-align: right; font-variant-numeric: tabular-nums; }

.breaker-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 0.6rem; }
.bcard {
  display: flex; align-items: center; gap: 0.55rem;
  border: 1px solid var(--line); border-radius: 8px;
  padding: 0.6rem 0.75rem; background: var(--panel);
}
.bcard .bring { width: 8px; height: 8px; border-radius: 50%; flex: none; }
.bcard.ok .bring { background: var(--green); }
.bcard.bad .bring { background: var(--red); }
.bcard.warn .bring { background: var(--orange); }
.bname { font-size: 0.76rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
.bstate { font-size: 0.6rem; letter-spacing: 0.1em; text-transform: uppercase; font-weight: 600; }
.bcard.ok .bstate { color: var(--green); }
.bcard.bad .bstate { color: var(--red); }
.bcard.warn .bstate { color: var(--orange); }

.trow-head {
  display: grid; grid-template-columns: minmax(160px, 1.6fr) 70px 80px 1.4fr 150px;
  gap: 1rem; padding: 0 0.3rem 0.55rem; font-size: 0.6rem; letter-spacing: 0.12em;
  text-transform: uppercase; color: var(--faint); border-bottom: 1px solid var(--line);
  margin-bottom: 0.2rem;
}
.trow {
  display: grid; grid-template-columns: minmax(160px, 1.6fr) 70px 80px 1.4fr 150px;
  gap: 1rem; align-items: center; padding: 0.55rem 0.3rem;
  border-bottom: 1px solid var(--line-soft); font-size: 0.78rem;
}
.trow:last-child { border-bottom: none; }
.trow.low .tname { color: var(--red); }
.tname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
.tn, .ttok { text-align: right; color: var(--dim); font-variant-numeric: tabular-nums; }
.tshare { display: flex; align-items: center; gap: 0.6rem; }
.tshare .segbar { flex: 1; }
.tpct { width: 3.4em; text-align: right; color: var(--dim); font-variant-numeric: tabular-nums; }
.tmeta { text-align: right; color: var(--faint); font-size: 0.72rem; font-variant-numeric: tabular-nums; }
.empty { color: var(--faint); font-size: 0.76rem; padding: 0.7rem 0; }

.chips { display: flex; flex-wrap: wrap; gap: 0.5rem; }
.chip { font-size: 0.76rem; border: 1px solid var(--line); border-radius: 6px; padding: 0.3rem 0.7rem; background: var(--line-soft); }
.chip .k { color: var(--ink); font-weight: 500; }
.chip .v { color: var(--dim); margin-left: 0.6em; font-variant-numeric: tabular-nums; }

.foot {
  border-top: 1px solid var(--line);
  font-size: 0.62rem; letter-spacing: 0.14em; color: var(--faint);
  text-transform: uppercase; padding: 1rem 2rem; text-align: center;
  background: var(--panel);
}

table.hist { width: 100%; border-collapse: collapse; }
table.hist th {
  text-align: left; font-size: 0.6rem; letter-spacing: 0.12em; color: var(--faint);
  text-transform: uppercase; font-weight: 600; padding: 0.5rem 0.6rem;
  border-bottom: 1px solid var(--line);
}
table.hist td {
  padding: 0.5rem 0.6rem; border-bottom: 1px solid var(--line-soft);
  font-size: 0.78rem; white-space: nowrap; color: var(--ink); font-variant-numeric: tabular-nums;
}
table.hist td.mono { color: var(--dim); font-variant-numeric: tabular-nums; }
table.hist td.tname { max-width: 260px; overflow: hidden; text-overflow: ellipsis; }
table.hist td.ok { color: var(--green); font-size: 0.72rem; font-weight: 600; }
table.hist td.bad { color: var(--red); font-size: 0.72rem; font-weight: 600; }
table.hist tbody tr:hover { background: var(--line-soft); }

.orow {
  display: flex; justify-content: space-between; gap: 1rem;
  padding: 0.5rem 0; border-bottom: 1px solid var(--line-soft); font-size: 0.8rem;
}
.orow .oname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
.orow .oprice { color: var(--dim); font-size: 0.75rem; white-space: nowrap; font-variant-numeric: tabular-nums; }
.price-form { display: grid; grid-template-columns: 2fr 1fr 1fr auto; gap: 0.5rem; margin-top: 1rem; }
.price-form input {
  background: var(--panel); border: 1px solid var(--line); color: var(--ink);
  font-size: 0.8rem; padding: 0.5rem 0.65rem; border-radius: 6px;
}
.price-form input:focus { outline: 2px solid var(--violet-soft); border-color: var(--violet); }
.price-form button {
  background: var(--ink); color: #fff; border: none; cursor: pointer;
  font-size: 0.72rem; font-weight: 600; letter-spacing: 0.1em;
  padding: 0.5rem 1.1rem; border-radius: 6px;
}
.price-form button:hover { background: #1f2937; }
.form-note { margin-top: 0.7rem; font-size: 0.72rem; color: var(--dim); }
.form-note.ok { color: var(--green); }
.form-note.bad { color: var(--red); }
.mono { font-variant-numeric: tabular-nums; }
"""


@dataclass(frozen=True)
class RequestRecord:
    """One kept JSON-lines request record.

    Only the fields the dashboard aggregates survive parsing: ``ts``,
    ``klass``, the chosen model (``chosen_model``, kept as ``model``),
    ``latency_ms``, ``outcome``, ``spend_usd`` and the token counts
    ``tokens_in``/``tokens_out`` (0 for pre-token-logging records).
    Request ids and every credential-shaped field are dropped here, never
    carried forward.
    """

    ts: float
    klass: str
    model: str
    latency_ms: float
    outcome: str
    spend_usd: float
    tokens_in: int = 0
    tokens_out: int = 0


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
    tokens_in = raw.get("tokens_in", 0)
    tokens_out = raw.get("tokens_out", 0)
    if (
        isinstance(tokens_in, bool)
        or not isinstance(tokens_in, int)
        or tokens_in < 0
        or isinstance(tokens_out, bool)
        or not isinstance(tokens_out, int)
        or tokens_out < 0
    ):
        return None
    return RequestRecord(
        ts=ts,
        klass=klass,
        model=model,
        latency_ms=latency_ms,
        outcome=outcome,
        spend_usd=spend_usd,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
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

    # Token usage tallies (in + out), per window.
    def _tokens(recs: list[RequestRecord]) -> tuple[int, int]:
        return (
            sum(record.tokens_in for record in recs),
            sum(record.tokens_out for record in recs),
        )

    recs_1h = [record for record in record_list if record.ts >= cutoff_1h]
    recs_24h = [record for record in record_list if record.ts >= cutoff_24h]
    recs_day = [record for record in record_list if record.ts >= day_start]
    tokens_in_1h, tokens_out_1h = _tokens(recs_1h)
    tokens_in_24h, tokens_out_24h = _tokens(recs_24h)
    tokens_in_day, tokens_out_day = _tokens(recs_day)

    # Models: only the currently configured pool is shown (provider order,
    # then model order). Models that appear in the log but are no longer
    # configured are intentionally hidden — the dashboard reflects what the
    # router can serve today, not stale traffic from a previous pool.
    model_names: list[str] = []
    for provider in providers:
        for model in provider.models:
            if model.name not in model_names:
                model_names.append(model.name)

    models: list[dict[str, Any]] = []
    for name in model_names:
        group = [record for record in record_list if record.model == name]
        requests = len(group)
        group_tokens_in = sum(record.tokens_in for record in group)
        group_tokens_out = sum(record.tokens_out for record in group)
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
                "tokens": group_tokens_in + group_tokens_out,
            }
        )

    classes: list[dict[str, Any]] = []
    for klass in sorted(CAPABILITY_CLASSES):
        count = sum(1 for record in record_list if record.klass == klass)
        classes.append({"class": klass, "requests": count})

    # Time series: 24 hourly buckets aligned to hour boundaries (24h window).
    hour_start = current - (current % 3600.0)
    series_24h: list[dict[str, Any]] = []
    for i in range(24, 0, -1):
        start = hour_start - i * 3600.0
        end = hour_start - (i - 1) * 3600.0
        group = [record for record in record_list if start <= record.ts < end]
        series_24h.append(
            {
                "ts": start,
                "requests": len(group),
                "avg_latency_ms": (sum(record.latency_ms for record in group) / len(group))
                if group
                else 0.0,
                "success_rate": (sum(1 for record in group if record.outcome == "ok") / len(group))
                if group
                else 0.0,
            }
        )
    # Current (partial) hour so the chart shows the latest traffic.
    if hour_start < current:
        group = [record for record in record_list if hour_start <= record.ts < current]
        series_24h.append(
            {
                "ts": hour_start,
                "requests": len(group),
                "avg_latency_ms": (sum(record.latency_ms for record in group) / len(group))
                if group
                else 0.0,
                "success_rate": (sum(1 for record in group if record.outcome == "ok") / len(group))
                if group
                else 0.0,
            }
        )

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

    # Call history: newest first, capped; no request ids or credentials.
    recent_requests: list[dict[str, Any]] = [
        {
            "ts": record.ts,
            "klass": record.klass,
            "model": record.model,
            "latency_ms": record.latency_ms,
            "outcome": record.outcome,
            "spend_usd": record.spend_usd,
            "tokens_in": record.tokens_in,
            "tokens_out": record.tokens_out,
        }
        for record in sorted(record_list, key=lambda item: item.ts, reverse=True)[
            :RECENT_REQUEST_LIMIT
        ]
    ]

    # User-set price overrides (dashboard editor); read failure is not fatal.
    try:
        overrides = load_overrides()
    except Exception:
        overrides = {}
    price_overrides: list[dict[str, Any]] = [
        {"model": model, "in": row["in"], "out": row["out"]}
        for model, row in sorted(overrides.items())
    ]

    return {
        "auth_mode": auth_mode,
        "requests_last_1h": requests_last_1h,
        "requests_last_24h": requests_last_24h,
        "recent_requests": recent_requests,
        "price_overrides": price_overrides,
        "series_24h": series_24h,
        "tokens_in_1h": tokens_in_1h,
        "tokens_out_1h": tokens_out_1h,
        "tokens_total_1h": tokens_in_1h + tokens_out_1h,
        "tokens_in_24h": tokens_in_24h,
        "tokens_out_24h": tokens_out_24h,
        "tokens_total_24h": tokens_in_24h + tokens_out_24h,
        "tokens_in_today": tokens_in_day,
        "tokens_out_today": tokens_out_day,
        "tokens_total_today": tokens_in_day + tokens_out_day,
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
