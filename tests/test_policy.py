"""PLAN 3.3 + PLAN 8.2 — deterministic Thompson policy tests.

The PLAN 8.2 cases are table-driven over an injected stub decision model: the
happy path proves the model's route is the one chosen, and every failure shape
(error, timeout, invalid return, wrong type) proves the standard policy decides
instead. Nothing here reads the clock, opens a socket, or seeds global random.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence

import pytest

from switchboard.policy import Counts, Decision, choose
from switchboard.providers import Model
from switchboard.routing import Candidate


class _BetaRng:
    def __init__(self, draws: tuple[float, ...]) -> None:
        self.draws = draws
        self.calls: list[tuple[float, float]] = []

    def betavariate(self, alpha: float, beta: float) -> float:
        self.calls.append((alpha, beta))
        return self.draws[len(self.calls) - 1]


class _Clock:
    """Injected clock: a fixed list of epoch readings, never the wall clock."""

    def __init__(self, readings: Sequence[float]) -> None:
        self.readings = list(readings)
        self.calls = 0

    def __call__(self) -> float:
        value = self.readings[self.calls]
        self.calls += 1
        return value


class _StubModel:
    """Decision-model stub: records its inputs, returns a scripted answer."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.seen: list[tuple[tuple[str, ...], dict[tuple[str, str], Counts], int]] = []

    def decide(
        self,
        candidates: Sequence[Candidate],
        *,
        counts: Mapping[tuple[str, str], Counts],
        rejected_rows: int,
    ) -> object:
        self.seen.append((tuple(item.provider for item in candidates), dict(counts), rejected_rows))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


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


# --- PLAN 8.2: decision-model plug-in --------------------------------------


def _pool() -> list[Candidate]:
    return [_candidate("a", "m"), _candidate("b", "m"), _candidate("c", "m", "free")]


def test_injected_model_choice_is_used_and_model_sees_standard_inputs() -> None:
    candidates = _pool()
    rows: list[Mapping[str, object]] = [
        {"provider": "a", "model": "m", "outcome": "ok"},
        {"provider": "b", "model": "m", "outcome": "error"},
        {"provider": "c", "model": "m", "outcome": "nope"},
    ]
    stub = _StubModel(candidates[1])
    result = choose(
        candidates,
        loader=lambda: rows,
        rng=_BetaRng((0.1, 0.2, 0.3)),
        model=stub,
        clock=_Clock((0.0, 0.0)),
    )
    assert result.chosen == candidates[1]
    assert result.counts == {
        ("a", "m"): Counts(2, 1),
        ("b", "m"): Counts(1, 2),
        ("c", "m"): Counts(1, 1),
    }
    assert result.rejected_rows == 1
    offered, counts, rejected = stub.seen[0]
    # Candidates are offered in (cost tier, provider, model) order.
    assert offered == ("c", "a", "b")
    assert counts == result.counts
    assert rejected == 1


def test_model_abstaining_falls_back_to_standard_choice() -> None:
    candidates = _pool()
    rows = [{"provider": "a", "model": "m", "outcome": "ok"}]
    rng = _BetaRng((0.9, 0.1, 0.5))
    expected = choose(candidates, loader=lambda: rows, rng=rng)
    result = choose(
        candidates,
        loader=lambda: rows,
        rng=_BetaRng((0.9, 0.1, 0.5)),
        model=_StubModel(None),
        clock=_Clock((0.0, 0.0)),
    )
    assert result == expected
    # ``free`` sorts before ``cheap``, so the cheapest candidate wins the tie.
    assert result.chosen == candidates[2]


@pytest.mark.parametrize(
    "answer",
    [
        RuntimeError("upstream exploded"),
        ValueError("bad shape"),
        "b",  # a name, not a candidate
        0,  # an index, not a candidate
        object(),  # a foreign object
        [_candidate("a", "m")],  # a list of candidates
        _candidate("foreign", "m"),  # a candidate that was not offered
    ],
    ids=["raises-runtime", "raises-value", "name-string", "index-int", "object", "list", "foreign"],
)
def test_invalid_model_answers_fall_back_to_the_standard_policy(answer: object) -> None:
    candidates = _pool()
    rows = [{"provider": "b", "model": "m", "outcome": "ok"}]
    rng = _BetaRng((0.2, 0.8, 0.4))
    expected = choose(candidates, loader=lambda: rows, rng=_BetaRng((0.2, 0.8, 0.4)))
    result = choose(
        candidates,
        loader=lambda: rows,
        rng=rng,
        model=_StubModel(answer),
        clock=_Clock((0.0, 0.0)),
    )
    assert result == expected
    assert result.chosen == expected.chosen


