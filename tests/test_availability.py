"""PLAN 1.3 — availability routing tests.

Table-driven and deterministic: no network, no wall clock, no global
randomness. The clock is a literal float and the RNG is a seeded
``random.Random`` (or a stub), so a case asserts the *decision* — which member
is chosen, or that nothing is — not how the module reached it.

The cases are written against the policy in README.md "v0": cooldown first,
health floor fails closed, failure counters decay and order the survivors, price
order (input position) breaks ties, and ε-greedy exploration is driven by the
injected RNG.
"""

from __future__ import annotations

import random
from collections.abc import Sequence

import pytest

from switchboard.availability import (
    DEFAULT_EPSILON,
    DEFAULT_FAILURE_HALF_LIFE_S,
    DEFAULT_HEALTH_FLOOR,
    AvailabilityError,
    BreakerState,
    Decision,
    Member,
    breaker_transition,
    choose,
    decayed_failures,
)
from switchboard.providers import Model, Provider
from switchboard.routing import Candidate


def _candidate(name: str, tier: str = "cheap") -> Candidate:
    """A real Candidate so Member labels read like the M1.2 output."""
    provider = Provider(
        name=f"p-{name}",
        kind="remote",
        base_url=f"https://{name}.example/v1",
        models=(Model(name, frozenset({"text"})),),
        cost_tier=tier,
    )
    return Candidate(provider=provider.name, cost_tier=tier, model=provider.models[0])


def _member(name: str, **kwargs: object) -> Member:
    return Member(candidate=_candidate(name), **kwargs)  # type: ignore[arg-type]


class _StubRng:
    """A scripted RNG: ``draws`` are returned in order, then it repeats the last."""

    def __init__(self, *draws: float) -> None:
        self._draws: list[float] = list(draws) or [0.0]
        self.calls = 0

    def random(self) -> float:
        index = min(self.calls, len(self._draws) - 1)
        self.calls += 1
        return self._draws[index]


# ---------------------------------------------------------------------------
# Cooldown
# ---------------------------------------------------------------------------

NOW = 1_000.0


@pytest.mark.parametrize(
    ("state", "now", "success", "expected"),
    [
        (BreakerState(), 0, False, BreakerState("closed", 1)),
        (BreakerState("closed", 2), 1, False, BreakerState("open", 3, 1)),
        (BreakerState("open", 3, 1), 20, None, BreakerState("open", 3, 1)),
        (BreakerState("open", 3, 1), 31, None, BreakerState("half-open", 3, 1)),
        (BreakerState("half-open", 3, 1), 32, True, BreakerState()),
        (BreakerState("half-open", 3, 1), 32, False, BreakerState("open", 4, 32)),
    ],
)
def test_breaker_transitions(state, now, success, expected) -> None:
    assert breaker_transition(state, now=now, success=success) == expected


def test_member_in_cooldown_is_excluded() -> None:
    members = [
        _member("hot", cooldown_until=NOW + 10),
        _member("cold"),
    ]
    decision = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert decision.chosen is not None
    assert decision.chosen.candidate.name == "cold"  # type: ignore[union-attr]
    assert decision.alive == 1


def test_cooldown_expiry_re_includes_member() -> None:
    # cooldown_until == now is *not* in the future, so the member is back.
    members = [_member("back", cooldown_until=NOW)]
    decision = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert decision.chosen is members[0]
    assert decision.alive == 1


def test_all_members_in_cooldown_fails_closed() -> None:
    members = [
        _member("a", cooldown_until=NOW + 5),
        _member("b", cooldown_until=NOW + 5),
    ]
    decision = choose(members, now=NOW, rng=_StubRng(0.0), epsilon=0.0)
    assert decision == Decision(chosen=None, explored=False, alive=0)


# ---------------------------------------------------------------------------
# Health floor — fail closed
# ---------------------------------------------------------------------------


def test_below_floor_member_is_excluded_never_used() -> None:
    members = [
        _member("sick", health=DEFAULT_HEALTH_FLOOR - 0.01),
        _member("well", health=1.0),
    ]
    decision = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert decision.chosen is not None
    assert decision.chosen.candidate.name == "well"  # type: ignore[union-attr]
    assert decision.alive == 1


def test_member_exactly_at_floor_is_eligible() -> None:
    members = [_member("edge", health=DEFAULT_HEALTH_FLOOR)]
    decision = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert decision.chosen is members[0]


def test_all_below_floor_fails_closed() -> None:
    members = [_member("sick", health=0.1), _member("sicker", health=0.0)]
    decision = choose(members, now=NOW, rng=_StubRng(0.0), epsilon=0.5)
    assert decision.chosen is None
    assert decision.alive == 0


def test_custom_floor_moves_the_line() -> None:
    members = [_member("mid", health=0.6), _member("low", health=0.4)]
    # A floor of 0.5 keeps only "mid"; a floor of 0.3 keeps both, greedy -> mid
    # (equal failures, lower index).
    strict = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0, health_floor=0.5)
    assert strict.alive == 1
    assert strict.chosen is members[0]
    loose = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0, health_floor=0.3)
    assert loose.alive == 2


