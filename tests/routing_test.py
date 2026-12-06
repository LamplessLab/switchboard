"""PLAN 1.2 — capability routing tests.

Table-driven and deterministic: every case is an in-memory provider pool, no
network, no clock, no randomness. Assertions name the expected ranking, so a
change in the superset rule or the tie-break order fails a case rather than
restating the implementation.
"""

from __future__ import annotations

import pytest

from switchboard.providers import CAPABILITY_CLASSES, COST_TIERS, Model, Provider
from switchboard.routing import (
    Candidate,
    RoutingError,
    rank_candidates,
    required_class,
    required_classes,
    select_models,
    select_models_for,
)


def _provider(name: str, cost_tier: str, models: list[tuple[str, frozenset[str]]]) -> Provider:
    return Provider(
        name=name,
        kind="remote",
        base_url=f"https://{name}.example/v1",
        models=tuple(Model(model_name, caps) for model_name, caps in models),
        cost_tier=cost_tier,
    )


# name -> (tier, {classes}); the pool every table case routes over.
POOL = [
    _provider("alpha", "premium", [("alpha-large", frozenset({"text", "vision", "long"}))]),
    _provider("bravo", "free", [("bravo-mini", frozenset({"text", "fast"}))]),
    _provider("charlie", "cheap", [("charlie-pro", frozenset({"text", "vision"}))]),
    _provider("delta", "cheap", [("delta-flash", frozenset({"text"}))]),
    _provider("echo", "mid", [("echo-mid", frozenset({"text", "long"}))]),
]


def _names(candidates: list[Candidate]) -> list[str]:
    return [candidate.name for candidate in candidates]


# requirement -> the ranking it must produce over POOL.
SELECT_CASES = [
    (
        "text request",
        {"class": "text"},
        ["bravo-mini", "charlie-pro", "delta-flash", "echo-mid", "alpha-large"],
    ),
    ("vision request", {"class": "vision"}, ["charlie-pro", "alpha-large"]),
    ("long request", {"class": "long"}, ["echo-mid", "alpha-large"]),
    ("fast request", {"class": "fast"}, ["bravo-mini"]),
    ("default request", {"class": "default"}, []),
]


@pytest.mark.parametrize(("label", "requirement", "expected"), SELECT_CASES)
def test_select_models_table(label: str, requirement: dict[str, str], expected: list[str]) -> None:
    assert _names(select_models(POOL, requirement)) == expected, label


def test_superset_not_equality() -> None:
    """A vision model is a valid fallback for a text request, and loses on price."""
    ranking = _names(select_models(POOL, {"class": "text"}))
    assert ranking.index("charlie-pro") < ranking.index("alpha-large")
    assert "charlie-pro" in ranking


def test_tie_break_prefers_cheaper_tier_then_provider_then_model() -> None:
    pool = [
        _provider("zeta", "mid", [("zeta-a", frozenset({"text"}))]),
        _provider("beta", "cheap", [("beta-z", frozenset({"text"}))]),
        _provider("alpha", "cheap", [("alpha-z", frozenset({"text"}))]),
        _provider("alpha", "cheap", [("alpha-a", frozenset({"text"}))]),
        _provider("omega", "free", [("omega-only", frozenset({"text"}))]),
    ]
    assert _names(select_models(pool, {"class": "text"})) == [
        "omega-only",
        "alpha-a",
        "alpha-z",
        "beta-z",
        "zeta-a",
    ]


def test_equal_tier_and_equal_provider_falls_through_to_model_name() -> None:
    pool = [
        _provider("solo", "mid", [("solo-b", frozenset({"text"})), ("solo-a", frozenset({"text"}))])
    ]
    assert _names(select_models(pool, {"class": "text"})) == ["solo-a", "solo-b"]


def test_tier_order_matches_cost_tiers() -> None:
    pool = [
        _provider(tier, tier, [(f"{tier}-model", frozenset({"text"}))])
        for tier in reversed(COST_TIERS)
    ]
    assert _names(select_models(pool, {"class": "text"})) == [
        f"{tier}-model" for tier in COST_TIERS
    ]


