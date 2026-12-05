"""PLAN 8.2 — decision model plug-in tests.

The decider is exercised through a stubbed HTTP transport (never the
network), the fallback path is proven with a decider that raises,
returns ``None``, or answers with an unknown class, and the config
layer is proven to reject malformed ``decision_model`` mappings.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from switchboard.config import load_config
from switchboard.decider import (
    API_KEY_ENV,
    DECISION_QUESTIONS,
    DECISIONS_URL,
    DEFAULT_MODEL,
    MAX_TIMEOUT_S,
    FallbackPolicy,
    OpenRouterDecider,
    RulesPolicy,
    create_policy,
)
from switchboard.policy import DecisionModelPolicy
from switchboard.providers import ValidationError

AUTH_ENV = {"SWITCHBOARD_AUTH_TOKEN": "test-token"}

# The pinned decision model: the non-free perplexity/pplx-decider-v1.3
# 404s on the Decisions API; this one is the working ID.
DECISION_MODEL = "perplexity/pplx-decider-v1.3:free"

VALID = {
    "providers": [
        {
            "name": "local",
            "kind": "local",
            "base_url": "http://localhost:11434/v1",
            "models": [{"name": "model-a", "capabilities": ["text"]}],
            "cost_tier": "free",
        }
    ],
    "auth": {"mode": "single"},
    "spend_caps": {"ceiling_usd": 3.0, "window_s": 3600},
}


def _write(tmp_path: Path, config: object) -> Path:
    path = tmp_path / "switchboard.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


def _load(tmp_path: Path, config: object) -> Any:
    return load_config(_write(tmp_path, config), env=AUTH_ENV)


def _fake_post(payload: object) -> tuple[Any, dict[str, Any]]:
    """Return a stub transport plus a dict capturing its arguments."""

    captured: dict[str, Any] = {}

    def post(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = body
        captured["timeout"] = timeout
        return payload

    return post, captured


def _decision_payload(choice: str) -> dict[str, Any]:
    """A stubbed Decisions API response with one ``choice`` answer."""
    return {
        "model": DECISION_MODEL,
        "answers": {
            "klass": {
                "type": "choice",
                "choice": choice,
                "probabilities": dict.fromkeys(("text", "long", "vision", "fast", "default"), 0.2),
                "confidence": 0.9,
            }
        },
        "usage": {"input_tokens": 10, "output_tokens": 5, "cost": 0.0},
    }


def test_decider_returns_class_from_stubbed_http_layer() -> None:
    post, captured = _fake_post(_decision_payload("fast"))
    decider = OpenRouterDecider(DECISION_MODEL, api_key="secret", post=post)
    assert decider.decide("text", 12, ["text", "vision"]) == "fast"
    assert captured["url"] == DECISIONS_URL
    assert captured["timeout"] == MAX_TIMEOUT_S
    assert captured["headers"]["Authorization"] == "Bearer secret"
    body = captured["body"]
    assert body["model"] == DECISION_MODEL
    assert "messages" not in body  # the Decisions API takes no chat messages
    assert body["questions"] == DECISION_QUESTIONS
    assert isinstance(body["state"], str)
    state = json.loads(body["state"])
    assert set(state) == {"message_length", "preview"}
    assert state["message_length"] == 12
    assert "text" in state["preview"]


def test_decider_defaults_to_pinned_model() -> None:
    post, captured = _fake_post(_decision_payload("text"))
    decider = OpenRouterDecider(api_key="k", post=post)
    assert decider.decide("text", 0, []) == "text"
    assert captured["body"]["model"] == DEFAULT_MODEL


def test_decider_reads_api_key_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(API_KEY_ENV, "env-secret")
    post, captured = _fake_post(_decision_payload("text"))
    decider = OpenRouterDecider(DECISION_MODEL, post=post)
    assert decider.decide("text", 1, []) == "text"
    assert captured["headers"]["Authorization"] == "Bearer env-secret"


def test_decider_timeout_is_capped_at_three_seconds() -> None:
    post, captured = _fake_post(_decision_payload("text"))
    decider = OpenRouterDecider(DECISION_MODEL, api_key="k", timeout=99.0, post=post)
    assert decider.decide("text", 0, []) == "text"
    assert captured["timeout"] == MAX_TIMEOUT_S


def test_decider_without_api_key_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    decider = OpenRouterDecider(DECISION_MODEL)
    assert decider.decide("text", 0, []) is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"answers": None},
        {"answers": {}},
        {"answers": {"klass": None}},
        {"answers": {"klass": "fast"}},
        {"answers": {"klass": {"type": "noul"}}},
        {"answers": {"klass": {"type": "choice", "choice": "nope"}}},
        {"answers": {"klass": {"type": "choice"}}},
        {"answers": {"klass": {"type": "refusal"}}},
        "not-a-dict",
    ],
)
def test_decider_rejects_bad_payloads(payload: object) -> None:
    post, _ = _fake_post(payload)
    decider = OpenRouterDecider(DECISION_MODEL, api_key="k", post=post)
    assert decider.decide("text", 0, []) is None


@pytest.mark.parametrize("klass", ["text", "long", "vision", "fast", "default"])
def test_decider_accepts_known_classes(klass: str) -> None:
    post, _ = _fake_post(_decision_payload(klass))
    decider = OpenRouterDecider(DECISION_MODEL, api_key="k", post=post)
    assert decider.decide("text", 0, []) == klass


def test_decider_never_raises_on_transport_failure() -> None:
    def boom(*args: object, **kwargs: object) -> dict[str, object]:
        raise TimeoutError("dead")

    decider = OpenRouterDecider(DECISION_MODEL, api_key="k", post=boom)
    assert decider.decide("text", 0, []) is None


def test_fallback_policy_uses_decider_answer() -> None:
    post, _ = _fake_post(_decision_payload("fast"))
    policy = FallbackPolicy(OpenRouterDecider(DECISION_MODEL, api_key="k", post=post))
    assert policy.decide("text", 5, []) == "fast"


def test_fallback_policy_falls_back_to_rules_when_decider_fails() -> None:
    def boom(*args: object, **kwargs: object) -> dict[str, object]:
        raise TimeoutError("dead")

    policy = FallbackPolicy(OpenRouterDecider(DECISION_MODEL, api_key="k", post=boom))
    assert policy.decide("vision", 4, ["image"]) == "vision"


def test_fallback_policy_falls_back_when_decider_abstains() -> None:
    # No api_key -> decider abstains; rules policy decides. The rules
    # policy keeps a known request class and ignores message_length
    # (rule_class discards it), so "text" stays "text" — there is no
    # tiny-message-to-fast mapping in the rules.
    policy = FallbackPolicy(OpenRouterDecider(DECISION_MODEL))
    assert policy.decide("text", 1, []) == "text"


def test_fallback_policy_falls_back_on_unknown_decider_class() -> None:
    post, _ = _fake_post(_decision_payload("nope"))
    policy = FallbackPolicy(OpenRouterDecider(DECISION_MODEL, api_key="k", post=post))
    assert policy.decide("nonsense", 0, []) == "text"


def test_fallback_policy_falls_back_when_decider_raises() -> None:
    class BadDecider:
        def decide(self, request_class: str, message_length: int, capabilities: list[str]) -> str:
            raise RuntimeError("dead")

    policy = FallbackPolicy(BadDecider())
    assert policy.decide("vision", 2, []) == "vision"


def test_create_policy_enabled_builds_fallback_policy() -> None:
    policy = create_policy({"enabled": True, "model": DECISION_MODEL, "provider": "openrouter"})
    assert isinstance(policy, FallbackPolicy)


def test_create_policy_disabled_keeps_pure_rules() -> None:
    policy = create_policy({"enabled": False, "model": DECISION_MODEL, "provider": "openrouter"})
    assert isinstance(policy, RulesPolicy)
    assert policy.decide("vision", 3, []) == "vision"


def test_create_policy_none_is_pure_rules() -> None:
    assert isinstance(create_policy(None), RulesPolicy)


def test_create_policy_accepts_full_config_mapping() -> None:
    policy = create_policy(
        {
            "decision_model": {
                "enabled": True,
                "model": DECISION_MODEL,
                "provider": "openrouter",
            }
        }
    )
    assert isinstance(policy, FallbackPolicy)


def test_decision_model_policy_protocol_is_declared() -> None:
    assert DecisionModelPolicy is not None


# --- config validation ------------------------------------------------------


def test_decision_model_config_loads(tmp_path: Path) -> None:
    config = {
        **VALID,
        "decision_model": {
            "model": DECISION_MODEL,
            "provider": "openrouter",
            "enabled": True,
        },
    }
    loaded = _load(tmp_path, config)
    assert loaded.decision_model == {
        "model": DECISION_MODEL,
        "provider": "openrouter",
        "enabled": True,
    }


def test_enabled_false_config_loads_and_keeps_rules(tmp_path: Path) -> None:
    config = {
        **VALID,
        "decision_model": {
            "model": DECISION_MODEL,
            "provider": "openrouter",
            "enabled": False,
        },
    }
    loaded = _load(tmp_path, config)
    policy = create_policy(loaded.decision_model)
    assert isinstance(policy, RulesPolicy)


def test_missing_decision_model_keeps_pure_rules(tmp_path: Path) -> None:
    loaded = _load(tmp_path, VALID)
    assert loaded.decision_model is None
    assert isinstance(create_policy(loaded.decision_model), RulesPolicy)


def test_decision_model_must_be_a_mapping(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="decision_model must be a mapping"):
        _load(tmp_path, {**VALID, "decision_model": ["nope"]})


@pytest.mark.parametrize(
    "decision_model",
    [
        {"model": DECISION_MODEL},
        {"model": DECISION_MODEL, "enabled": True},
        {"provider": "openrouter", "enabled": True},
        {"model": DECISION_MODEL, "provider": "openrouter"},
    ],
)
def test_decision_model_requires_all_fields(
    tmp_path: Path, decision_model: dict[str, object]
) -> None:
    with pytest.raises(ValidationError, match="decision_model must define"):
        _load(tmp_path, {**VALID, "decision_model": decision_model})


def test_decision_model_rejects_unknown_field(tmp_path: Path) -> None:
    decision_model = {"model": "m", "provider": "openrouter", "enabled": True, "typo": 1}
    with pytest.raises(ValidationError, match="decision_model: unknown field"):
        _load(tmp_path, {**VALID, "decision_model": decision_model})


@pytest.mark.parametrize("bad", ["yes", 1, None])
def test_decision_model_enabled_must_be_boolean(tmp_path: Path, bad: object) -> None:
    decision_model = {"model": "m", "provider": "openrouter", "enabled": bad}
    with pytest.raises(ValidationError, match=r"decision_model\.enabled must be a boolean"):
        _load(tmp_path, {**VALID, "decision_model": decision_model})


@pytest.mark.parametrize("bad", [5, "", "   "])
def test_decision_model_model_must_be_non_empty_string(tmp_path: Path, bad: object) -> None:
    decision_model = {"model": bad, "provider": "openrouter", "enabled": True}
    with pytest.raises(ValidationError, match=r"decision_model\.model must be a non-empty string"):
        _load(tmp_path, {**VALID, "decision_model": decision_model})


@pytest.mark.parametrize("bad", [5, "", "   "])
def test_decision_model_provider_must_be_non_empty_string(tmp_path: Path, bad: object) -> None:
    decision_model = {"model": "m", "provider": bad, "enabled": True}
    with pytest.raises(
        ValidationError, match=r"decision_model\.provider must be a non-empty string"
    ):
        _load(tmp_path, {**VALID, "decision_model": decision_model})
