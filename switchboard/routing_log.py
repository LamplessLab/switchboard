"""M2.3 — the routing ledger: one sqlite row per routed request.

Every request the hub serves leaves one row behind: what was asked
(``request_id``, capability ``klass``), which upstream answered
(``chosen_provider``), how long it took (``latency_ms``), which providers were
tried on the way (``fallback_chain``, a JSON array in try order), what it cost
(``cost_usd``) and how it ended (``outcome``). M3 reads this ledger back to
score quality and to update the routing policy, so the row is the contract
between the router and the feedback loop.

Design rules this module enforces:

* **Stdlib only.** ``sqlite3`` and nothing else: the runtime dependency count
  stays where M0-M2 left it.
* **The log never reads a clock.** ``ts`` comes from an injected ``clock`` (or
  an explicit ``ts`` on the entry); ``time.time()`` appears nowhere here, so a
  test pins the timestamp exactly.
* **Fail closed on vocabulary.** ``klass`` must be a capability class from
  :data:`switchboard.providers.CAPABILITY_CLASSES` and ``outcome`` one of
  :data:`OUTCOMES`; anything else raises :class:`RoutingLogError` and is never
  stored. A row that cannot be interpreted is not a row.
* **No credentials, ever.** A key that looks like auth material — a field named
  ``token`` / ``api_key`` / ``authorization`` / ``secret`` (or a near miss like
  ``access_token``, ``x-api-key``, ``client_secret``), at any depth, or a
  header-shaped value such as ``Bearer <token>`` — is rejected before the SQL
  runs. The check is a name-and-shape heuristic, not a guarantee; the durable
  rule is that callers pass routing facts, never credentials.
* **Parameterized SQL only.** Every value travels as a bound parameter; no
  value is ever interpolated into a statement. One connection per instance, no
  module-level state.
* **Idempotent schema.** ``CREATE TABLE IF NOT EXISTS`` means opening the same
  file twice — two instances, or two runs — is safe.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from switchboard.providers import CAPABILITY_CLASSES

# The only outcomes a row may record. Closed: an outcome the router cannot
# interpret is a bug, not a value to store and sort out later.
OUTCOMES = frozenset({"ok", "error", "denied"})

# Field names that look like auth material. Compared case- and separator-blind
# (see ``_name_tokens``), so ``apiKey``, ``api_key`` and ``X-API-Key`` all hit.
CREDENTIAL_TOKENS = frozenset(
    {"token", "api_key", "apikey", "authorization", "auth", "secret", "password", "credential"}
)

# A value shaped like an HTTP auth header. The credential itself is never
# echoed: the error names the field, not the value.
_BEARER = re.compile(r"^(bearer|basic|token)\s+\S+", re.IGNORECASE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS routing_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              REAL    NOT NULL,
    request_id      TEXT    NOT NULL,
    klass           TEXT    NOT NULL,
    chosen_provider TEXT    NOT NULL,
    latency_ms      REAL    NOT NULL,
    fallback_chain  TEXT    NOT NULL,
    cost_usd        REAL    NOT NULL,
    outcome         TEXT    NOT NULL,
    quality         REAL
)
"""

_INSERT = """
INSERT INTO routing_log
    (ts, request_id, klass, chosen_provider, latency_ms, fallback_chain, cost_usd, outcome, quality)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_SELECT = """
SELECT id, ts, request_id, klass, chosen_provider, latency_ms, fallback_chain,
       cost_usd, outcome, quality