# ---------------------------------------------------------------------------
# Failure counters with decay
# ---------------------------------------------------------------------------


def test_fewer_recent_failures_wins() -> None:
    members = [
        _member("flaky", failures=3, last_failure_at=NOW - 1),
        _member("clean", failures=0),
    ]
    decision = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert decision.chosen is members[1]


def test_old_failures_decay_below_a_fresh_one() -> None:
    # "old" failed many times but long ago; "fresh" failed once just now. After
    # decay the old count is lower, so it wins.
    members = [
        _member("fresh", failures=1, last_failure_at=NOW - 1),
        _member("old", failures=8, last_failure_at=NOW - 10 * DEFAULT_FAILURE_HALF_LIFE_S),
    ]
    decision = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert decision.chosen is members[1]


def test_decay_is_monotonic_in_elapsed_time() -> None:
    member = _member("m", failures=4, last_failure_at=0.0)
    early = decayed_failures(member, now=100.0, half_life_s=100.0)
    late = decayed_failures(member, now=300.0, half_life_s=100.0)
    assert late < early < 4.0


def test_decay_without_timestamp_counts_in_full() -> None:
    member = _member("m", failures=3, last_failure_at=None)
    assert decayed_failures(member, now=NOW, half_life_s=100.0) == 3.0


def test_zero_half_life_disables_decay() -> None:
    member = _member("m", failures=5, last_failure_at=0.0)
    assert decayed_failures(member, now=NOW, half_life_s=0.0) == 5.0


def test_future_failure_timestamp_does_not_inflate_count() -> None:
    # A last_failure_at in the future (clock skew) must not *increase* the count.
    member = _member("m", failures=2, last_failure_at=NOW + 100)
    assert decayed_failures(member, now=NOW, half_life_s=100.0) == 2.0


# ---------------------------------------------------------------------------
# Price order as the final tie-break
# ---------------------------------------------------------------------------


def test_equal_failures_fall_through_to_input_order() -> None:
    # Input is the M1.2 price order: cheapest first. All equal health/failures,
    # so the first listed (cheapest) must win.
    members = [_member("cheap"), _member("mid"), _member("premium")]
    decision = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert decision.chosen is members[0]


def test_input_order_beats_alphabetical_name() -> None:
    # Names are deliberately reverse-alphabetical vs input order.
    members = [_member("z-cheap"), _member("a-premium")]
    decision = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert decision.chosen is members[0]


# ---------------------------------------------------------------------------
# ε-greedy exploration
# ---------------------------------------------------------------------------


def test_epsilon_zero_is_pure_greedy() -> None:
    members = [_member("a"), _member("b"), _member("c")]
    # A stub that would explore if consulted; greedy must not call it for the
    # branch decision, but the draw is still made only when epsilon > 0.
    rng = _StubRng(0.0)
    decision = choose(members, now=NOW, rng=rng, epsilon=0.0)
    assert decision.explored is False
    assert decision.chosen is members[0]
    assert rng.calls == 0


def test_exploration_picks_a_uniform_alive_member() -> None:
    members = [_member("a"), _member("b"), _member("c")]
    # First draw 0.0 -> not < epsilon? 0.0 < 0.5 is True -> explore. Second draw
    # 0.0 -> index 0.
    rng = _StubRng(0.0, 0.0)
    decision = choose(members, now=NOW, rng=rng, epsilon=0.5)
    assert decision.explored is True
    assert decision.chosen is members[0]
    assert decision.alive == 3


def test_exploration_index_spans_the_alive_set() -> None:
    members = [_member("a"), _member("b"), _member("c")]
    # draw 0.4 < 0.5 -> explore; second draw 0.99 -> int(0.99*3)=2 -> "c".
    rng = _StubRng(0.4, 0.99)
    decision = choose(members, now=NOW, rng=rng, epsilon=0.5)
    assert decision.chosen is members[2]
    assert decision.explored is True


def test_exploration_only_considers_alive_members() -> None:
    # "sick" is below the floor; exploration must pick among the two alive ones
    # only. draw 0.99 -> int(0.99*2)=1 -> second alive member ("well").
    members = [
        _member("sick", health=0.1),
        _member("a"),
        _member("well"),
    ]
    rng = _StubRng(0.0, 0.99)
    decision = choose(members, now=NOW, rng=rng, epsilon=1.0)
    assert decision.chosen is members[2]
    assert decision.alive == 2


def test_epsilon_one_always_explores() -> None:
    members = [_member("a"), _member("b")]
    rng = _StubRng(0.0, 0.0)
    decision = choose(members, now=NOW, rng=rng, epsilon=1.0)
    assert decision.explored is True
    assert decision.chosen is members[0]


def test_rng_draw_at_one_is_clamped_to_last_member() -> None:
    # A misbehaving RNG returning exactly 1.0 must not index out of range.
    members = [_member("a"), _member("b")]
    rng = _StubRng(0.0, 1.0)
    decision = choose(members, now=NOW, rng=rng, epsilon=1.0)
    assert decision.chosen is members[1]


