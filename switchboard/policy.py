"""PLAN 3.3 — replayable Thompson sampling from the routing ledger.

Ledger outcomes update a Beta posterior per provider/model: ``ok`` is a
success (alpha), while ``error`` and ``denied`` are failures (beta). Quality is
deliberately not weighted: M3.2 scores are optional judge labels and mixing
them into online success probability would make the policy depend on evaluation
coverage and judge calibration. This module performs no I/O or random seeding;
both the row loader and beta sampler are injected for offline replay.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from switchboard.providers import COST_TIERS
from switchboard.routing import Candidate
from switchboard.routing_log import OUTCOMES


class Rng(Protocol):
    """Injected source for beta-distributed samples."""

    def betavariate(self, alpha: float, beta: float) -> float: ...


RowLoader = Callable[[], Iterable[object]]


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


def choose(candidates: Sequence[Candidate], *, loader: RowLoader, rng: Rng) -> Decision:
    """Sample each candidate's posterior and choose the largest draw.

    Each candidate starts with the uniform Beta(1, 1) prior. Rows missing a
    non-empty provider/model or a known outcome are ignored and tallied.
    Equal draws are resolved by (cost tier, provider, model), matching M1.2.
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
        model = _row_value(row, "model")
        outcome = _row_value(row, "outcome")
        if (
            not isinstance(provider, str)
            or not provider.strip()
            or not isinstance(model, str)
            or not model.strip()
            or not isinstance(outcome, str)
            or outcome not in OUTCOMES
        ):
            rejected += 1
            continue
        key = (provider, model)
        if key not in totals:
            continue
        totals[key][0 if outcome == "ok" else 1] += 1

    counts = {key: Counts(alpha=values[0], beta=values[1]) for key, values in totals.items()}
    if not ordered:
        return Decision(chosen=None, counts=counts, rejected_rows=rejected)
    sampled = [(rng.betavariate(*totals[(item.provider, item.name)]), item) for item in ordered]
    # max() keeps the first sorted candidate on exact ties.
    best_score = max(score for score, _ in sampled)
    chosen = next(item for score, item in sampled if score == best_score)
    return Decision(chosen=chosen, counts=counts, rejected_rows=rejected)


__all__ = ["Counts", "Decision", "Rng", "RowLoader", "choose"]
