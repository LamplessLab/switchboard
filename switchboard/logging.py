"""PLAN 6.1 — structured JSON-lines request logging.

One JSON object per line, written to the sink (stderr by default). Every record
carries ``request_id``, ``ts``, ``klass``, ``chosen_provider``,
``chosen_model``, ``latency_ms``, ``outcome`` and ``spend_usd``. Error records
additionally carry ``upstream_status`` (the upstream HTTP status) and
``error_body`` (a one-line snippet of the upstream error body) so an upstream
failure or stream truncation is diagnosable from the ledger alone. The logger
fails closed on credential material: a field name that looks like auth (``token``,
``api_key``, ``authorization``, ...), or a value shaped like an auth header
(``Bearer ...``), is rejected before the line is written.

Design rules this module enforces:

* **Stdlib only.** ``json``, ``re``, ``sys``, ``time``, ``uuid`` and nothing else.
* **One record per request id.** ``begin_request`` mints a uuid4 request id and
  records the monotonic start for ``latency_ms``; ``emit`` pops that start, so
  the id is used at most once.
* **Fail closed on vocabulary.** ``klass`` must be a capability class from
  :data:`switchboard.providers.CAPABILITY_CLASSES` and ``outcome`` one of
  :data:`OUTCOMES`; anything else raises :class:`LoggingError` and nothing is
  written.
* **No credentials, ever.** The record is built from routing facts only; a
  credential-looking field name or value is rejected before serialization.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from typing import IO, Any

from switchboard.providers import CAPABILITY_CLASSES

# A clock is any callable returning epoch seconds.
Clock = Callable[[], float]

# The only outcomes a record may carry.
OUTCOMES = frozenset({"ok", "error", "denied", "client_disconnect"})

# Field names that look like auth material. Compared case- and separator-blind.
_CREDENTIAL_TOKENS = frozenset(
    {"token", "api_key", "apikey", "authorization", "auth", "secret", "password", "credential"}
)

# A value shaped like an HTTP auth header.
_BEARER = re.compile(r"^(bearer|basic|token)\s+\S+", re.IGNORECASE)

# Max characters of an upstream error body echoed into the route log. Enough
# to read the upstream's error class/message, small enough that a chatty body
# cannot bloat the JSONL ledger.
_ERROR_BODY_SNIPPET = 500


def _error_snippet(body: object) -> str | None:
    """One-line, length-capped snippet of an upstream error body.

    Newlines collapse to spaces so the JSONL record stays one physical line,
    and the result is capped at :data:`_ERROR_BODY_SNIPPET` characters. Returns
    ``None`` for an empty/blank body so the field is omitted entirely.
    """
    if body is None:
        return None
    text = body if isinstance(body, str) else json.dumps(body, default=str)
    text = " ".join(text.split())
    if not text:
        return None
    return text[:_ERROR_BODY_SNIPPET]


class LoggingError(ValueError):
    """A record is malformed, out of vocabulary, or carries credential material."""


def new_request_id() -> str:
    """Mint a fresh uuid4 request id."""
    return str(uuid.uuid4())


def _name_tokens(name: object) -> frozenset[str]:
    """Split a field name into lowercase word tokens."""
    if not isinstance(name, str):
        return frozenset()
    return frozenset(part for part in re.split(r"[^a-z0-9]+", name.lower()) if part)


def _credential_field(name: object, value: object, depth: int = 0) -> str | None:
    """Return a label for the first credential-looking field, or None.

    A field is rejected when its name carries a token from
    :data:`_CREDENTIAL_TOKENS`, or when its value is shaped like an auth
    header. Mappings and sequences are walked recursively.
    """
    if depth > 6:
        return None
    if isinstance(name, str) and _name_tokens(name) & _CREDENTIAL_TOKENS:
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
        raise LoggingError(f"{label} must be a non-empty string, got {value!r}")
    return value


def _require_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LoggingError(f"{label} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise LoggingError(f"{label} must be finite, got {value!r}")
    return number


def _require_nonneg_number(value: object, label: str) -> float:
    number = _require_number(value, label)
    if number < 0:
        raise LoggingError(f"{label} must be >= 0, got {value!r}")
    return number


def _require_nonneg_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LoggingError(f"{label}: must be a non-negative integer")
    if value < 0:
        raise LoggingError(f"{label}: must be >= 0")
    return value


def _default_sink(line: str) -> None:
    sys.stderr.write(line + "\n")


_LOG_FILE_ENV = "SWITCHBOARD_LOG_FILE"
_log_file_handle: IO[str] | None = None


def _file_sink_factory() -> Callable[[str], None]:
    """Build a sink that appends JSON lines to SWITCHBOARD_LOG_FILE.

    One process has one handle; created lazily on first use so importing the
    module never touches the filesystem. The dashboard reads the same path,
    so the console and the log agree by construction.
    """

    def sink(line: str) -> None:
        global _log_file_handle
        if _log_file_handle is None:
            path = os.environ.get(_LOG_FILE_ENV)
            if not path:
                _default_sink(line)
                return
            _log_file_handle = open(path, "a", encoding="utf-8")
        _log_file_handle.write(line + "\n")
        _log_file_handle.flush()

    return sink


class RequestLogger:
    """JSON-lines logger: one JSON object per emitted request id.

    ``begin_request`` mints a request id and records the monotonic start for
    ``latency_ms``; ``emit`` pops that start, so each request id is used at
    most once. When ``latency_ms`` is not passed, it is derived from the
    start recorded by ``begin_request`` for that request id.
    """

    def __init__(
        self, *, clock: Clock | None = None, sink: Callable[[str], None] | None = None
    ) -> None:
        self._clock: Clock = clock if clock is not None else (lambda: time.time())
        if sink is None:
            sink = _default_sink
        self._sink = sink
        self._starts: dict[str, float] = {}

    def new_request_id(self) -> str:
        """Mint a request id without starting a timing window."""
        return new_request_id()

    def begin_request(self) -> str:
        """Mint a request id and start its latency window."""
        request_id = new_request_id()
        self._starts[request_id] = time.monotonic()
        return request_id

    def emit(
        self,
        request_id: str,
        *,
        klass: str,
        outcome: str,
        chosen_provider: str | None = None,
        chosen_model: str | None = None,
        spend_usd: float = 0.0,
        latency_ms: float | None = None,
        ts: float | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        stream: bool = False,
        upstream_status: int | None = None,
        error_body: object = None,
        denied_reason: str | None = None,
        request_path: str | None = None,
        client_ip: str | None = None,
    ) -> None:
        """Write one record for ``request_id``.

        The record carries ``request_id``, ``ts``, ``klass``,
        ``chosen_provider``, ``chosen_model``, ``latency_ms``, ``outcome``,
        ``spend_usd``, the token counts ``tokens_in``/``tokens_out``
        (0 when unknown — e.g. pre-token-logging records), and ``stream``
        (whether the request was an SSE stream). For ``outcome="error"``
        records, ``upstream_status`` (the upstream HTTP status) and
        ``error_body`` (a one-line, length-capped snippet of the upstream
        error body) are added so a stream truncation or upstream failure is
        diagnosable from the ledger alone. Credential-looking names or values
        raise :class:`LoggingError` and nothing is written.
        """
        request_id = _require_text(request_id, "request_id")
        if not isinstance(klass, str) or klass not in CAPABILITY_CLASSES:
            raise LoggingError(
                f"klass: unknown capability class {klass!r}; allowed: {sorted(CAPABILITY_CLASSES)}"
            )
        if outcome not in OUTCOMES:
            raise LoggingError(f"outcome: unknown outcome {outcome!r}; allowed: {sorted(OUTCOMES)}")
        if chosen_provider is not None:
            chosen_provider = _require_text(chosen_provider, "chosen_provider")
        if chosen_model is not None:
            chosen_model = _require_text(chosen_model, "chosen_model")
        spend_usd = _require_nonneg_number(spend_usd, "spend_usd")
        # pop the latency window for this request id whether or not latency was passed
        start = self._starts.pop(request_id, None)
        if latency_ms is None:
            latency_ms = 0.0 if start is None else (time.monotonic() - start) * 1000.0
        else:
            latency_ms = _require_nonneg_number(latency_ms, "latency_ms")
        ts_value = _require_number(self._clock(), "ts") if ts is None else _require_number(ts, "ts")
        tokens_in_value = _require_nonneg_int(tokens_in, "tokens_in")
        tokens_out_value = _require_nonneg_int(tokens_out, "tokens_out")

        # Upstream status + error body snippet: only meaningful (and only
        # stored) for error records. A status outside the HTTP range is a bug,
        # not a value to persist. The status is validated even for non-error
        # outcomes (a malformed value is a bug wherever it appears) but it is
        # only RECORDED for error records, so ok/denied records keep the
        # exact baseline key set.
        status_value: int | None = None
        if upstream_status is not None:
            if isinstance(upstream_status, bool) or not isinstance(upstream_status, int):
                raise LoggingError(
                    f"upstream_status must be an integer HTTP status, got {upstream_status!r}"
                )
            if not 100 <= upstream_status <= 599:
                raise LoggingError(
                    "upstream_status must be a valid HTTP status (100-599), got "
                    f"{upstream_status!r}"
                )
            status_value = upstream_status
        if outcome != "error":
            status_value = None
        snippet_value = _error_snippet(error_body) if outcome == "error" else None

        record: dict[str, Any] = {
            "request_id": request_id,
            "ts": ts_value,
            "klass": klass,
            "chosen_provider": chosen_provider,
            "chosen_model": chosen_model,
            "latency_ms": latency_ms,
            "outcome": outcome,
            "spend_usd": spend_usd,
            "tokens_in": tokens_in_value,
            "tokens_out": tokens_out_value,
            "stream": bool(stream),
        }
        if status_value is not None:
            record["upstream_status"] = status_value
        if snippet_value is not None:
            record["error_body"] = snippet_value
        if outcome == "denied":
            record["reason"] = _require_text(denied_reason, "denied_reason")
            record["path"] = _require_text(request_path, "request_path")
            record["client_ip"] = _require_text(client_ip, "client_ip")
        for key, value in record.items():
            found = _credential_field(key, value)
            if found is not None:
                raise LoggingError(
                    f"record field {found!r} looks like auth material; "
                    "the log stores routing facts, never credentials"
                )
        self._sink(json.dumps(record))


_default_logger: RequestLogger | None = None


def default_logger() -> RequestLogger:
    """The process-wide default logger.

    Writes JSON lines to ``SWITCHBOARD_LOG_FILE`` when that env var is set
    (the dashboard reads the same file), otherwise to stderr.
    """
    global _default_logger
    if _default_logger is None:
        _default_logger = RequestLogger(sink=_file_sink_factory())
    return _default_logger


__all__ = [
    "OUTCOMES",
    "Clock",
    "LoggingError",
    "RequestLogger",
    "default_logger",
    "new_request_id",
]