def test_model_overrunning_its_budget_falls_back_without_waiting() -> None:
    candidates = _pool()
    rows = [{"provider": "a", "model": "m", "outcome": "ok"}]
    expected = choose(candidates, loader=lambda: rows, rng=_BetaRng((0.3, 0.3, 0.3)))
    # The clock reports 3s elapsed across the two reads around the call.
    clock = _Clock((100.0, 103.0))
    result = choose(
        candidates,
        loader=lambda: rows,
        rng=_BetaRng((0.3, 0.3, 0.3)),
        model=_StubModel(candidates[2]),
        timeout_s=2.0,
        clock=clock,
    )
    assert clock.calls == 2
    assert result == expected
    assert result.chosen == expected.chosen


def test_model_within_its_budget_is_honoured() -> None:
    candidates = _pool()
    clock = _Clock((100.0, 101.5))
    result = choose(
        candidates,
        loader=lambda: [],
        rng=_BetaRng((0.0, 0.0, 0.0)),
        model=_StubModel(candidates[2]),
        timeout_s=2.0,
        clock=clock,
    )
    assert result.chosen == candidates[2]


def test_callable_model_factory_is_accepted() -> None:
    candidates = _pool()
    calls: list[tuple[str, ...]] = []

    def factory(
        offered: Sequence[Candidate],
        *,
        counts: Mapping[tuple[str, str], Counts],
        rejected_rows: int,
    ) -> Candidate:
        calls.append(tuple(item.provider for item in offered))
        return offered[1]

    result = choose(
        candidates,
        loader=lambda: [],
        rng=_BetaRng((0.0, 0.0, 0.0)),
        model=factory,
        clock=_Clock((0.0, 0.0)),
    )
    # ``offered`` is in (cost tier, provider, model) order: c, a, b.
    assert result.chosen == candidates[0]
    assert calls == [("c", "a", "b")]


def test_unusable_model_object_behaves_as_unconfigured() -> None:
    candidates = _pool()
    rows = [{"provider": "c", "model": "m", "outcome": "ok"}]
    rng = _BetaRng((0.4, 0.4, 0.9))
    result = choose(
        candidates,
        loader=lambda: rows,
        rng=rng,
        model=object(),
        clock=_Clock(()),
    )
    assert result == choose(candidates, loader=lambda: rows, rng=_BetaRng((0.4, 0.4, 0.9)))
    # The plug-in was ignored, so the sampler ran exactly once per candidate.
    assert rng.calls == [(2, 1), (1, 1), (1, 1)]


def test_unconfigured_model_path_is_unchanged_and_pure() -> None:
    """No plug-in, no clock reads: the PLAN 3.3 behaviour, bit for bit."""
    candidates = _pool()
    rows = [
        {"provider": "a", "model": "m", "outcome": "ok"},
        {"provider": "b", "model": "m", "outcome": "ok"},
        {"provider": "b", "model": "m", "outcome": "denied"},
    ]
    clock = _Clock(())
    first = choose(candidates, loader=lambda: rows, rng=random.Random(4242))
    second = choose(
        candidates,
        loader=lambda: rows,
        rng=random.Random(4242),
        clock=clock,
    )
    assert clock.calls == 0
    assert first == second
    assert isinstance(first, Decision)


def test_empty_pool_never_calls_the_model() -> None:
    stub = _StubModel(_candidate("a", "m"))
    result = choose([], loader=lambda: [], rng=_BetaRng(()), model=stub, clock=_Clock(()))
    assert stub.seen == []
    assert result.chosen is None
    assert result.counts == {}


def test_non_callable_loader_is_rejected() -> None:
    with pytest.raises(TypeError, match="loader must be callable"):
        choose([], loader=object(), rng=_BetaRng(()))  # type: ignore[arg-type]


class _Row:
    """Attribute-style ledger row, the shape RoutingLog yields."""

    def __init__(self, provider: str, model: str, outcome: str) -> None:
        self.chosen_provider = provider
        self.model = model
        self.outcome = outcome


def test_attribute_rows_use_the_chosen_provider_spelling() -> None:
    rows = [_Row("a", "m", "ok"), _Row("a", "m", "error")]
    result = choose([_candidate("a", "m")], loader=lambda: rows, rng=_BetaRng((0.5,)))
    assert result.counts == {("a", "m"): Counts(2, 2)}
    assert result.rejected_rows == 0
