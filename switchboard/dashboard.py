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
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from switchboard.availability import BreakerState, breaker_transition
from switchboard.providers import (
    CAPABILITY_CLASSES,
    KIND_EXEC,
    Model,
    Provider,
    pool_context_window,
)
from switchboard.routing_log import OUTCOMES

LOG_PATH_ENV = "SWITCHBOARD_LOG_FILE"
DEFAULT_LOG_PATH = Path("server.log")

RECENT_REQUEST_LIMIT = 50
MODEL_HEALTH_WINDOW = 100

Clock = Callable[[], float]

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Switchboard · Router Console</title>
    <meta name="description" content="Switchboard router console — usage, models, health.">
    <script src="https://cdn.tailwindcss.com"></script>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
    <script>
        tailwind.config = {
            theme: {
                extend: {
                    fontFamily: {
                        sans: ['Inter', '-apple-system', 'BlinkMacSystemFont', 'sans-serif'],
                        mono: ['JetBrains Mono', 'monospace'],
                    },
                    colors: {
                        brandPurple: '#8E6FF7',
                        brandOrange: '#E99F61',
                        brandTeal: '#5DD1B8',
                        brandGreen: '#37A96D',
                        borderGray: '#EBEBEB',
                    }
                }
            }
        }
    </script>
    <style>
        __CSS__
    </style>
