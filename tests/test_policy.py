"""PLAN 3.3 — deterministic Thompson policy tests."""

from __future__ import annotations

import random
from collections.abc import Mapping

from switchboard.policy import Counts, choose
from switchboard.providers import Model
from switchboard.routing import Candidate


class _BetaRng:
    def __init__(self, draws: tuple[float, ...]) -> None:
        self.draws = draws
        self.calls: list[tuple[float, float]] = []

    def betavariate(self, alpha: float, beta: float) -> float:
        self.calls.append((alpha, beta))
        return self.draws[len(self.calls) - 1]


def _candidate(provider: str, model: str, tier: str = "cheap") -> Candidate:
    return Candidate(provider, tier, Model(model, frozenset({"text"})))


def test_outcomes_update_beta_parameters_and_sampler_selects_largest_draw() -> None:
    candidates = [_candidate("a", "m"), _candidate("b", "m")]
    rows: list[Mapping[str, object]] = [
        {"provider": "a", "model": "m", "outcome": "ok"},
        {"provider": "a", "model": "m", "outcome": "error"},
        {"provider": "a", "model": "m", "outcome": "denied"},
        {"provider": "b", "model": "m", "outcome": "ok"},
    ]
    rng = _BetaRng((0.2, 0.8))
    result = choose(candidates, loader=lambda: rows, rng=rng)
    assert result.chosen == candidates[1]
    assert result.counts == {("a", "m"): Counts(2, 3), ("b", "m"): Counts(2, 1)}
    assert rng.calls == [(2, 3), (2, 1)]
    assert result.rejected_rows == 0


def test_bad_rows_are_rejected_and_unknown_candidates_do_not_affect_counts() -> None:
    rows: list[object] = [
        {"provider": "a", "model": "m", "outcome": "ok"},
        {"provider": "a", "outcome": "ok"},
        {"model": "m", "outcome": "ok"},
        {"provider": "a", "model": "m", "outcome": "timeout"},
        {"provider": "elsewhere", "model": "other", "outcome": "error"},
        {"provider": "a", "model": "m", "outcome": []},
    ]
    result = choose([_candidate("a", "m")], loader=lambda: rows, rng=_BetaRng((0.5,)))
    assert result.counts == {("a", "m"): Counts(2, 1)}
    assert result.rejected_rows == 4


def test_ties_follow_cost_provider_model_order_and_empty_pool_returns_none() -> None:
    candidates = [
        _candidate("z", "model"),
        _candidate("b", "model", "free"),
        _candidate("a", "model", "free"),
    ]
    result = choose(candidates, loader=lambda: [], rng=_BetaRng((0.5, 0.5, 0.5)))
    assert result.chosen == candidates[2]
    empty = choose([], loader=lambda: [], rng=_BetaRng(()))
    assert empty.chosen is None
    assert empty.counts == {}


def test_quality_field_does_not_change_sampling() -> None:
    candidates = [_candidate("a", "m"), _candidate("b", "m")]
    rows = [
        {"provider": "a", "model": "m", "outcome": "ok", "quality": 0.0},
        {"provider": "b", "model": "m", "outcome": "error", "quality": 1.0},
    ]
    rng = _BetaRng((0.7, 0.3))
    result = choose(candidates, loader=lambda: rows, rng=rng)
    assert result.chosen == candidates[0]
    assert rng.calls == [(2, 1), (1, 2)]


def test_seeded_rng_replays_same_ledger_choice() -> None:
    candidates = [_candidate("a", "m"), _candidate("b", "m")]
    rows = [
        {"provider": "a", "model": "m", "outcome": "ok"},
        {"provider": "b", "model": "m", "outcome": "error"},
    ]
    first = choose(candidates, loader=lambda: rows, rng=random.Random(917))
    second = choose(candidates, loader=lambda: rows, rng=random.Random(917))
    assert first == second
