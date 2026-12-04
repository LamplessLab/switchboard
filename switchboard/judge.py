"""Deterministic, offline response scoring against injected golden answers."""

from __future__ import annotations

from collections.abc import Sequence

from switchboard.providers import CAPABILITY_CLASSES


def normalize_answer(answer: str) -> str:
    """Normalize by trimming, collapsing whitespace, and case-folding."""
    return " ".join(answer.split()).casefold()


def score_answer(response: str, expected: str) -> float:
    """Return 1.0 for normalized exact equality, otherwise 0.0."""
    return float(normalize_answer(response) == normalize_answer(expected))


def score_class(klass: str, responses: Sequence[str], expected_answers: Sequence[str]) -> float:
    """Return the fraction of responses matching their paired golden answers.

    Class membership is validated for consistency with the routing vocabulary.
    Inputs are paired in order and must have the same non-zero length.
    """
    if klass not in CAPABILITY_CLASSES:
        raise ValueError(f"unknown capability class: {klass!r}")
    if not responses or len(responses) != len(expected_answers):
        raise ValueError("responses and expected_answers must have the same non-zero length")
    return sum(
        score_answer(response, expected)
        for response, expected in zip(responses, expected_answers, strict=True)
    ) / len(responses)


__all__ = ["normalize_answer", "score_answer", "score_class"]