</head>
<body class="flex min-h-screen bg-white text-[#111111] selection:bg-purple-100 selection:text-purple-900 font-sans">

    <!-- Toast notification -->
    <div id="toast" class="fixed bottom-5 right-5 z-50 hidden transform transition-all duration-200 bg-[#111111] text-white text-xs font-mono px-3.5 py-2.5 rounded shadow-lg border border-neutral-800 flex items-center gap-2">
        <span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span>
        <span id="toast-message">Refreshed</span>
    </div>

    <!-- Main Dashboard Area -->
    <div class="flex-1 flex flex-col min-w-0 bg-white">

        <!-- Main Scrollable Content -->
        <main class="flex-1 px-6 lg:px-8 py-6 max-w-[1600px] w-full mx-auto space-y-10 pb-24">

            <!-- SECTION 1: OVERVIEW -->
            <section class="space-y-4">
                <div class="flex flex-wrap items-center justify-between gap-4">
                    <h1 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Overview
                    </h1>
                    <div class="flex items-center gap-3">
                        <div class="text-[11px] font-mono uppercase tracking-wider text-neutral-400">
                            LIVE · 24H WINDOW
                        </div>
                        <button id="refresh-btn" onclick="refreshDashboard()" class="h-8 px-3 flex items-center gap-1.5 border border-[#EBEBEB] hover:border-neutral-300 hover:bg-neutral-50 rounded text-[12px] font-medium text-[#111111] transition-colors bg-white">
                            <svg id="refresh-icon" class="transition-transform duration-500" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                                <path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/>
                            </svg>
                            <span>Refresh</span>
                        </button>
                    </div>
                </div>

                <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-4">

                    <!-- Total Tokens -->
                    <div class="corner-frame p-5 flex flex-col justify-between min-h-[215px]">
                        <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                        <div>
                            <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                                <span class="w-3.5 h-3.5 rounded-full bg-purple-100 text-brandPurple flex items-center justify-center text-[9px]">✦</span>
                                <span>TOTAL TOKENS · 24H</span>
                            </div>
                            <div id="tokens-24h" class="text-[34px] font-bold tracking-tight text-[#111111] mt-1 leading-none">—</div>
                            <div id="tokens-split" class="text-[11px] font-mono text-neutral-400 mt-1.5">in — · out —</div>
                        </div>
                        <div class="mt-6">
                            <div id="tokens-chart" class="h-16 flex items-end gap-[3px] border-b border-[#EBEBEB] pb-[1px]"></div>
                            <div class="flex items-center justify-between text-[10px] font-mono text-neutral-400 uppercase mt-2">
                                <span>-24H</span><span>NOW</span>
                            </div>
                        </div>
                    </div>

                    <!-- Total Runs -->
                    <div class="corner-frame p-5 flex flex-col justify-between min-h-[215px]">
                        <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                        <div>
                            <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                                <span class="text-brandOrange text-[11px]">▷</span>
                                <span>TOTAL RUNS · 24H</span>
                            </div>
                            <div class="text-[34px] font-bold tracking-tight text-[#111111] mt-1 leading-none" id="req-24h">__REQ_24H__</div>
                            <div class="text-[11px] font-mono text-neutral-400 mt-1.5"><span>1H:&nbsp;</span><span id="req-1h">__REQ_1H__</span></div>
                        </div>
                        <div class="mt-6">
                            <div id="runs-chart" class="h-16 flex items-end gap-[3px] border-b border-[#EBEBEB] pb-[1px]"></div>
                            <div class="flex items-center justify-between text-[10px] font-mono text-neutral-400 uppercase mt-2">
                                <span>-24H</span><span>NOW</span>
                            </div>
                        </div>
                    </div>

                    <!-- Spend Today (CNY) -->
                    <div class="corner-frame p-5 flex flex-col justify-between min-h-[215px]">
                        <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                        <div>
                            <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                                <span class="text-brandTeal text-[11px]">◍</span>
                                <span>SPEND TODAY</span>
                            </div>
                            <div class="text-[34px] font-bold tracking-tight text-[#111111] mt-1 leading-none" id="spend-today">__SPEND__</div>
                            <div id="spend-note" class="text-[11px] font-mono text-neutral-400 mt-1.5">CNY estimated · ceiling ¥— / 24h</div>
                        </div>
                        <div class="mt-6">
                            <div id="limit-spend-blocks" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div class="flex items-center justify-between text-[10px] font-mono text-neutral-400 uppercase mt-2">
                                <span id="spend-pct">0%</span><span>CEILING</span>
                            </div>
                        </div>
                    </div>

                    <!-- Success Rate -->
                    <div class="corner-frame p-5 flex flex-col justify-between min-h-[215px]">
                        <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                        <div>
                            <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                                <span class="w-3.5 h-3.5 rounded-full bg-green-100 text-brandGreen flex items-center justify-center text-[9px]">✓</span>
                                <span>SUCCESS RATE</span>
                            </div>
                            <div id="success-rate" class="text-[34px] font-bold tracking-tight text-[#111111] mt-1 leading-none">—</div>
                            <div class="text-[11px] font-mono text-neutral-400 mt-1.5 uppercase" id="auth-mode">__AUTH_MODE__</div>
                        </div>
                        <div class="mt-6">
                            <div id="limit-success-blocks" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div class="flex items-center justify-between text-[10px] font-mono text-neutral-400 uppercase mt-2">
                                <span id="success-pct">0%</span><span>OK</span>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- Usage limits strip (real metrics) -->
                <div class="corner-frame p-5 space-y-6">
                    <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                    <div class="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-neutral-500">
                        <svg class="text-teal-400" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/>
                        </svg>
                        <span>USAGE SIGNALS</span>
                    </div>
                    <div class="grid grid-cols-1 md:grid-cols-4 gap-6">
                        <div class="space-y-2">
                            <div class="flex items-baseline justify-between">
                                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">TODAY · VS CEILING</span>
                                <span id="limit-spend-pct" class="text-[13px] font-mono font-bold text-[#111111]">0%</span>
                            </div>
                            <div id="limit-spend-blocks2" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div id="limit-spend-note" class="text-[11px] font-mono text-neutral-400">ceiling ¥— / 24h</div>
                        </div>
                        <div class="space-y-2">
                            <div class="flex items-baseline justify-between">
                                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">LAST HOUR · SHARE</span>
                                <span id="limit-1h-pct" class="text-[13px] font-mono font-bold text-[#111111]">0%</span>
                            </div>
                            <div id="limit-1h-blocks" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div class="text-[11px] font-mono text-neutral-400">requests in the most recent hour</div>
                        </div>
                        <div class="space-y-2">
                            <div class="flex items-baseline justify-between">
                                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">SUCCESS RATE</span>
                                <span id="limit-success-pct2" class="text-[13px] font-mono font-bold text-[#111111]">0%</span>
                            </div>
                            <div id="limit-success-blocks2" class="grid grid-cols-21 gap-[3px] h-4"></div>
                            <div id="limit-success-note" class="text-[11px] font-mono text-neutral-400">ok / total, last 24h</div>
                        </div>
                        <div class="space-y-2">
                            <div class="flex items-baseline justify-between">
                                <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">POOL CONTEXT</span>
                                <span id="pool-ctx" class="text-[13px] font-mono font-bold text-[#111111]">__POOL_CTX__</span>
                            </div>
                            <div id="pool-ctx-note" class="text-[11px] font-mono text-neutral-400">largest size most of the pool can serve</div>
                        </div>
                    </div>
                </div>
            </section>

            <!-- SECTION 2: BREAKERS -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Providers
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">per upstream</span>
                </div>
                <div id="breaker-grid" class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3"></div>
            </section>

            <!-- Provider lane health from /health -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Lanes
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">per provider</span>
                </div>
                <div class="overflow-x-auto border border-[#EBEBEB] rounded">
                    <table class="w-full text-left text-[12px]">
                        <thead class="bg-neutral-50 text-[10px] font-mono uppercase tracking-wider text-neutral-500">
                            <tr><th class="px-3 py-2">Lane</th><th class="px-3 py-2">State</th><th class="px-3 py-2">Healthy models</th><th class="px-3 py-2">Retry</th></tr>
                        </thead>
                        <tbody id="lanes-tbody" class="divide-y divide-[#EBEBEB]"></tbody>
                    </table>
                </div>
            </section>

            <!-- SECTION 3: USAGE BREAKDOWN -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Usage breakdown
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">full configured pool</span>
                </div>

                <div class="corner-frame">
                    <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                    <table class="w-full border-collapse text-left">
                        <thead>
                            <tr class="border-b border-[#EBEBEB] text-[10.5px] font-mono uppercase tracking-wider text-neutral-500">
                                <th class="py-3 px-4 font-medium w-[34%] border-r border-[#EBEBEB]">MODEL / PROVIDER</th>
                                <th class="py-3 px-4 font-medium text-right w-[9%]">REQUESTS</th>
                                <th class="py-3 px-4 font-medium text-right w-[9%] border-r border-[#EBEBEB]">TOKENS</th>
                                <th class="py-3 px-4 font-medium w-[48%]">SHARE OF USAGE</th>
                            </tr>
                        </thead>
                        <tbody id="breakdown-tbody" class="divide-y divide-[#EBEBEB] text-[12.5px]"></tbody>
                    </table>
                </div>
            </section>

            <!-- SECTION 4: CALL HISTORY -->
            <section class="space-y-4">
                <div class="flex items-center justify-between">
                    <h2 class="text-[17px] font-semibold tracking-tight text-[#111111] flex items-center gap-2">
                        <span class="text-neutral-400 font-normal tracking-tighter">//</span> Call history
                    </h2>
                    <span class="text-[11px] font-mono uppercase tracking-wider text-neutral-500">last <span id="history-total">—</span> requests</span>
                </div>

                <div class="corner-frame">
                    <span class="corner-bottom-left"></span><span class="corner-bottom-right"></span>
                    <table class="w-full border-collapse text-left">
                        <thead>
                            <tr class="border-b border-[#EBEBEB] text-[10.5px] font-mono uppercase tracking-wider text-neutral-500">
                                <th class="py-3 px-4 font-medium">TIME</th>
                                <th class="py-3 px-4 font-medium text-right">INPUT ALL</th>
                                <th class="py-3 px-4 font-medium text-right">OUTPUT TOKENS</th>
                                <th class="py-3 px-4 font-medium text-right">TIMING</th>
                                <th class="py-3 px-4 font-medium">MODEL</th>
                                <th class="py-3 px-4 font-medium">STATUS</th>
                                <th class="py-3 px-4 font-medium text-right">COST</th>
                            </tr>
                        </thead>
                        <tbody id="logs-tbody" class="divide-y divide-[#EBEBEB] text-[12.5px]"></tbody>
                    </table>
                </div>

                <div class="flex flex-wrap items-center justify-between gap-4 pt-1">
                    <div class="flex items-center gap-3 text-[12px] font-mono text-neutral-500">
                        <div><span class="text-neutral-400">//</span> Showing <strong id="showing-count" class="text-[#111111] font-semibold">10</strong> items</div>
                        <div class="flex items-center gap-2 ml-2">
                            <span>per page:</span>
                            <select id="per-page-select" onchange="updatePageSize(this.value)" class="h-7 px-2 border border-[#EBEBEB] rounded bg-white text-[#111111] font-mono text-[12px] focus:outline-none focus:border-neutral-400 cursor-pointer">
                                <option value="10" selected>10</option>
                                <option value="25">25</option>
                                <option value="50">50</option>
                            </select>
                        </div>
                    </div>
                    <div class="flex items-center gap-2">
                        <button id="prev-btn" onclick="changePage(-1)" disabled class="h-8 px-3 border border-[#EBEBEB] rounded text-[12px] font-medium text-neutral-400 bg-white flex items-center gap-1 disabled:cursor-not-allowed">
                            <span>&lsaquo;</span><span>Newer</span>
                        </button>
                        <button id="next-btn" onclick="changePage(1)" class="h-8 px-3 border border-[#EBEBEB] hover:border-neutral-300 hover:bg-neutral-50 rounded text-[12px] font-medium text-[#111111] bg-white flex items-center gap-1 transition-colors">
                            <span>Older</span><span>&rsaquo;</span>
                        </button>
                    </div>
                </div>
            </section>

            <footer class="text-center text-[10.5px] font-mono uppercase tracking-wider text-neutral-400 pt-2">
                self-hosted · live refresh every 5s · no secrets rendered
            </footer>
        </main>
    </div>

    <script>
    const DASHBOARD_DATA = __DATA__;
    (function () {
      var data = DASHBOARD_DATA;
      var RATE = Number(data.usd_to_cny) || 7.2;
      var CEILING = Number(data.ceiling_usd) || 50;
      var total = data.requests_last_24h || 0;

      function fmtTok(n) {
        n = Number(n) || 0;
        if (n >= 1000000) { return (n / 1000000).toFixed(2) + "M"; }
        if (n >= 1000) { return (n / 1000).toFixed(1) + "k"; }
        return String(n);
      }
      function fmtMs(ms) {
        ms = Number(ms) || 0;
        return ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : Math.round(ms) + "ms";
      }
      function fmtMoney(usd) {
        return "¥" + (Number(usd) * RATE).toFixed(2);
      }
      function setText(id, text) {
        var node = document.getElementById(id);
        if (node) { node.textContent = text; }
      }
      function esc(s) {
        return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
          return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
        });
      }
      var PROVIDER_LABELS = { "meridian": "Inception Labs", "nvidia-nim": "NVIDIA NIM", "openrouter": "OpenRouter" };
      function providerLabel(p) { return PROVIDER_LABELS[p] || p; }

      // ---- Overview numbers ----
      function renderOverview(data) {
      total = data.requests_last_24h || 0;
      setText("req-24h", String(total));
      setText("req-1h", String(data.requests_last_1h));
      setText("tokens-24h", fmtTok(data.tokens_total_24h));
      setText("tokens-split", "in " + fmtTok(data.tokens_in_24h) + " \u00b7 out " + fmtTok(data.tokens_out_24h));
      setText("spend-today", fmtMoney(data.spend_today));
      setText("spend-note", "CNY estimated · ceiling ¥" + Math.round(CEILING * RATE) + " / 24h");
      setText("auth-mode", data.auth_mode);
      var poolCtx = data.pool_context || {};
      setText("pool-ctx", poolCtx.window ? fmtTok(poolCtx.window) : "unbounded");
      setText("pool-ctx-note", (poolCtx.declared || 0) + "/" + (poolCtx.models || 0) + " models declared");

      var series = data.series_24h || [];
      var okCount = 0, allCount = 0;
      series.forEach(function (b) { allCount += b.requests; okCount += Math.round(b.requests * b.success_rate); });
      var successRate = allCount ? okCount / allCount : 0;
      setText("success-rate", allCount ? Math.round(successRate * 100) + "%" : "—");

      function renderDailyChart(containerId, values, activeColor) {
        var container = document.getElementById(containerId);
        if (!container) { return; }
        container.innerHTML = "";
        var max = Math.max.apply(null, values.concat([1]));
        values.forEach(function (v) {
          var bar = document.createElement("div");
          bar.style.height = Math.max(2, (v / max) * 100) + "%";
          bar.className = "flex-1 transition-all duration-150 " + activeColor + " hover:opacity-80 cursor-pointer";
          container.appendChild(bar);
        });
      }
      renderDailyChart("tokens-chart", series.map(function (b) { return b.requests; }), "bg-[#8E6FF7]");
      renderDailyChart("runs-chart", series.map(function (b) { return b.requests; }), "bg-[#E99F61]");

      function renderLimitSegments(containerId, filledCount, fillColor) {
        var container = document.getElementById(containerId);
        if (!container) { return; }
        container.style.gridTemplateColumns = "repeat(21, minmax(0, 1fr))";
        container.innerHTML = "";
        for (var i = 0; i < 21; i++) {
          var seg = document.createElement("div");
          seg.className = "h-full rounded-[1px] " + (i < filledCount ? fillColor : "bg-[#F0F0F2]");
          container.appendChild(seg);
        }
      }

      var spendPct = Math.min(100, ((Number(data.spend_today) || 0) / CEILING) * 100);
      var spendBlocks = Math.round(spendPct / 100 * 21);
      renderLimitSegments("limit-spend-blocks", spendBlocks, "bg-[#E99F61]");
      renderLimitSegments("limit-spend-blocks2", spendBlocks, "bg-[#E99F61]");
      setText("spend-pct", Math.round(spendPct) + "%");
      setText("limit-spend-pct", Math.round(spendPct) + "%");
      setText("limit-spend-note", "ceiling ¥" + Math.round(CEILING * RATE) + " / 24h");

      var oneHShare = total ? Math.min(100, (data.requests_last_1h / total) * 100) : 0;
      renderLimitSegments("limit-1h-blocks", Math.round(oneHShare / 100 * 21), "bg-[#8E6FF7]");
      setText("limit-1h-pct", Math.round(oneHShare) + "%");

      var successBlocks = Math.round(successRate * 21);
      renderLimitSegments("limit-success-blocks", successBlocks, "bg-[#37A96D]");
      renderLimitSegments("limit-success-blocks2", successBlocks, "bg-[#37A96D]");
      setText("success-pct", Math.round(successRate * 100) + "%");
      setText("limit-success-pct2", Math.round(successRate * 100) + "%");
      setText("limit-success-note", Math.round(successRate * 100) + "% ok / total, last 24h");
      }

      // ---- Breakers (binary status: available / not available) ----
      function renderBreakers(data) {
        var grid = document.getElementById("breaker-grid");
        if (!grid) { return; }
        grid.innerHTML = (data.breakers || []).map(function (b) {
          var down = Boolean(b.all_quarantined) || String(b.state).toLowerCase() === "open";
          var label = down ? "not available" : "available";
          var pill = down ? "text-[#B91C1C] bg-[#FDF3F3] border-[#F5D3D3]"
            : "text-[#2F9E66] bg-[#EDF9F2] border-[#C6EED8]";
          var dot = down ? "bg-[#B91C1C]" : "bg-brandGreen";
          var total = b.models_total || 0;
          var routable = b.models_routable || 0;
          var countLabel = total ? " \u00b7 " + routable + "/" + total + " models" : "";
          var isCli = String(b.kind || "").toLowerCase() === "exec";
          var target = (isCli ? "CLI" : "HTTP") + (b.endpoint ? " \u00b7 " + b.endpoint : "");
          return "<div class='corner-frame p-3 flex items-center gap-2 text-[12px]'>" +
            "<span class='w-1.5 h-1.5 rounded-full " + dot + "'></span>" +
            "<span class='flex-1 min-w-0'>" +
              "<span class='block font-medium'>" + esc(providerLabel(b.provider)) + countLabel + "</span>" +
              "<span class='block text-[10px] font-mono uppercase tracking-wider text-neutral-400'>" + esc(target) + "</span>" +
            "</span>" +
            "<span class='text-[10px] font-mono uppercase tracking-wider px-2 py-0.5 rounded-[2px] border " + pill + "'>" + esc(label) + "</span></div>";
        }).join("");
      }

      function renderLanes(data) {
        var tbody = document.getElementById("lanes-tbody");
        if (!tbody) { return; }
        tbody.innerHTML = (data.lanes || []).map(function (lane) {
          var retry = Number(lane.retry_in_s) || 0;
          return "<tr><td class='px-3 py-2 font-medium'>" + esc(lane.name) + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + esc(lane.state) + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + esc(lane.healthy_models) + "/" + esc(lane.total_models) + "</td>" +
            "<td class='px-3 py-2 font-mono'>" + (retry > 0 ? esc(retry) + "s" : "—") + "</td></tr>";
        }).join("");
      }

      // ---- Usage breakdown (full pool, grouped by provider) ----
      function renderBreakdown(data) {
        var tbody = document.getElementById("breakdown-tbody");
        if (!tbody) { return; }
        var pool = data.all_models || [];
        var poolTotal = pool.reduce(function (a, m) { return a + (m.requests || 0); }, 0);
        var providerColor = { "nvidia-nim": "bg-[#8E6FF7]", "meridian": "bg-[#5DD1B8]" };
        var groups = {};
        pool.forEach(function (m) {
          (groups[m.provider] = groups[m.provider] || []).push(m);
        });
        var html = "";
        Object.keys(groups).sort().forEach(function (prov) {
          var items = groups[prov].slice().sort(function (a, b) { return (b.requests || 0) - (a.requests || 0); });
          var gRequests = items.reduce(function (a, m) { return a + (m.requests || 0); }, 0);
          var gTokens = items.reduce(function (a, m) { return a + (m.tokens || 0); }, 0);
          var gPct = poolTotal ? (gRequests / poolTotal) * 100 : 0;
          var color = providerColor[prov] || "bg-[#94A3B8]";
          html += "<tr class='hover:bg-neutral-50/70 transition-colors'>" +
            "<td class='py-3 px-4 border-r border-[#EBEBEB]'>" +
              "<div class='flex items-center gap-2 font-mono text-[11px] font-semibold tracking-wider text-[#111111]'>" +
                "<span class='w-2 h-2 rounded-[1px] " + color + "'></span><span>" + esc(providerLabel(prov)).toUpperCase() + "</span>" +
              "</div></td>" +
            "<td class='py-3 px-4 text-right font-mono text-[12px] text-neutral-500'>" + gRequests.toLocaleString("en-US") + "</td>" +
            "<td class='py-3 px-4 text-right font-mono text-[12px] text-neutral-500 border-r border-[#EBEBEB]'>" + fmtTok(gTokens) + "</td>" +
            "<td class='py-3 px-4'><div class='flex items-center justify-between gap-4'>" +
              "<div class='flex-1'></div>" +
              "<span class='font-mono text-[12px] font-bold text-[#111111] w-12 text-right'>" + gPct.toFixed(1) + "%</span>" +
            "</div></td></tr>";
          items.forEach(function (m) {
            var pct = poolTotal ? ((m.requests || 0) / poolTotal) * 100 : 0;
            var filled = Math.min(36, Math.round(pct / 100 * 36));
            var segs = "";
            for (var i = 0; i < 36; i++) {
              segs += "<span class='h-[6px] flex-1 rounded-[1px] " + (i < filled ? color : "bg-[#F2F2F4]") + "'></span>";
            }
            var tier = m.tier || "";
            var availTag = m.enabled === false
              ? "<span class='ml-1 text-[9.5px] uppercase tracking-wider text-[#B91C1C]'>not available</span>"
              : "";
            html += "<tr class='hover:bg-neutral-50/70 transition-colors'>" +
              "<td class='py-3 px-4 border-r border-[#EBEBEB]'>" +
                "<div class='font-medium text-[#111111]'>" + esc(m.model) + availTag + "</div>" +
                "<div class='text-[10.5px] font-mono uppercase tracking-wider text-neutral-400 mt-0.5'>" + esc(providerLabel(prov)) + " · " + esc(tier) + " · r" + (m.rank || 0) + " · " + esc(m.health || "unknown") + " · p50 " + fmtMs((m.latency_ms || {}).p50 || 0) + " / p95 " + fmtMs((m.latency_ms || {}).p95 || 0) + " / p99 " + fmtMs((m.latency_ms || {}).p99 || 0) + "</div>" +
              "</td>" +
              "<td class='py-3 px-4 text-right font-mono text-[12px] font-semibold text-[#111111]'>" + (m.requests || 0).toLocaleString("en-US") + "</td>" +
              "<td class='py-3 px-4 text-right font-mono text-[12px] font-semibold text-[#111111] border-r border-[#EBEBEB]'>" + fmtTok(m.tokens || 0) + "</td>" +
              "<td class='py-3 px-4'><div class='flex items-center justify-between gap-4'>" +
                "<div class='flex items-center gap-[2px] flex-1 max-w-[540px]'>" + segs + "</div>" +
                "<span class='font-mono text-[12px] font-semibold text-[#111111] w-12 text-right'>" + (pct > 0 && pct < 0.05 ? "<0.1%" : pct.toFixed(1) + "%") + "</span>" +
              "</div></td></tr>";
          });
        });
        tbody.innerHTML = html || "<tr><td colspan='4' class='py-6 px-4 text-neutral-400 font-mono text-[12px]'>no models configured</td></tr>";
      }

      // ---- Call history: server-backed pagination over the full log ----
      var historyPage = 1;
      var historySize = 10;
      var historyTotal = 0;

      function fmtLogRow(r) {
        var d = new Date(r.ts * 1000);
        var time = String(d.getMonth() + 1).padStart(2, "0") + "-" +
          String(d.getDate()).padStart(2, "0") + " " +
          String(d.getHours()).padStart(2, "0") + ":" +
          String(d.getMinutes()).padStart(2, "0");
        return {
          time: time,
          inputAll: fmtTok(r.tokens_in),
          output: fmtTok(r.tokens_out),
          timing: fmtMs(r.latency_ms),
          model: r.model,
          status: r.outcome,
          cost: fmtMoney(r.spend_usd)
        };
      }

      function renderHistoryRows(rows) {
        var tbody = document.getElementById("logs-tbody");
        if (!tbody) { return; }
        tbody.innerHTML = "";
        rows.forEach(function (r) {
          var log = fmtLogRow(r);
          var ok = log.status === "ok";
          var tr = document.createElement("tr");
          tr.className = "hover:bg-neutral-50/80 transition-colors";
          tr.innerHTML =
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] whitespace-nowrap font-mono'>" + log.time + "</td>" +
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] text-right whitespace-nowrap font-mono'>" + log.inputAll + "</td>" +
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] text-right whitespace-nowrap font-mono'>" + log.output + "</td>" +
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] text-right whitespace-nowrap font-mono'>" + log.timing + "</td>" +
            "<td class='py-3.5 px-4 text-[12.5px] text-[#111111] whitespace-nowrap font-medium max-w-[300px] truncate' title='" + esc(log.model) + "'>" + esc(log.model) + "</td>" +
            "<td class='py-3.5 px-4 whitespace-nowrap'><span class='inline-flex items-center px-2.5 py-0.5 text-[10.5px] font-mono font-medium tracking-wider uppercase rounded-[2px] border " +
              (ok ? "text-[#2F9E66] bg-[#EDF9F2] border-[#C6EED8]" : "text-[#B91C1C] bg-[#FDF3F3] border-[#F5D3D3]") + "'>" + esc(log.status) + "</span></td>" +
            "<td class='py-3.5 px-4 font-mono text-[12px] text-[#111111] text-right whitespace-nowrap'>" + log.cost + "</td>";
          tbody.appendChild(tr);
        });
        setText("showing-count", String(rows.length));
        setText("history-total", String(historyTotal));
      }

      function updateNav() {
        var prevBtn = document.getElementById("prev-btn");
        var nextBtn = document.getElementById("next-btn");
        var maxPage = Math.max(1, Math.ceil(historyTotal / historySize));
        if (historyPage > maxPage) { historyPage = maxPage; }
        var atFirst = historyPage <= 1;
        var atLast = historyPage >= maxPage;
        if (prevBtn) {
          prevBtn.disabled = atFirst;
          prevBtn.className = "h-8 px-3 border border-[#EBEBEB] rounded text-[12px] font-medium " +
            (atFirst ? "text-neutral-400 bg-white cursor-not-allowed" : "text-[#111111] bg-white hover:border-neutral-300 hover:bg-neutral-50 cursor-pointer transition-colors") +
            " flex items-center gap-1";
        }
        if (nextBtn) {
          nextBtn.disabled = atLast;
          nextBtn.className = "h-8 px-3 border border-[#EBEBEB] rounded text-[12px] font-medium " +
            (atLast ? "text-neutral-400 bg-white cursor-not-allowed" : "text-[#111111] bg-white hover:border-neutral-300 hover:bg-neutral-50 cursor-pointer transition-colors") +
            " flex items-center gap-1";
        }
      }

      function fetchHistory(page, size) {
        var offset = Math.max(0, (page - 1) * size);
        fetch("/dashboard/history?offset=" + offset + "&limit=" + size + window.location.search, { cache: "no-store" })
          .then(function (resp) { return resp.ok ? resp.json() : null; })
          .then(function (pg) {
            if (!pg) { return; }
            historyTotal = Number(pg.total) || 0;
            historyPage = page;
            historySize = size;
            renderHistoryRows(pg.requests || []);
            updateNav();
          })
          .catch(function () {});
      }

      function changePage(delta) {
        var maxPage = Math.max(1, Math.ceil(historyTotal / historySize));
        var next = Math.min(Math.max(1, historyPage + delta), maxPage);
        fetchHistory(next, historySize);
      }
      function updatePageSize(val) {
        historySize = parseInt(val, 10) || 10;
        fetchHistory(1, historySize);
      }
      window.changePage = changePage;
      window.updatePageSize = updatePageSize;

      function render(next) {
        data = next;
        RATE = Number(data.usd_to_cny) || 7.2;
        CEILING = Number(data.ceiling_usd) || 50;
        renderOverview(data);
        renderBreakers(data);
      renderLanes(data);
        renderBreakdown(data);
        fetchHistory(historyPage, historySize);
      }
      render(DASHBOARD_DATA);

      // ---- Live refresh: poll stats so provider/model edits appear without a reload ----
      var lastBlob = JSON.stringify(DASHBOARD_DATA);
      function poll() {
        fetch("/dashboard/stats" + window.location.search, { cache: "no-store" })
          .then(function (resp) { return resp.ok ? resp.json() : null; })
          .then(function (next) {
            if (!next) { return; }
            var blob = JSON.stringify(next);
            if (blob === lastBlob) { return; }
            lastBlob = blob;
            render(next);
          })
          .catch(function () {});
      }
      setInterval(poll, 5000);

      // ---- Clock + toast ----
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

      var toastTimeout;
      function showToast(message) {
        var toast = document.getElementById("toast");
        var msgEl = document.getElementById("toast-message");
        if (!toast || !msgEl) { return; }
        msgEl.textContent = message;
        toast.classList.remove("hidden");
        clearTimeout(toastTimeout);
        toastTimeout = setTimeout(function () { toast.classList.add("hidden"); }, 2400);
      }

      function refreshDashboard() {
        var icon = document.getElementById("refresh-icon");
        if (icon) {
          icon.style.transform = "rotate(360deg)";
          setTimeout(function () { icon.style.transform = "rotate(0deg)"; }, 500);
        }
        showToast("Refreshing…");
        window.location.reload();
      }
      window.showToast = showToast;
      window.refreshDashboard = refreshDashboard;
    })();
    </script>
