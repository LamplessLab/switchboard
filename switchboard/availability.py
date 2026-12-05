"""M1.3 — availability routing: pick a live deployment within a class.

PLAN 1.2 turns a request into a capability class and ranks the models that can
serve it. This module answers the next question, *within that ranked set*: which
one is actually alive right now, and what should we try?

The policy is explicit and ordered, cheapest-healthy-first with a bandit twist
(README.md "v0 — explicit scoring, cheapest-healthy-first, ε-greedy
exploration"):

1. **Cooldown.** A member whose ``cooldown_until`` is in the future is excluded.
   The clock is injected (``now`` is a float epoch second), never read here.
2. **Health floor.** A member whose ``health`` is below ``health_floor`` is
   excluded — *fail closed*. A sick member is never silently used; the caller
   sees an empty result and must treat it as "no live deployment", not "use the
   sick one anyway".
3. **Failure counters with decay.** Each member carries a failure count that
   decays exponentially with elapsed time, so an old outage stops counting. The
   decayed count orders the survivors: fewer recent failures first.
4. **Price order.** Ties on failure count fall through to the candidate's
   position in the ranked input (M1.2 already ordered by cost tier, then
   provider, then model), so the cheapest healthy member wins a tie.
5. **ε-greedy exploration.** With probability ``epsilon`` the choice is made
   uniformly at random among the *alive* members instead of greedily, so a
   slightly worse member still gets traffic and its stats stay fresh. The RNG is
   injected and seeded — there is no module-level ``random`` and no global
   state, so a given seed replays the same decisions exactly.

Everything is pure: no I/O, no clock reads, no global randomness. ``now`` and
``rng`` are parameters. The module never mutates the members it is given; the
caller owns the ledger and writes back the outcome of the chosen member.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

# A clock is any callable returning epoch seconds as a float. Injected, never
# read from the wall clock here, so tests are deterministic.
Clock = Callable[[], float]


class Rng(Protocol):
    """The slice of ``random.Random`` the explorer needs.

    A structural type keeps the dependency to one method: anything with a
    matching ``random()`` (including a seeded ``random.Random``) is a valid RNG,
    and the module never reaches for the global one.
    """

    def random(self) -> float:
        """A float in ``[0.0, 1.0)``."""


# Default exploration rate. Small enough that greedy behaviour dominates, large
# enough that a fresh member is tried within a reasonable number of requests.
DEFAULT_EPSILON = 0.05

# Default health floor. A member at or above this is eligible; below it is out.
DEFAULT_HEALTH_FLOOR = 0.5

# Half-life, in seconds, of a member's failure count. After one half-life an old
# failure counts half as much; the decay is ``0.5 ** (elapsed / half_life)``.
DEFAULT_FAILURE_HALF_LIFE_S = 300.0


@dataclass(frozen=True)
class Member:
    """One deployment of a class, with the live signals availability reads.

    The fields mirror the availability axes from README.md "Model": ``health``
    is a 0..1 score, ``cooldown_until`` is an epoch second (or ``None`` when not
    cooling down), and ``failures`` / ``last_failure_at`` are the raw counters
    the decay smooths. The member is frozen and carries no secrets: it is a
    routing signal, not a credential.
    """

    candidate: object
    health: float = 1.0
    cooldown_until: float | None = None
    failures: int = 0
    last_failure_at: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.health, (int, float)) or isinstance(self.health, bool):
            raise AvailabilityError(
                f"member {self._label()}: health must be a number, got {type(self.health).__name__}"
            )
        if not 0.0 <= float(self.health) <= 1.0:
            raise AvailabilityError(
                f"member {self._label()}: health must be in [0, 1], got {self.health!r}"
            )
        if self.cooldown_until is not None and (
            not isinstance(self.cooldown_until, (int, float))
            or isinstance(self.cooldown_until, bool)
        ):
            raise AvailabilityError(
                f"member {self._label()}: cooldown_until must be a number or None, "
                f"got {type(self.cooldown_until).__name__}"
            )
        if not isinstance(self.failures, int) or isinstance(self.failures, bool):
            raise AvailabilityError(
                f"member {self._label()}: failures must be an int, "
                f"got {type(self.failures).__name__}"
            )
        if self.failures < 0:
            raise AvailabilityError(
                f"member {self._label()}: failures must be >= 0, got {self.failures}"
            )
        if self.last_failure_at is not None and (
            not isinstance(self.last_failure_at, (int, float))
            or isinstance(self.last_failure_at, bool)
        ):
            raise AvailabilityError(
                f"member {self._label()}: last_failure_at must be a number or None, "
                f"got {type(self.last_failure_at).__name__}"
            )

    def _label(self) -> str:
        candidate = self.candidate
        name = getattr(candidate, "name", None)
        if isinstance(name, str) and name:
            return repr(name)
        provider = getattr(candidate, "provider", None)
        if isinstance(provider, str) and provider:
            return repr(provider)
        return repr(candidate)


class AvailabilityError(ValueError):
    """A member record or an availability input is malformed."""


@dataclass(frozen=True)
class BreakerState:
    """Provider circuit state. ``opened_at`` anchors the cooldown."""

    mode: str = "closed"
    consecutive_failures: int = 0
    opened_at: float | None = None
    probe_in_flight: bool = False


def breaker_transition(
    state: BreakerState,
    *,
    now: float,
    success: bool | None = None,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
) -> BreakerState:
    """Purely calculate breaker availability and outcome transitions."""
    if failure_threshold < 1 or cooldown_s <= 0:
        raise AvailabilityError("breaker threshold and cooldown must be positive")
    if state.mode not in {"closed", "open", "half-open"}:
        raise AvailabilityError(f"unknown breaker mode {state.mode!r}")
    if state.mode == "open":
        if state.opened_at is None or now < state.opened_at + cooldown_s:
            return state
        state = BreakerState("half-open", state.consecutive_failures, state.opened_at)
    if success is None:
        return state
    if success:
        return BreakerState()
    failures = state.consecutive_failures + 1
    if state.mode == "half-open" or failures >= failure_threshold:
        return BreakerState("open", failures, now)
    return BreakerState("closed", failures)


@dataclass(frozen=True)
class Decision:
    """The outcome of one availability choice.

    ``chosen`` is the selected member, or ``None`` when nothing is alive (the
    fail-closed signal). ``explored`` is True when the pick came from the
    ε-greedy branch rather than the greedy ordering, so a caller can log which
    path produced the decision. ``alive`` is the count of members that cleared
    cooldown and the health floor, for observability.
    """

    chosen: Member | None
    explored: bool
    alive: int


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def decayed_failures(member: Member, now: float, half_life_s: float) -> float:
    """The member's failure count after exponential decay to ``now``.

    ``failures * 0.5 ** (elapsed / half_life)`` where ``elapsed`` is the seconds
    since ``last_failure_at`` (0 when unknown, so an un-timestamped failure
    counts in full). A ``half_life_s`` of 0 or less disables decay and returns
    the raw count — a documented limit, not a silent fallback.
    """
    if half_life_s <= 0:
        return float(member.failures)
    if member.last_failure_at is None:
        return float(member.failures)
    elapsed = now - member.last_failure_at
    if elapsed <= 0:
        return float(member.failures)
    decay = 0.5 ** (elapsed / half_life_s)
    return float(member.failures) * float(decay)


def _is_alive(member: Member, now: float, health_floor: float) -> bool:
    if member.cooldown_until is not None and member.cooldown_until > now:
        return False
    return float(member.health) >= health_floor


def _validate_inputs(
    members: Sequence[Member],
    now: float,
    health_floor: float,
    epsilon: float,
    half_life_s: float,
) -> None:
    if not _is_number(now):
        raise AvailabilityError(f"now must be a number, got {type(now).__name__}")
    if not _is_number(health_floor) or not 0.0 <= float(health_floor) <= 1.0:
        raise AvailabilityError(f"health_floor must be in [0, 1], got {health_floor!r}")
    if not _is_number(epsilon) or not 0.0 <= float(epsilon) <= 1.0:
        raise AvailabilityError(f"epsilon must be in [0, 1], got {epsilon!r}")
    if not _is_number(half_life_s) or float(half_life_s) < 0:
        raise AvailabilityError(f"half_life_s must be >= 0, got {half_life_s!r}")
    for member in members:
        if not isinstance(member, Member):
            raise AvailabilityError(
                f"members must contain Member entries, got {type(member).__name__}"
            )


def _greedy(alive: list[tuple[int, Member]], now: float, half_life_s: float) -> Member:
    # Sort by (decayed failures, original rank). Original rank is the M1.2
    # price order, so a tie on failures falls through to cheapest-first.
    ordered = sorted(
        alive,
        key=lambda pair: (decayed_failures(pair[1], now, half_life_s), pair[0]),
    )
    return ordered[0][1]


def choose(
    members: Sequence[Member],
    *,
    now: Clock | float,
    rng: Rng,
    health_floor: float = DEFAULT_HEALTH_FLOOR,
    epsilon: float = DEFAULT_EPSILON,
    half_life_s: float = DEFAULT_FAILURE_HALF_LIFE_S,
) -> Decision:
    """Pick one live member from ``members``, or fail closed with ``None``.

    ``now`` is either a clock callable or a fixed epoch second; both are read
    once, so a test can pass a literal. ``rng`` supplies the single random draw
    the ε-greedy branch needs. Members that are cooling down or below
    ``health_floor`` are excluded before any choice is made — a below-floor
    member is never returned, and an empty survivor set yields
    ``Decision(chosen=None, ...)`` rather than an arbitrary pick.

    The greedy order is (decayed failure count, then position in ``members``);
    the input is assumed to already be in the M1.2 price order, so position is
    the final tie-break. With probability ``epsilon`` the choice is uniform over
    the survivors instead (exploration), using exactly one ``rng.random()``
    draw.
    """
    current = now() if callable(now) else now
    _validate_inputs(members, current, health_floor, epsilon, half_life_s)

    alive = [
        (index, member)
        for index, member in enumerate(members)
        if _is_alive(member, current, health_floor)
    ]
    if not alive:
        return Decision(chosen=None, explored=False, alive=0)

    if epsilon > 0.0 and rng.random() < epsilon:
        # Exploration: uniform over the alive members. The draw above is the
        # only randomness consumed, so a seed replays exactly.
        index = int(rng.random() * len(alive))
        index = min(index, len(alive) - 1)  # guard rng.random() == 1.0 edge
        return Decision(chosen=alive[index][1], explored=True, alive=len(alive))

    return Decision(chosen=_greedy(alive, current, half_life_s), explored=False, alive=len(alive))
