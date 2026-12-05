"""PLAN 8.2 — OpenRouter decision model client and rules fallback.

The decision model is advisory: it classifies a request with the
Decisions API (one ``choice`` question over the capability classes)
and its answer is used only if it names a known capability class.
Every failure — missing API key, HTTP error, malformed response,
unknown class, or timeout — is reported as ``None`` so the caller
falls back to the rules policy; a dead decider can never fail a
request.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib import request as urlrequest

from switchboard.policy import DecisionModelPolicy
from switchboard.providers import CAPABILITY_CLASSES

DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
API_KEY_ENV = "OPENROUTER_API_KEY"
MAX_TIMEOUT_S = 3.0

# The pinned decision model: the non-free perplexity/pplx-decider-v1.3
# 404s on the Decisions API, this ID is the working one.
DEFAULT_MODEL = "perplexity/pplx-decider-v1.3:free"

# The Decisions API question that classifies the request: pick one
# capability class. ``criteria`` maps each class to a definition.
DECISION_QUESTION = "klass"
DECISION_QUESTIONS: dict[str, dict[str, Any]] = {
    DECISION_QUESTION: {
        "type": "choice",
        "instructions": "Pick the capability class for this request.",
        "criteria": {
            "text": "ordinary text",
            "long": "long output or long context",
            "vision": "image understanding",
            "fast": "tiny quick request",
            "default": "other",
        },
    }
}

# A transport posts a JSON body to an endpoint and returns the parsed
# JSON object response; tests stub this layer instead of the network.
Transport = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]


def _is_capability_class(value: object) -> bool:
    return isinstance(value, str) and value in CAPABILITY_CLASSES


def _urllib_post(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
) -> dict[str, Any]:
    """POST a JSON body with stdlib urllib and return the JSON object."""
    data = json.dumps(body).encode("utf-8")
    req = urlrequest.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
    with urlrequest.urlopen(req, timeout=timeout) as response:  # noqa: S310
        raw = response.read()
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("decision model response must be a JSON object")
    return payload


def _state(request_class: str, message_length: int, capabilities: Sequence[str]) -> str:
    """Build the JSON-string state: the message length and a short preview."""
    preview_parts = [request_class, f"message_length={message_length}"]
    if capabilities:
        preview_parts.append("capabilities=" + ",".join(capabilities))
    state = json.dumps(
        {"message_length": message_length, "preview": " ".join(preview_parts)},
        separators=(",", ":"),
    )
    return state


def _class_from_payload(payload: object) -> str | None:
    """Extract the validated class from a Decisions API payload."""
    if not isinstance(payload, dict):
        return None
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        return None
    answer = answers.get(DECISION_QUESTION)
    if not isinstance(answer, Mapping):
        return None
    if answer.get("type", "choice") != "choice":
        return None
    choice = answer.get("choice")
    if not _is_capability_class(choice):
        return None
    return choice


def rule_class(request_class: str, message_length: int, capabilities: Sequence[str]) -> str:
    """Pure rules: keep a known class; anything else defaults to text."""
    del message_length, capabilities
    return request_class if _is_capability_class(request_class) else "text"


class RulesPolicy:
    """The rules policy: a pure function of the request, with no I/O."""

    def decide(
        self,
        request_class: str,
        message_length: int,
        capabilities: Sequence[str],
    ) -> str:
        return rule_class(request_class, message_length, capabilities)


class OpenRouterDecider:
    """Advisory decision model backed by the OpenRouter Decisions API.

    The API key is read from :data:`API_KEY_ENV` unless one is injected.
    The key is used only in the request headers and is never stored,
    logged, or included in any error path.
    """

    def __init__(
        self,
        model: str | None = None,
        *,
        api_key: str | None = None,
        timeout: float = MAX_TIMEOUT_S,
        url: str = DECISIONS_URL,
        post: Transport | None = None,
    ) -> None:
        self.model = model if model is not None else DEFAULT_MODEL
        self._api_key = api_key
        self._timeout = min(timeout, MAX_TIMEOUT_S)
        self._url = url
        self._post = post if post is not None else _urllib_post

    def decide(
        self,
        request_class: str,
        message_length: int,
        capabilities: Sequence[str],
    ) -> str | None:
        try:
            api_key = self._api_key if self._api_key is not None else os.environ.get(API_KEY_ENV)
            if not api_key:
                return None
            body: dict[str, Any] = {
                "model": self.model,
                "state": _state(request_class, message_length, capabilities),
                "questions": DECISION_QUESTIONS,
            }
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            payload = self._post(self._url, headers, body, self._timeout)
            return _class_from_payload(payload)
        except Exception:
            # A decision model failure must never escape onto the request path.
            return None


class FallbackPolicy:
    """Consults the decision model first; falls back to the rules policy.

    The decider's answer is used only if it names a known capability
    class. ``None``, an unknown class, an exception, or a timeout
    fall back to the rules policy, so a dead decider never fails a
    request.
    """

    def __init__(
        self,
        decider: DecisionModelPolicy | None,
        rules: RulesPolicy | None = None,
    ) -> None:
        self._decider = decider
        self._rules = rules if rules is not None else RulesPolicy()

    def decide(
        self,
        request_class: str,
        message_length: int,
        capabilities: Sequence[str],
    ) -> str:
        if self._decider is not None:
            try:
                choice = self._decider.decide(request_class, message_length, capabilities)
            except Exception:
                choice = None
            if isinstance(choice, str) and choice in CAPABILITY_CLASSES:
                return choice
        return self._rules.decide(request_class, message_length, capabilities)


def create_policy(config: Mapping[str, object] | None = None) -> RulesPolicy | FallbackPolicy:
    """Build the policy for a config or a ``decision_model`` mapping.

    ``None``, an absent or disabled ``decision_model``, or a missing
    model name yields the pure rules policy; an enabled model yields
    a :class:`FallbackPolicy` that consults the decider first.
    """
    options: Mapping[str, object] | None = config
    if config is not None and "decision_model" in config:
        decision_model = config["decision_model"]
        if isinstance(decision_model, Mapping):
            options = decision_model
    if not isinstance(options, Mapping) or not options.get("enabled", False):
        return RulesPolicy()
    model = options.get("model")
    if not isinstance(model, str) or not model.strip():
        return RulesPolicy()
    return FallbackPolicy(OpenRouterDecider(model.strip()))


__all__ = [
    "API_KEY_ENV",
    "DECISIONS_URL",
    "DECISION_QUESTION",
    "DECISION_QUESTIONS",
    "DEFAULT_MODEL",
    "MAX_TIMEOUT_S",
    "FallbackPolicy",
    "OpenRouterDecider",
    "RulesPolicy",
    "create_policy",
    "rule_class",
]
