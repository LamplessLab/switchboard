"""Rolling health monitor for a canary provider."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable, Mapping
from typing import Any


class CanaryMonitor:
    """Track recent request outcomes and hold degradation until recovery cooldown."""

    def __init__(
        self,
        *,
        p95_ms: float,
        success_min: float,
        window_s: float = 300.0,
        cooldown_s: float = 60.0,
    ) -> None:
        self.p95_ms = p95_ms
        self.success_min = success_min
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        self._entries: deque[tuple[float, float, bool]] = deque()
        self.degraded = False
        self._healthy_since: float | None = None

    def add(self, entry: Mapping[str, Any], *, now: float) -> bool:
        """Add a routing log row; return current degraded state."""
        latency = float(entry["latency_ms"])
        success = entry.get("outcome") == "ok"
        timestamp = float(entry.get("ts", now))
        if not math.isfinite(latency) or latency < 0 or not math.isfinite(timestamp):
            raise ValueError("canary metrics must be finite and latency non-negative")
        self._entries.append((timestamp, latency, success))
        cutoff = now - self.window_s
        while self._entries and self._entries[0][0] < cutoff:
            self._entries.popleft()
        if not self._entries:
            return self.degraded
        latencies = sorted(item[1] for item in self._entries)
        p95 = latencies[max(0, math.ceil(0.95 * len(latencies)) - 1)]
        success_rate = sum(item[2] for item in self._entries) / len(self._entries)
        unhealthy = p95 > self.p95_ms or success_rate < self.success_min
        if unhealthy:
            self.degraded = True
            self._healthy_since = None
        elif self.degraded:
            if self._healthy_since is None:
                self._healthy_since = now
            elif now - self._healthy_since >= self.cooldown_s:
                self.degraded = False
                self._healthy_since = None
        return self.degraded

    def update(self, entries: Iterable[Mapping[str, Any]], *, now: float) -> bool:
        """Replace the rolling sample with recent routing log entries."""
        self._entries.clear()
        for entry in entries:
            self.add(entry, now=now)
        return self.degraded
