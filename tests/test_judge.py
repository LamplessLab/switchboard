"""Table-driven policy tests for the offline response judge."""

from __future__ import annotations

import pytest

from switchboard.judge import normalize_answer, score_answer, score_class


@pytest.mark.parametrize(
    ("response", "expected", "score"),
    [
        ("Hello", "Hello", 1.0),
        ("  Hello\n world ", "hello world", 1.0),
        ("Hello!", "hello", 0.0),
        ("", "", 1.0),
        ("same", "different", 0.0),
    ],
)
def test_score_answer_normalized_exact_policy(response: str, expected: str, score: float) -> None:
    assert score_answer(response, expected) == score


def test_normalize_answer_collapses_whitespace_and_casefolds() -> None:
    assert normalize_answer("  STRAẞE\n  TEST ") == "strasse test"


def test_score_class_is_mean_of_paired_scores() -> None:
    assert score_class("text", ["A", "wrong", " C "], ["a", "right", "c"]) == pytest.approx(2 / 3)


@pytest.mark.parametrize(
    ("klass", "responses", "answers"),
    [("unknown", ["a"], ["a"]), ("text", [], []), ("text", ["a"], [])],
)
def test_score_class_rejects_invalid_inputs(
    klass: str, responses: list[str], answers: list[str]
) -> None:
    with pytest.raises(ValueError):
        score_class(klass, responses, answers)
