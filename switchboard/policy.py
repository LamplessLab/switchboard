"""PLAN 3.3 + PLAN 8.2 — replayable Thompson sampling, with a decision-model seam.

Ledger outcomes update a Beta posterior per provider/model: ``ok`` is a
success (alpha), while ``error`` and ``denied`` are failures (beta). Quality is
deliberately not weighted: M3.2 scores are optional judge labels and mixing
them into online success probability would make the policy depend on evaluation
coverage and judge calibration. This module performs no I/O or random seeding;
both the row loader and beta sampler are injected for offline replay.

PLAN 8.2 adds one seam on top: an external decision model can be *injected* to
pick the route instead of the sampled posterior. The model is never imported
here — it arrives as a :class:`DecisionModel` instance or a factory callable, so
an unconfigured deployment behaves exactly as it did before this module grew the
parameter. The model is advisory and **fails closed**: an exception, a timeout,
or a return value that is not a candidate from the set it was offered falls back
to the deterministic standard policy. It can never crash the request path, and it
can never make the choice random — the fallback is the same pure function the
caller would have run without a model.

PLAN 8.2 also declares :class:`DecisionModelPolicy`, the advisory policy
interface for the request class decision: a policy of that shape is consulted
before the rules policy, and its answer is used only if it names a capability
class. The rules and Thompson policies are unchanged.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from switchboard.providers import COST_TIERS
from switchboard.routing import Candidate
from switchboard.routing_log import OUTCOMES


class Rng(Protocol):
    """Injected source for beta-distributed samples."""

    def betavariate(self, alpha: float, beta: float) -> float: ...


class Clock(Protocol):
    """Injected epoch-second clock, used only to bound a decision-model call."""

    def __call__(self) -> float: ...


class DecisionModel(Protocol):
    """Advisory route chooser supplied by the operator (PLAN 8.2).

    The model receives the candidates it may choose from, in the standard
    policy's deterministic order, plus the observed counts and the rejected-row
    tally. It returns one of those candidates, or ``None`` to abstain. Any other
    return value — a foreign object, a candidate that was not offered, a wrong
    type — is invalid and triggers the standard-policy fallback, as does any
    exception or timeout.
    """

    def decide(
        self,
        candidates: Sequence[Candidate],
        *,
        counts: Mapping[tuple[str, str], Counts],
        rejected_rows: int,
    ) -> Candidate | None: ...


class DecisionModelPolicy(Protocol):
    """Advisory policy for the request class decision (PLAN 8.2).

    A policy of this shape is consulted before the rules policy: it
    receives the request's declared capability class, the message
    length, and the capability names offered to the router. It returns
    a capability class, or ``None`` to abstain (which falls back to
    the rules policy).
    """

    def decide(
        self,
        request_class: str,
        message_length: int,
        capabilities: Sequence[str],
    ) -> str | None: ...


RowLoader = Callable[[], Iterable[object]]

# How long an injected decision model may take before it is treated as failed.
# A request path must not wait on an external model indefinitely.
DEFAULT_DECISION_TIMEOUT_S = 2.0

# Sentinel returned by ``_call_model`` when the model exceeded its budget. It is
# a private object, so it can never be confused with a real ``Candidate``.
_TIMEOUT = object()


@dataclass(frozen=True)
class Counts:
    """Observed successes and failures for one candidate."""

    alpha: int
    beta: int


@dataclass(frozen=True)
class Decision:
    """Policy result, with malformed rows counted for replay diagnostics."""

    chosen: Candidate | None
    counts: Mapping[tuple[str, str], Counts]
    rejected_rows: int


def _row_value(row: object, key: str) -> object:
    if isinstance(row, Mapping):
        return row.get(key)
    return getattr(row, key, None)


def _resolve_model(
    model: DecisionModel | Callable[..., object] | None,
) -> Callable[..., object] | None:
    """Return the callable an injected model exposes, or ``None``.

    A bare callable is used as-is; an object with ``decide`` is bound. Anything
    else is not a usable model — the caller then behaves as if none was given.
    """
    if model is None:
        return None
    decide: object = getattr(model, "decide", None)
    if callable(decide):
        return decide
    if callable(model):
        return model
    return None


def _call_model(
    decide: Callable[..., object],
    ordered: Sequence[Candidate],
    counts: Mapping[tuple[str, str], Counts],
    rejected: int,
    timeout_s: float,
    clock: Clock,
) -> object:
    """Run the model under a deadline; return its value or the timeout sentinel.

    The clock is read twice and never from the wall clock by default. A model
    that raises, or one that is still running when the budget expires, yields the
    sentinel so the caller falls back deterministically.
    """
    started = clock()
    try:
        value = decide(ordered, counts=counts, rejected_rows=rejected)
    except Exception:  # a model failure must never escape onto the request path
        return _TIMEOUT
    if clock() - started > timeout_s:
        return _TIMEOUT
    return value


def _standard(
    ordered: Sequence[Candidate],
    totals: Mapping[tuple[str, str], list[int]],
    counts: Mapping[tuple[str, str], Counts],
    rejected: int,
    rng: Rng,
) -> Decision:
    """The unchanged PLAN 3.3 choice: largest posterior draw, ties by sort order."""
    if not ordered:
        return Decision(chosen=None, counts=counts, rejected_rows=rejected)
    sampled = [(rng.betavariate(*totals[(item.provider, item.name)]), item) for item in ordered]
    # max() keeps the first sorted candidate on exact ties.
    best_score = max(score for score, _ in sampled)
    chosen = next(item for score, item in sampled if score == best_score)
    return Decision(chosen=chosen, counts=counts, rejected_rows=rejected)


def choose(
    candidates: Sequence[Candidate],
    *,
    loader: RowLoader,
    rng: Rng,
    model: DecisionModel | Callable[..., object] | None = None,
    timeout_s: float = DEFAULT_DECISION_TIMEOUT_S,
    clock: Clock = time.monotonic,
) -> Decision:
    """Sample each candidate's posterior and choose the largest draw.

    Each candidate starts with the uniform Beta(1, 1) prior. Rows missing a
    non-empty provider/model or a known outcome are ignored and tallied.
    Equal draws are resolved by (cost tier, provider, model), matching M1.2.

    When ``model`` is given (PLAN 8.2) it is offered the same ordered candidates
    and the same counts, and its answer is used only if it is one of those
    candidates. A model that errors, times out after ``timeout_s``, or answers
    with anything else is discarded and the standard sample decides — the same
    decision this function returns when ``model`` is ``None``. ``clock`` is
    injected so the deadline is testable without sleeping.
    """
    if not callable(loader):
        raise TypeError("loader must be callable")
    ordered = sorted(
        candidates,
        key=lambda item: (COST_TIERS.index(item.cost_tier), item.provider, item.name),
    )
    totals = {(candidate.provider, candidate.name): [1, 1] for candidate in ordered}
    rejected = 0
    for row in loader():
        # The policy's normalized loader contract names this field ``provider``;
        # accept RoutingLog's ``chosen_provider`` spelling as well.
        provider = _row_value(row, "provider")
        if provider is None:
            provider = _row_value(row, "chosen_provider")
        model_name = _row_value(row, "model")
        outcome = _row_value(row, "outcome")
        if (
            not isinstance(provider, str)
            or not provider.strip()
            or not isinstance(model_name, str)
            or not model_name.strip()
            or not isinstance(outcome, str)
            or outcome not in OUTCOMES
        ):
            rejected += 1
            continue
        key = (provider, model_name)
        if key not in totals:
            continue
        totals[key][0 if outcome == "ok" else 1] += 1

    counts = {key: Counts(alpha=values[0], beta=values[1]) for key, values in totals.items()}
    decide = _resolve_model(model)
    if decide is not None and ordered:
        offered = _call_model(decide, ordered, counts, rejected, timeout_s, clock)
        if offered is not _TIMEOUT and any(item is offered for item in ordered):
            assert isinstance(offered, Candidate)
            return Decision(chosen=offered, counts=counts, rejected_rows=rejected)
    return _standard(ordered, totals, counts, rejected, rng)


__all__ = [
    "DEFAULT_DECISION_TIMEOUT_S",
    "Clock",
    "Counts",
    "Decision",
    "DecisionModel",
    "DecisionModelPolicy",
    "Rng",
    "RowLoader",
    "choose",
]