def test_seeded_rng_replays_the_same_decision() -> None:
    members = [_member("a"), _member("b"), _member("c"), _member("d")]
    first = choose(members, now=NOW, rng=random.Random(1234), epsilon=0.5)
    second = choose(members, now=NOW, rng=random.Random(1234), epsilon=0.5)
    assert first.chosen is second.chosen
    assert first.explored == second.explored


def test_different_seeds_can_differ() -> None:
    # Not a strict guarantee for every pair, but across these seeds the draws
    # diverge, proving the seed is actually driving the choice.
    members = [_member("a"), _member("b"), _member("c"), _member("d")]
    seen = {
        choose(members, now=NOW, rng=random.Random(seed), epsilon=1.0).chosen for seed in range(8)
    }
    assert len(seen) > 1


# ---------------------------------------------------------------------------
# now: clock callable vs literal
# ---------------------------------------------------------------------------


def test_now_callable_is_read_once() -> None:
    calls = {"n": 0}

    def clock() -> float:
        calls["n"] += 1
        return NOW

    members = [_member("a", cooldown_until=NOW + 1), _member("b")]
    decision = choose(members, now=clock, rng=_StubRng(0.99), epsilon=0.0)
    assert calls["n"] == 1
    assert decision.chosen is members[1]


def test_now_literal_matches_callable() -> None:
    members = [_member("a", cooldown_until=NOW + 1), _member("b")]
    literal = choose(members, now=NOW, rng=_StubRng(0.99), epsilon=0.0)
    callable_ = choose(members, now=lambda: NOW, rng=_StubRng(0.99), epsilon=0.0)
    assert literal.chosen is callable_.chosen


# ---------------------------------------------------------------------------
# Fail-closed input validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"health_floor": 1.5}, "health_floor must be in [0, 1]"),
        ({"health_floor": -0.1}, "health_floor must be in [0, 1]"),
        ({"epsilon": 2.0}, "epsilon must be in [0, 1]"),
        ({"epsilon": -0.5}, "epsilon must be in [0, 1]"),
        ({"half_life_s": -1.0}, "half_life_s must be >= 0"),
    ],
)
def test_bad_policy_inputs_fail_closed(kwargs: dict[str, float], fragment: str) -> None:
    members = [_member("a")]
    with pytest.raises(AvailabilityError) as excinfo:
        choose(members, now=NOW, rng=_StubRng(0.99), **kwargs)  # type: ignore[arg-type]
    assert fragment in str(excinfo.value)


def test_bad_now_fails_closed() -> None:
    with pytest.raises(AvailabilityError, match="now must be a number"):
        choose([_member("a")], now="not-a-number", rng=_StubRng(0.99))  # type: ignore[arg-type]


def test_non_member_in_sequence_fails_closed() -> None:
    with pytest.raises(AvailabilityError, match="members must contain Member entries"):
        choose(["not-a-member"], now=NOW, rng=_StubRng(0.99))  # type: ignore[list-item]


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"health": 1.5}, "health must be in [0, 1]"),
        ({"health": -0.1}, "health must be in [0, 1]"),
        ({"health": "high"}, "health must be a number"),
        ({"failures": -1}, "failures must be >= 0"),
        ({"failures": 1.5}, "failures must be an int"),
        ({"cooldown_until": "soon"}, "cooldown_until must be a number or None"),
        ({"last_failure_at": "yesterday"}, "last_failure_at must be a number or None"),
    ],
)
def test_bad_member_construction_fails_closed(kwargs: dict[str, object], fragment: str) -> None:
    with pytest.raises(AvailabilityError) as excinfo:
        _member("m", **kwargs)
    assert fragment in str(excinfo.value)


def test_member_label_falls_back_when_candidate_has_no_name() -> None:
    # A bare object candidate has no name/provider; the error must still name it.
    with pytest.raises(AvailabilityError) as excinfo:
        Member(candidate=object(), health=2.0)  # type: ignore[arg-type]
    assert "health must be in [0, 1]" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Purity / no-mutation
# ---------------------------------------------------------------------------


def test_choose_does_not_mutate_members() -> None:
    members: Sequence[Member] = [
        _member("a", failures=2, last_failure_at=NOW - 5),
        _member("b", health=0.4),
        _member("c", cooldown_until=NOW + 10),
    ]
    before = list(members)
    choose(members, now=NOW, rng=random.Random(7), epsilon=0.5)
    assert list(members) == before


def test_empty_pool_fails_closed() -> None:
    decision = choose([], now=NOW, rng=_StubRng(0.0), epsilon=1.0)
    assert decision == Decision(chosen=None, explored=False, alive=0)


def test_defaults_are_the_documented_values() -> None:
    # Guards against a silent change to the policy constants.
    assert DEFAULT_EPSILON == 0.05
    assert DEFAULT_HEALTH_FLOOR == 0.5
    assert DEFAULT_FAILURE_HALF_LIFE_S == 300.0