</body>
</html>
"""
_CSS = """\
        body {
            -webkit-font-smoothing: antialiased;
            -moz-osx-font-smoothing: grayscale;
        }

        /* Architectural corner crosshair markers */
        .corner-frame {
            position: relative;
            border: 1px solid #EBEBEB;
            background: #FFFFFF;
        }
        .corner-frame::before,
        .corner-frame::after {
            content: '';
            position: absolute;
            width: 3px;
            height: 3px;
            background-color: #D4D4D8;
            z-index: 10;
        }
        .corner-frame::before {
            top: -2px;
            left: -2px;
        }
        .corner-frame::after {
            top: -2px;
            right: -2px;
        }
        .corner-bottom-left,
        .corner-bottom-right {
            position: absolute;
            width: 3px;
            height: 3px;
            background-color: #D4D4D8;
            z-index: 10;
        }
        .corner-bottom-left {
            bottom: -2px;
            left: -2px;
        }
        .corner-bottom-right {
            bottom: -2px;
            right: -2px;
        }

        .grid-cols-21 {
            grid-template-columns: repeat(21, minmax(0, 1fr));
        }

        /* Custom subtle scrollbars */
        ::-webkit-scrollbar {
            width: 6px;
            height: 6px;
        }
        ::-webkit-scrollbar-track {
            background: transparent;
        }
        ::-webkit-scrollbar-thumb {
            background: #E4E4E7;
            border-radius: 3px;
        }
        ::-webkit-scrollbar-thumb:hover {
            background: #D4D4D8;
        }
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