FROM routing_log
ORDER BY id DESC
LIMIT ?
"""

# A clock is any callable returning epoch seconds. Injected, never read here.
Clock = Callable[[], float]


class RoutingLogError(ValueError):
    """An entry is malformed, out of vocabulary, or carries credential material."""


@dataclass(frozen=True)
class Entry:
    """One routing fact set, ready to be recorded.

    ``ts`` is optional: when absent the injected ``clock`` supplies it. Every
    other field is required and validated by :meth:`RoutingLog.record`.
    """

    request_id: str
    klass: str
    chosen_provider: str
    latency_ms: float
    fallback_chain: tuple[str, ...] = ()
    cost_usd: float = 0.0
    outcome: str = "ok"
    ts: float | None = None
    quality: float | None = None


@dataclass(frozen=True)
class Row:
    """One stored row, as read back from the ledger."""

    id: int
    ts: float
    request_id: str
    klass: str
    chosen_provider: str
    latency_ms: float
    fallback_chain: tuple[str, ...]
    cost_usd: float
    outcome: str
    quality: float | None = None


def _name_tokens(name: str) -> frozenset[str]:
    """Split a field name into lowercase word tokens.

    ``apiKey`` -> ``{api, key}``, ``x-api-key`` -> ``{x, api, key}``,
    ``API_KEY`` -> ``{api, key}``. Separator- and case-blind so a near miss
    cannot slip past by being spelled differently.
    """
    return frozenset(part for part in re.split(r"[^a-z0-9]+", name.lower()) if part)


def _credential_field(name: object, value: object, depth: int = 0) -> str | None:
    """The path of the first credential-looking field, or None.

    A field is rejected when its name carries a token from
    :data:`CREDENTIAL_TOKENS` (``token``, ``api_key`` …) or when its value is
    shaped like an auth header (``Bearer …``). Mappings and sequences are
    walked recursively, so a credential nested in a fallback chain or a header
    mapping is still caught.
    """
    if depth > 6:
        return None
    if isinstance(name, str):
        tokens = _name_tokens(name)
        if tokens & CREDENTIAL_TOKENS:
            return name
        if "key" in tokens and tokens & {"api", "x", "access", "secret", "private"}:
            return name
    if isinstance(value, str) and _BEARER.match(value.strip()):
        return name if isinstance(name, str) else "<value>"
    if isinstance(value, Mapping):
        for key, item in value.items():
            found = _credential_field(key, item, depth + 1)
            if found is not None:
                return found
    elif isinstance(value, (list, tuple)):
        for item in value:
            found = _credential_field(None, item, depth + 1)
            if found is not None:
                return found
    return None


def _require_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RoutingLogError(f"{label} must be a non-empty string, got {value!r}")
    return value


def _require_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RoutingLogError(f"{label} must be a number, got {value!r}")
    return float(value)


def _require_chain(value: object) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise RoutingLogError(f"fallback_chain must be a sequence of provider names, got {value!r}")
    chain: list[str] = []
    for index, item in enumerate(value):
        chain.append(_require_text(item, f"fallback_chain[{index}]"))
    return tuple(chain)


class RoutingLog:
    """A sqlite ledger of routed requests.

    One connection per instance, opened on the file at ``path`` (use ``":memory:"``
    for a throwaway ledger). The schema is created on open, idempotently.
    """

    def __init__(self, path: str | Path, *, clock: Clock | None = None) -> None:
        self._path = str(path)
        self._clock: Clock | None = clock
        self._conn = sqlite3.connect(self._path)
        self._conn.execute(_SCHEMA)
        columns = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(routing_log)")}
        if "quality" not in columns:
            self._conn.execute("ALTER TABLE routing_log ADD COLUMN quality REAL")
        self._conn.commit()

    def record(self, entry: Entry | Mapping[str, object]) -> int:
        """Store one routing fact set and return its row id.

        ``entry`` is an :class:`Entry` or a mapping with the same keys. It is
        validated before any SQL runs: credential-looking fields, an unknown
        ``klass`` or ``outcome``, and malformed values all raise
        :class:`RoutingLogError` and store nothing.
        """
        if isinstance(entry, Entry):
            data: Mapping[str, object] = {
                "ts": entry.ts,
                "request_id": entry.request_id,
                "klass": entry.klass,
                "chosen_provider": entry.chosen_provider,
                "latency_ms": entry.latency_ms,
                "fallback_chain": entry.fallback_chain,
                "cost_usd": entry.cost_usd,
                "outcome": entry.outcome,
                "quality": entry.quality,
            }
        elif isinstance(entry, Mapping):
            data = entry
        else:
            raise RoutingLogError(
                f"entry must be an Entry or a mapping, got {type(entry).__name__}"
            )

        for key, value in data.items():
            found = _credential_field(key, value)
            if found is not None:
                raise RoutingLogError(
                    f"entry field {found!r} looks like auth material; "
                    "the ledger stores routing facts, never credentials"
                )

        request_id = _require_text(data.get("request_id"), "request_id")
        klass = _require_text(data.get("klass"), "klass")
        if klass not in CAPABILITY_CLASSES:
            raise RoutingLogError(
                f"klass: unknown capability class {klass!r}; allowed: {sorted(CAPABILITY_CLASSES)}"
            )
        chosen_provider = _require_text(data.get("chosen_provider"), "chosen_provider")
        latency_ms = _require_number(data.get("latency_ms"), "latency_ms")
        chain = _require_chain(data.get("fallback_chain") or ())
        cost_usd = _require_number(data.get("cost_usd"), "cost_usd")
        outcome = _require_text(data.get("outcome"), "outcome")
        if outcome not in OUTCOMES:
            raise RoutingLogError(
                f"outcome: unknown outcome {outcome!r}; allowed: {sorted(OUTCOMES)}"
            )

        raw_quality = data.get("quality")
        quality = None if raw_quality is None else _require_number(raw_quality, "quality")
        if quality is not None and (not math.isfinite(quality) or not 0.0 <= quality <= 1.0):
            raise RoutingLogError("quality must be between 0 and 1")

        raw_ts = data.get("ts")
        if raw_ts is None:
            if self._clock is None:
                raise RoutingLogError("ts: entry has no timestamp and the log has no clock")
            ts = float(self._clock())
        else:
            ts = _require_number(raw_ts, "ts")

        # Every value below is bound, never interpolated.
        cursor = self._conn.execute(
            _INSERT,
            (
                ts,
                request_id,
                klass,
                chosen_provider,
                latency_ms,
                json.dumps(list(chain)),
                cost_usd,
                outcome,
                quality,
            ),
        )
        self._conn.commit()
        return int(cursor.lastrowid or 0)

    def update_quality(self, row_id: int, quality: float) -> None:
        """Write a deterministic judge score onto an existing routing row."""
        if isinstance(row_id, bool) or not isinstance(row_id, int) or row_id < 1:
            raise RoutingLogError(f"row_id must be a positive integer, got {row_id!r}")
        score = _require_number(quality, "quality")
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise RoutingLogError("quality must be between 0 and 1")
        cursor = self._conn.execute(
            "UPDATE routing_log SET quality = ? WHERE id = ?", (score, row_id)
        )
        if cursor.rowcount == 0:
            raise RoutingLogError(f"routing row {row_id} does not exist")
        self._conn.commit()

    def recent(self, limit: int = 20) -> list[Row]:
        """The most recent ``limit`` rows, newest first."""
        count = _require_number(limit, "limit")
        if count < 0:
            raise RoutingLogError(f"limit must be a non-negative integer, got {limit!r}")
        rows = self._conn.execute(_SELECT, (int(count),)).fetchall()
        return [
            Row(
                id=int(row[0]),
                ts=float(row[1]),
                request_id=str(row[2]),
                klass=str(row[3]),
                chosen_provider=str(row[4]),
                latency_ms=float(row[5]),
                fallback_chain=tuple(json.loads(row[6])),
                cost_usd=float(row[7]),
                outcome=str(row[8]),
                quality=None if row[9] is None else float(row[9]),
            )
            for row in rows
        ]

    def close(self) -> None:
        """Close the connection. Idempotent."""
        self._conn.close()

    def __enter__(self) -> RoutingLog:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


__all__ = [
    "CREDENTIAL_TOKENS",
    "OUTCOMES",
    "Clock",
    "Entry",
    "RoutingLog",
    "RoutingLogError",
    "Row",
]
