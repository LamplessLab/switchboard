"""M1.4 — cost accounting: tokens to dollars, and a per-hour spend ceiling.

Three pure steps, no I/O, no clock, no randomness:

1. :func:`estimate_tokens` turns a request's text into a token estimate.
2. :func:`expected_cost` prices ``(tokens_in, tokens_out)`` for a model from the
   M0.2 sheet (USD per **million** tokens).
3. :func:`hourly_spend` sums the expected cost of a window of requests, and
   :func:`gate` fails closed when that spend would exceed a per-hour ceiling.

Fail closed on money, always (README.md "Fail closed on cost"). A model the
sheet does not name resolves to an *estimated* tier, never to zero: an unknown
price is a mid-tier estimate, so a request that cannot be priced under the
ceiling returns ``(False, projected)`` rather than silently buying tokens it
cannot account for.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from switchboard.prices import Price, load_sheet, lookup

# Default divisor for the character heuristic: ~4 characters per token for
# English prose. Injected into :func:`estimate_tokens` so a test can pin it.
DEFAULT_CHARS_PER_TOKEN = 4.0

# A request is any mapping carrying at least a model name. ``tokens_in`` /
# ``tokens_out`` are optional: when absent the text fields are estimated. Extra
# keys (provider, request id, ...) are ignored, so a routing record prices as-is.
_MODEL_KEYS = ("model",)
_TEXT_IN_KEYS = ("prompt", "text", "input", "messages")
_TEXT_OUT_KEYS = ("completion", "output", "response")


class CostError(ValueError):
    """A cost input is malformed (bad token count, bad ceiling, bad window)."""


class UserSpendError(CostError):
    """A per-user spend ceiling would be exceeded (PLAN 5.2).

    Carries the ``retry_after`` seconds until the user's window rolls, so the
    server can emit ``429`` with a ``Retry-After`` header and a
    ``rate_limit_error`` body. Fails closed: the request is rejected before any
    upstream call is made.
    """

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class Window:
    """One clock reading for :func:`hourly_spend`.

    ``start`` and ``end`` are epoch seconds with ``end >= start``; ``now`` is
    read once so a test can pass a literal instead of a wall clock.
    """

    start: float
    end: float
    now: float | None = None

    def current(self) -> float:
        return self.end if self.now is None else self.now


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_float(value: object, label: str) -> float:
    if not _is_number(value):
        raise CostError(f"{label} must be a number, got {value!r}")
    # Narrowed: bool excluded by _is_number; remaining numeric types are int/float.
    if isinstance(value, bool):
        raise CostError(f"{label} must be a number, got {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    raise CostError(f"{label} must be a number, got {value!r}")


def _text_of(request: Mapping[str, object], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = request.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            # Chat-style messages: concatenate their string content.
            parts = [
                item.get("content")
                for item in value
                if isinstance(item, Mapping) and isinstance(item.get("content"), str)
            ]
            if parts:
                return "\n".join(str(part) for part in parts)
    return ""


def estimate_tokens(
    text: str | None = None,
    *,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    request: Mapping[str, object] | None = None,
) -> int:
    """Estimate the token count of ``text`` (or of a request's text fields).

    The estimate is ``ceil(len(text) / chars_per_token)`` — a documented
    heuristic, not a tokenizer. An empty or missing text estimates to ``0`` (a
    genuinely empty prompt costs nothing), never to a guessed positive number.
    ``chars_per_token`` must be positive.
    """
    if not _is_number(chars_per_token) or float(chars_per_token) <= 0:
        raise CostError(f"chars_per_token must be a positive number, got {chars_per_token!r}")
    if request is not None:
        text = _text_of(request, _TEXT_IN_KEYS) + _text_of(request, _TEXT_OUT_KEYS)
    if text is None:
        text = ""
    if not isinstance(text, str):
        raise CostError(f"text must be a string, got {type(text).__name__}")
    if not text:
        return 0
    return math.ceil(len(text) / float(chars_per_token))


def _token_count(value: object, label: str) -> int:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or float(value) < 0:
        raise CostError(f"{label} must be a non-negative number, got {value!r}")
    return int(value)


def expected_cost(
    tokens_in: object,
    tokens_out: object,
    model: str,
    *,
    sheet: Mapping[str, Price] | None = None,
) -> float:
    """USD cost of ``tokens_in`` + ``tokens_out`` for ``model``.

    Prices are USD per **million** tokens, so the cost is
    ``(tokens_in * usd_in + tokens_out * usd_out) / 1_000_000``. An unknown
    model resolves through :func:`switchboard.prices.lookup` to an estimated
    tier — never to zero. ``tokens_in`` / ``tokens_out`` must be non-negative.
    """
    if not isinstance(model, str) or not model.strip():
        raise CostError(f"model must be a non-empty string, got {model!r}")
    tin = _token_count(tokens_in, "tokens_in")
    tout = _token_count(tokens_out, "tokens_out")
    prices: dict[str, Price] = dict(load_sheet()) if sheet is None else dict(sheet)
    price = lookup(model, prices)
    return (tin * price.usd_in + tout * price.usd_out) / 1_000_000.0


def _request_cost(request: Mapping[str, object], sheet: Mapping[str, Price]) -> float:
    model = request.get("model")
    if not isinstance(model, str):
        raise CostError(f"request: 'model' must be a string, got {type(model).__name__}")
    tin_raw = request.get("tokens_in")
    tout_raw = request.get("tokens_out")
    tin = (
        estimate_tokens(request=request) if tin_raw is None else _token_count(tin_raw, "tokens_in")
    )
    tout = 0 if tout_raw is None else _token_count(tout_raw, "tokens_out")
    return expected_cost(tin, tout, model, sheet=sheet)


def hourly_spend(
    requests: Iterable[Mapping[str, object]],
    window: Window,
    *,
    sheet: Mapping[str, Price] | None = None,
) -> float:
    """Sum the expected cost of every request whose timestamp falls in ``window``.

    A request with no timestamp is counted (an un-timestamped request is still
    spend); one outside ``[start, end]`` is not. An empty window — or no
    requests in it — is ``0.0``. Never mutates the inputs.
    """
    if not isinstance(window, Window):
        raise CostError(f"window must be a Window, got {type(window).__name__}")
    if not isinstance(window.start, (int, float)) or isinstance(window.start, bool):
        raise CostError("window.start and window.end must be numbers")
    if not isinstance(window.end, (int, float)) or isinstance(window.end, bool):
        raise CostError("window.start and window.end must be numbers")
    start = float(window.start)
    end = float(window.end)
    if end < start:
        raise CostError(f"window.end ({window.end}) must be >= window.start ({window.start})")
    prices: dict[str, Price] = dict(load_sheet()) if sheet is None else dict(sheet)
    total = 0.0
    for request in requests:
        if not isinstance(request, Mapping):
            raise CostError(f"requests must contain mappings, got {type(request).__name__}")
        ts = request.get("ts", request.get("timestamp"))
        if ts is not None:
            if not isinstance(ts, (int, float)) or isinstance(ts, bool):
                raise CostError(f"request timestamp must be a number, got {ts!r}")
            ts_value = float(ts)
            if ts_value < start or ts_value > end:
                continue
        total += _request_cost(request, prices)
    return total


def gate(
    requests: Iterable[Mapping[str, object]],
    ceiling_usd: object,
    window: Window,
    *,
    sheet: Mapping[str, Price] | None = None,
) -> tuple[bool, float]:
    """Decide whether ``requests`` may proceed under a per-hour spend ceiling.

    Returns ``(allowed, projected_cost)`` where ``projected_cost`` is the
    window's :func:`hourly_spend`. Fails closed: when the projected spend is
    **strictly greater** than ``ceiling_usd`` the request is rejected
    (``allowed=False``); a projection exactly equal to the ceiling is allowed.
    An unknown price is estimated (never zero), so an unpriceable request still
    counts toward the projection. ``ceiling_usd`` must be a non-negative number.
    """
    if not isinstance(ceiling_usd, (int, float)) or isinstance(ceiling_usd, bool):
        raise CostError(f"ceiling_usd must be a non-negative number, got {ceiling_usd!r}")
    ceiling = float(ceiling_usd)
    if ceiling < 0:
        raise CostError(f"ceiling_usd must be a non-negative number, got {ceiling_usd!r}")
    projected = hourly_spend(requests, window, sheet=sheet)
    return projected <= ceiling, projected


def now_epoch() -> float:
    """Current epoch seconds. The one clock read; injected everywhere else."""
    return datetime.now(UTC).timestamp()


def user_window_spend(
    requests: Iterable[Mapping[str, object]],
    user: object,
    window: Window,
    *,
    sheet: Mapping[str, Price] | None = None,
) -> float:
    """Sum the expected cost of ``user``'s requests whose timestamp is in ``window``.

    PLAN 5.2 per-user ledger read. A request is attributed to ``user`` when its
    ``user`` field equals ``user``; a request with no ``user`` field is treated
    as the shared budget (single mode) and is *not* counted against a specific
    user. A request outside ``[start, end]`` is skipped, exactly like
    :func:`hourly_spend`. Never mutates the inputs.
    """
    if not isinstance(window, Window):
        raise CostError(f"window must be a Window, got {type(window).__name__}")
    if not isinstance(window.start, (int, float)) or isinstance(window.start, bool):
        raise CostError("window.start and window.end must be numbers")
    if not isinstance(window.end, (int, float)) or isinstance(window.end, bool):
        raise CostError("window.start and window.end must be numbers")
    start = float(window.start)
    end = float(window.end)
    if end < start:
        raise CostError(f"window.end ({window.end}) must be >= window.start ({window.start})")
    prices: dict[str, Price] = dict(load_sheet()) if sheet is None else dict(sheet)
    total = 0.0
    for request in requests:
        if not isinstance(request, Mapping):
            raise CostError(f"requests must contain mappings, got {type(request).__name__}")
        if request.get("user") != user:
            continue
        ts = request.get("ts", request.get("timestamp"))
        if ts is not None:
            if not isinstance(ts, (int, float)) or isinstance(ts, bool):
                raise CostError(f"request timestamp must be a number, got {ts!r}")
            ts_value = float(ts)
            if ts_value < start or ts_value > end:
                continue
        total += _request_cost(request, prices)
    return total


def retry_after(window: Window) -> float:
    """Seconds until ``window`` rolls (its ``end``), never negative.

    The value the server puts in a ``Retry-After`` header and a
    ``rate_limit_error`` body. An already-elapsed window yields ``0.0``.
    """
    if not isinstance(window, Window):
        raise CostError(f"window must be a Window, got {type(window).__name__}")
    remaining = float(window.end) - window.current()
    return remaining if remaining > 0.0 else 0.0


def user_gate(
    requests: Iterable[Mapping[str, object]],
    user: object,
    ceiling_usd: object,
    window: Window,
    *,
    sheet: Mapping[str, Price] | None = None,
) -> tuple[bool, float, float]:
    """Decide whether ``user`` may proceed under a per-user spend ceiling.

    Returns ``(allowed, projected_cost, retry_after)`` where ``projected_cost``
    is the user's :func:`user_window_spend` and ``retry_after`` is
    :func:`retry_after` of ``window``. Fails closed: when the projected spend is
    **strictly greater** than ``ceiling_usd`` the request is rejected
    (``allowed=False``); a projection exactly equal to the ceiling is allowed.
    An unknown price is estimated (never zero). ``ceiling_usd`` must be a
    non-negative number.
    """
    if not isinstance(ceiling_usd, (int, float)) or isinstance(ceiling_usd, bool):
        raise CostError(f"ceiling_usd must be a non-negative number, got {ceiling_usd!r}")
    ceiling = float(ceiling_usd)
    if ceiling < 0:
        raise CostError(f"ceiling_usd must be a non-negative number, got {ceiling_usd!r}")
    projected = user_window_spend(requests, user, window, sheet=sheet)
    return projected <= ceiling, projected, retry_after(window)


# A clock is any callable returning epoch seconds. Injected, never read here.
Clock = Callable[[], float]