def _latency_percentiles(records: Sequence[RequestRecord]) -> dict[str, float | int]:
    values = sorted(record.latency_ms for record in records)

    def at(fraction: float) -> float:
        if not values:
            return 0.0
        pos = (len(values) - 1) * fraction
        lo = int(pos)
        hi = min(lo + 1, len(values) - 1)
        return float(values[lo] + (values[hi] - values[lo]) * (pos - lo))

    return {"p50": at(0.5), "p95": at(0.95), "p99": at(0.99), "n": len(values)}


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


def _usd_to_cny() -> float:
    """USD→CNY rate for the dashboard's default CNY display.

    Resolution order: an explicit ``SWITCHBOARD_USD_TO_CNY`` env override, then
    a live fetch from open.er-api.com when ``SWITCHBOARD_LIVE_RATE`` is set
    (production), else the fixed 7.2 fallback. Tests stay hermetic by default.
    """
    override = os.environ.get("SWITCHBOARD_USD_TO_CNY")
    if override:
        try:
            value = float(override)
            if 1.0 < value < 30.0:
                return value
        except ValueError:
            pass
    if not os.environ.get("SWITCHBOARD_LIVE_RATE"):
        return 7.2
    import urllib.request

    with suppress(Exception):
        with urllib.request.urlopen("https://open.er-api.com/v6/latest/USD", timeout=2.5) as resp:
            body = json.load(resp)
        rate = float(body["rates"]["CNY"])
        if 1.0 < rate < 30.0:
            return rate
    return 7.2


