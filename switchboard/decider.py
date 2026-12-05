"""PLAN 8.2 — OpenRouter decision model client and rules fallback.

The decision model is advisory: it classifies a request (its declared
capability class, the message length, and the capability names offered
to the router) and its answer is used only if it names a known
capability class. Every failure — missing API key, HTTP error,
malformed answer, or timeout — is reported as ``None`` so the caller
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

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
API_KEY_ENV = "OPENROUTER_API_KEY"
MAX_TIMEOUT_S = 3.0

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


def _class_from_payload(payload: object) -> str | None:
    """Extract the ``class`` from an OpenRouter chat completion payload."""
    if not isinstance(payload, dict):
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, Mapping):
        return None
    message = first.get("message")
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("class")
    if not _is_capability_class(value):
        return None
    return value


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
    """Advisory decision model backed by an OpenRouter chat completion.

    The API key is read from :data:`API_KEY_ENV` unless one is injected.
    The key is used only in the request headers and is never stored,
    logged, or included in any error path.
    """

    def __init__(
        self,
        model: str,
        *,
        api_key: str | None = None,
        timeout: float = MAX_TIMEOUT_S,
        url: str = OPENROUTER_URL,
        post: Transport | None = None,
    ) -> None:
        self.model = model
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
            summary = json.dumps(
                {
                    "request_class": request_class,
                    "message_length": message_length,
                    "capabilities": list(capabilities),
                },
                separators=(",", ":"),
            )
            body: dict[str, Any] = {
                "model": self.model,
                "messages": [{"role": "user", "content": summary}],
                "response_format": {"type": "json_object"},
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
    "MAX_TIMEOUT_S",
    "OPENROUTER_URL",
    "FallbackPolicy",
    "OpenRouterDecider",
    "RulesPolicy",
    "create_policy",
    "rule_class",
]
