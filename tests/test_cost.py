"""PLAN 1.4 — cost accounting tests.

Table-driven and deterministic: no network, no wall clock, no global state.
Prices come from an in-memory sheet, the clock is a literal ``Window``, so a
case asserts the *number* — the estimate, the cost, or the gate decision — not
how the module reached it.

The cases are written against the policy in README.md "Fail closed on cost":
per-1M conversion, an unknown model estimated (never zero), a ceiling met
exactly vs. exceeded, and an empty window costing nothing.
"""

from __future__ import annotations

import math

import pytest

from switchboard.cost import (
    DEFAULT_CHARS_PER_TOKEN,
    CostError,
    Window,
    estimate_tokens,
    expected_cost,
    gate,
    hourly_spend,
)
from switchboard.prices import Price

# A tiny in-memory sheet: one exact model, plus the estimated fallbacks the
# lookup produces for unknown names (mid tier 1.00 / 3.00).
SHEET = {
    "cheap-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
    "pricey-model": Price(10.00, 30.00, "published", "https://example/pricing", "2026-12-04"),
}

WINDOW = Window(start=0.0, end=3600.0)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("", 0),  # empty is genuinely zero, never a guessed positive
        ("a", 1),  # any non-empty text is at least one token
        ("abcd", 1),  # exactly one chunk
        ("abcde", 2),  # just over one chunk rounds up
        ("a" * 400, 100),  # 400 / 4
        ("a" * 401, 101),  # boundary: 401 / 4 rounds up
    ],
)
def test_estimate_tokens_table(text: str, want: int) -> None:
    assert estimate_tokens(text, chars_per_token=4.0) == want


def test_estimate_tokens_default_rate() -> None:
    assert DEFAULT_CHARS_PER_TOKEN == 4.0
    assert estimate_tokens("a" * 8) == 2


def test_estimate_tokens_from_request_messages() -> None:
    request = {"messages": [{"content": "hello"}, {"content": "world"}]}
    # "hello\nworld" is 11 chars -> ceil(11/4) = 3.
    assert estimate_tokens(request=request) == 3


def test_estimate_tokens_rejects_bad_rate() -> None:
    with pytest.raises(CostError):
        estimate_tokens("x", chars_per_token=0.0)


@pytest.mark.parametrize(
    ("tin", "tout", "model", "want"),
    [
        (0, 0, "cheap-model", 0.0),  # nothing in, nothing out
        (1_000_000, 0, "cheap-model", 0.10),  # 1M in at 0.10 / 1M
        (0, 1_000_000, "cheap-model", 0.40),  # 1M out at 0.40 / 1M
        (1_000_000, 1_000_000, "cheap-model", 0.50),  # 0.10 + 0.40
        (500_000, 500_000, "pricey-model", 20.00),  # half of (10 + 30)
        (1_000_000, 1_000_000, "unknown-model", 4.00),  # mid default 1 + 3, not zero
        (1_000_000, 0, "mystery-flash", 0.15),  # cheap tier 0.15 / 1M
        (0, 1_000_000, "mystery-opus", 10.00),  # premium tier 10 / 1M
    ],
)
def test_expected_cost_table(tin: int, tout: int, model: str, want: float) -> None:
    got = expected_cost(tin, tout, model, sheet=SHEET)
    assert math.isclose(got, want, rel_tol=1e-9, abs_tol=1e-12)


def test_expected_cost_unknown_model_is_estimated_not_zero() -> None:
    cost = expected_cost(1_000_000, 1_000_000, "totally-unknown", sheet=SHEET)
    assert cost > 0.0


def test_expected_cost_rejects_negative_tokens() -> None:
    with pytest.raises(CostError):
        expected_cost(-1, 0, "cheap-model", sheet=SHEET)


def test_expected_cost_rejects_empty_model() -> None:
    with pytest.raises(CostError):
        expected_cost(1, 1, "", sheet=SHEET)


def test_hourly_spend_sums_window_and_ignores_outside() -> None:
    requests = [
        {"model": "cheap-model", "tokens_in": 1_000_000, "tokens_out": 0, "ts": 10.0},
        {"model": "cheap-model", "tokens_in": 0, "tokens_out": 1_000_000, "ts": 20.0},
        {"model": "cheap-model", "tokens_in": 1_000_000, "tokens_out": 0, "ts": 99_999.0},
    ]
    # 0.10 (in) + 0.40 (out); the third is outside [0, 3600].
    assert math.isclose(hourly_spend(requests, WINDOW, sheet=SHEET), 0.50)


def test_hourly_spend_empty_window_is_zero() -> None:
    assert hourly_spend([], WINDOW, sheet=SHEET) == 0.0


def test_hourly_spend_estimates_text_when_tokens_absent() -> None:
    # "abcd" -> 1 token in at 0.10 / 1M.
    requests = [{"model": "cheap-model", "prompt": "abcd", "ts": 5.0}]
    got = hourly_spend(requests, WINDOW, sheet=SHEET)
    assert math.isclose(got, 0.10 / 1_000_000.0)


def test_hourly_spend_rejects_bad_window() -> None:
    with pytest.raises(CostError):
        hourly_spend([], Window(start=10.0, end=0.0), sheet=SHEET)


@pytest.mark.parametrize(
    ("requests", "ceiling", "want_allowed"),
    [
        ([], 0.0, True),  # empty window, zero ceiling: met exactly
        (
            [{"model": "cheap-model", "tokens_in": 1_000_000, "tokens_out": 0, "ts": 1.0}],
            0.10,
            True,
        ),  # projected == ceiling: allowed
        (
            [{"model": "cheap-model", "tokens_in": 1_000_000, "tokens_out": 0, "ts": 1.0}],
            0.09,
            False,
        ),  # projected > ceiling: rejected
        (
            [{"model": "unknown-model", "tokens_in": 1_000_000, "tokens_out": 0, "ts": 1.0}],
            0.0,
            False,
        ),  # unknown price estimated (1.00), never free
    ],
)
def test_gate_table(requests: list[dict[str, object]], ceiling: float, want_allowed: bool) -> None:
    allowed, projected = gate(requests, ceiling, WINDOW, sheet=SHEET)
    assert allowed is want_allowed
    assert projected >= 0.0


def test_gate_reports_projection() -> None:
    requests = [{"model": "cheap-model", "tokens_in": 1_000_000, "tokens_out": 1_000_000}]
    allowed, projected = gate(requests, 100.0, WINDOW, sheet=SHEET)
    assert allowed is True
    assert math.isclose(projected, 0.50)


def test_gate_rejects_bad_ceiling() -> None:
    with pytest.raises(CostError):
        gate([], -1.0, WINDOW, sheet=SHEET)