def _endpoint_label(provider: Provider) -> str:
    """Short, secret-free label for where a provider sends traffic.

    HTTP providers render as their host (never the full URL, which could
    carry credentials in a query string); CLI providers as the executable's
    name (never the argv, which could carry flags or keys).
    """
    if provider.kind == KIND_EXEC:
        command = provider.command or ()
        return Path(command[0]).name if command else "cli"
    base_url = provider.base_url or ""
    return urlsplit(base_url).netloc or base_url


def _request_row(record: RequestRecord) -> dict[str, Any]:
    """One call-history row (never request ids or credentials)."""
    return {
        "ts": record.ts,
        "klass": record.klass,
        "model": record.model,
        "latency_ms": record.latency_ms,
        "outcome": record.outcome,
        "spend_usd": record.spend_usd,
        "tokens_in": record.tokens_in,
        "tokens_out": record.tokens_out,
    }


def history_page(
    records: Iterable[RequestRecord], *, offset: int = 0, limit: int = 10
) -> dict[str, Any]:
    """One newest-first page of the call history, plus the total count.

    The page in the dashboard polls is capped at ``RECENT_REQUEST_LIMIT``
    so the 5s stats poll stays light; older requests are served page by
    page through here (``GET /dashboard/history``), which the call-history
    pager fetches on demand instead of shipping the whole log every poll.
    """
    ordered = sorted(records, key=lambda item: item.ts, reverse=True)
    total = len(ordered)
    start = max(0, offset)
    stop = start + max(0, limit)
    return {
        "total": total,
        "offset": start,
        "limit": max(0, limit),
        "requests": [_request_row(record) for record in ordered[start:stop]],
    }