def test_ranking_is_deterministic_across_runs() -> None:
    first = _names(select_models(POOL, {"class": "text"}))
    second = _names(select_models(POOL, {"class": "text"}))
    assert first == second


def test_empty_pool_yields_no_candidates() -> None:
    assert select_models([], {"class": "text"}) == []


def test_pool_without_the_class_yields_no_candidates() -> None:
    pool = [_provider("solo", "free", [("solo-text", frozenset({"text"}))])]
    assert select_models(pool, {"class": "vision"}) == []


def test_candidate_carries_its_upstream_and_tier() -> None:
    (candidate,) = select_models(POOL, {"class": "fast"})
    assert candidate.provider == "bravo"
    assert candidate.cost_tier == "free"
    assert candidate.model.has("fast")


UNKNOWN_REQUIREMENT_CASES = [
    ("unknown class", {"class": "audio"}),
    ("empty class", {"class": "   "}),
    ("non-string class", {"class": 7}),
    ("missing class", {}),
    ("unknown key", {"class": "text", "modality": "image"}),
    ("not a mapping", "text"),
]


@pytest.mark.parametrize(("label", "requirement"), UNKNOWN_REQUIREMENT_CASES)
def test_unknown_requirement_fails_closed(label: str, requirement: object) -> None:
    with pytest.raises(RoutingError):
        select_models(POOL, requirement)
    with pytest.raises(RoutingError):
        required_class(requirement)


def test_every_declared_class_is_routable() -> None:
    """Each class in the vocabulary maps to a class, and only to itself."""
    for capability in sorted(CAPABILITY_CLASSES):
        assert required_class({"class": capability}) == capability


def test_required_classes_collects_and_deduplicates() -> None:
    assert required_classes([{"class": "vision"}, {"class": "vision"}]) == frozenset({"vision"})
    assert required_classes([{"class": "text"}, {"class": "long"}]) == frozenset({"text", "long"})


def test_select_models_for_requires_every_class() -> None:
    assert _names(select_models_for(POOL, [{"class": "text"}, {"class": "long"}])) == [
        "echo-mid",
        "alpha-large",
    ]
    assert _names(select_models_for(POOL, [{"class": "text"}, {"class": "vision"}])) == [
        "charlie-pro",
        "alpha-large",
    ]
    assert select_models_for(POOL, [{"class": "fast"}, {"class": "long"}]) == []


def test_select_models_for_rejects_empty_requirements() -> None:
    with pytest.raises(RoutingError):
        select_models_for(POOL, [])


def test_select_models_for_rejects_unknown_requirement() -> None:
    with pytest.raises(RoutingError):
        select_models_for(POOL, [{"class": "text"}, {"class": "audio"}])


def test_rank_candidates_does_not_mutate_the_pool() -> None:
    before = [(provider.name, [model.name for model in provider.models]) for provider in POOL]
    rank_candidates(POOL, frozenset({"text"}))
    after = [(provider.name, [model.name for model in provider.models]) for provider in POOL]
    assert before == after


def test_rank_orders_candidates_within_tier() -> None:
    # Within a cost tier, the highest-rank (most capable) model must come
    # first so a small specialist like Bolt acts as the tier's fallback.
    models = (
        Model("bolt", frozenset({"text"}), rank=10),
        Model("super", frozenset({"text"}), rank=95),
        Model("mid", frozenset({"text"}), rank=50),
    )
    prov = Provider(
        name="f",
        kind="remote",
        base_url="https://f.example/v1",
        models=models,
        cost_tier="free",
    )
    names = _names(rank_candidates([prov], frozenset({"text"})))
    assert names == ["super", "mid", "bolt"]


def test_rank_default_zero_keeps_legacy_order() -> None:
    # Models without a rank all score 0; the legacy (provider, model) tie-break
    # must still apply unchanged.
    models = (
        Model("b-model", frozenset({"text"})),
        Model("a-model", frozenset({"text"})),
    )
    prov = Provider(
        name="f",
        kind="remote",
        base_url="https://f.example/v1",
        models=models,
        cost_tier="free",
    )
    names = _names(rank_candidates([prov], frozenset({"text"})))
    assert names == ["a-model", "b-model"]