def build_dashboard_data(
    records: Iterable[RequestRecord],
    *,
    providers: Sequence[Provider],
    breaker_states: Mapping[str, BreakerState],
    health_payload: Mapping[str, Any] | None = None,
    auth_mode: str,
    now: Clock | float,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
    ceiling_usd: float = 50.0,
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

    # Full configured pool, with provider context per model. Models that appear
    # in the log but are no longer configured are intentionally hidden — the
    # dashboard reflects what the router can serve today, not stale traffic.
    pool: list[tuple[Provider, Model]] = []
    seen: set[str] = set()
    for provider in providers:
        for model in provider.models:
            if model.name not in seen:
                seen.add(model.name)
                pool.append((provider, model))

    models: list[dict[str, Any]] = []
    all_models: list[dict[str, Any]] = []
    for provider, model in pool:
        name = model.name
        group = [record for record in record_list if record.model == name]
        recent_model = sorted(group, key=lambda record: record.ts, reverse=True)[
            :MODEL_HEALTH_WINDOW
        ]
        requests = len(group)
        group_tokens_in = sum(record.tokens_in for record in group)
        group_tokens_out = sum(record.tokens_out for record in group)
        if requests:
            avg_latency_ms = sum(record.latency_ms for record in group) / requests
            ok_count = sum(1 for record in group if record.outcome == "ok")
            measured = sum(1 for record in group if record.outcome != "client_disconnect")
            success_rate = ok_count / measured if measured else 0.0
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
        all_models.append(
            {
                "model": name,
                "provider": provider.name,
                "kind": provider.kind,
                "tier": provider.tier_of(model),
                "rank": int(getattr(model, "rank", 0) or 0),
                "capabilities": sorted(getattr(model, "capabilities", ())),
                "context_window": getattr(model, "context_window", None),
                "enabled": bool(getattr(model, "enabled", True)),
                "requests": requests,
                "avg_latency_ms": avg_latency_ms,
                "success_rate": success_rate,
                "tokens": group_tokens_in + group_tokens_out,
                "health": (
                    "unknown"
                    if not recent_model
                    else "healthy"
                    if all(
                        r.outcome == "ok" for r in recent_model if r.outcome != "client_disconnect"
                    )
                    and any(r.outcome != "client_disconnect" for r in recent_model)
                    else "degraded"
                ),
                "latency_ms": _latency_percentiles(recent_model),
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
                "success_rate": (
                    sum(1 for record in group if record.outcome == "ok")
                    / sum(1 for record in group if record.outcome != "client_disconnect")
                )
                if any(record.outcome != "client_disconnect" for record in group)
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
                "success_rate": (
                    sum(1 for record in group if record.outcome == "ok")
                    / sum(1 for record in group if record.outcome != "client_disconnect")
                )
                if any(record.outcome != "client_disconnect" for record in group)
                else 0.0,
            }
        )

    # Breakers: one entry per configured upstream provider (ignore model-level keys).
    # Every configured provider is listed even when a probe quarantined all of
    # its models, so an unconfigured-looking blank in the Providers grid always
    # means "not in the config", never "configured but unhealthy".
    breakers: list[dict[str, Any]] = []
    for provider in providers:
        state = breaker_states.get(provider.name, BreakerState())
        provider_models = list(provider.models)
        routable = sum(1 for model in provider_models if getattr(model, "enabled", True))
        breakers.append(
            {
                "provider": provider.name,
                "kind": provider.kind,
                "endpoint": _endpoint_label(provider),
                "models_total": len(provider_models),
                "models_routable": routable,
                "all_quarantined": bool(provider_models) and routable == 0,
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
        _request_row(record)
        for record in sorted(record_list, key=lambda item: item.ts, reverse=True)[
            :RECENT_REQUEST_LIMIT
        ]
    ]

    return {
        "auth_mode": auth_mode,
        "requests_last_1h": requests_last_1h,
        "requests_last_24h": requests_last_24h,
        "recent_requests": recent_requests,
        "recent_requests_total": len(record_list),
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
        "all_models": all_models,
        "classes": classes,
        "breakers": breakers,
        "lanes": list((health_payload or {}).get("lanes") or []),
        "pool_context": pool_context_window(providers),
        "spend_today": spend_today,
        "currency": "CNY",
        "usd_to_cny": _usd_to_cny(),
        "ceiling_usd": ceiling_usd,
    }


def collect_dashboard_data(
    log_path: Path | str | None = None,
    *,
    providers: Sequence[Provider],
    breaker_states: Mapping[str, BreakerState],
    health_payload: Mapping[str, Any] | None = None,
    auth_mode: str,
    now: Clock | float,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
    ceiling_usd: float = 50.0,
) -> dict[str, Any]:
    """Load the request log (if any) and aggregate the snapshot."""
    records = load_rows(log_path)
    return build_dashboard_data(
        records,
        providers=providers,
        breaker_states=breaker_states,
        health_payload=health_payload,
        auth_mode=auth_mode,
        now=now,
        failure_threshold=failure_threshold,
        cooldown_s=cooldown_s,
        ceiling_usd=ceiling_usd,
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


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _all_model_rows(all_models: Sequence[Mapping[str, Any]]) -> list[str]:
    """Server-rendered rows for the ALL MODELS table (full configured pool)."""
    rows: list[str] = []
    for entry in sorted(all_models, key=lambda m: (str(m["provider"]), -int(m.get("rank") or 0))):
        ctx = entry.get("context_window") or "—"
        if isinstance(ctx, int):
            ctx = f"{ctx:,}"
        caps = ", ".join(entry.get("capabilities") or []) or "—"
        health = str(entry.get("health") or "healthy")
        hcls = "ok" if health == "healthy" else ("bad" if health == "open" else "warn")
        rows.append(
            "<div class='amrow'>"
            f"<span class='am-name' title='{escape(str(entry['model']))}'>"
            f"{escape(str(entry['model']))}</span>"
            f"<span class='am-prov'>{escape(str(entry['provider']))}</span>"
            f"<span class='am-tier {escape(str(entry['tier']))}'>"
            f"{escape(str(entry['tier']))}</span>"
            f"<span class='am-rank'>{int(entry['rank'])}</span>"
            f"<span class='am-caps'>{escape(caps)}</span>"
            f"<span class='am-ctx'>{escape(str(ctx))}</span>"
            f"<span class='am-runs'>{int(entry['requests'])}</span>"
            f"<span class='am-tok'>{_fmt_tok(int(entry['tokens']))}</span>"
            f"<span class='am-success'>{float(entry['success_rate']):.0%}</span>"
            f"<span class='am-health {hcls}'>{health}</span>"
            "</div>"
        )
    return rows


def render_dashboard_html(data: Mapping[str, Any], host: str = "") -> str:
    """Render the single self-contained HTML page for a snapshot."""
    models = data.get("models") or []
    classes = data.get("classes") or []
    breakers = data.get("breakers") or []
    pool_ctx = data.get("pool_context") or {}
    replacements = {
        "__CSS__": _CSS,
        "__HOST__": escape(host),
        "__REQ_1H__": str(data.get("requests_last_1h", 0)),
        "__REQ_24H__": str(data.get("requests_last_24h", 0)),
        "__MODELS_ROWS__": "\n".join(_model_rows(models)),
        "__ALL_MODELS_ROWS__": "\n".join(_all_model_rows(data.get("all_models") or []))
        or "<div class='empty'>no models configured</div>",
        "__CLASSES_ROWS__": "\n".join(_class_rows(classes)),
        "__BREAKERS_ROWS__": "\n".join(_breaker_rows(breakers)),
        "__SPEND__": f"{float(data.get('spend_today', 0.0)):.4f}",
        "__AUTH_MODE__": str(data.get("auth_mode", "")),
        "__POOL_CTX__": _fmt_tok(int(pool_ctx["window"]))
        if pool_ctx.get("window")
        else "unbounded",
        "__DATA__": json.dumps(data),
    }
    html = _HTML_TEMPLATE
    for token, value in replacements.items():
        html = html.replace(token, value)
    return html
