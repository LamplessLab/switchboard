"""PLAN 8.1 — ACP / local-terminal aggregator.

A *thin* aggregated surface over the same routing core the OpenAI and Anthropic
surfaces use. An ACP (Agent Client Protocol) client — or a local terminal that
speaks the same session shape — sends a session request; the aggregator routes
it through the identical capability → availability → cost-gate pipeline and
returns an aggregated result envelope.

This module owns no routing, no cost model and no auth policy of its own:

* **Same auth.** ``SWITCHBOARD_AUTH_TOKEN`` with a constant-time compare; an
  unset/empty token fails closed before any upstream call.
* **Same fail-closed cost gate.** An unroutable or over-ceiling request is
  rejected before an upstream call is made.
* **Same capability routing.** ``select_models`` + ``choose`` + the breaker, in
  the same order as :mod:`switchboard.server`.
* **Surface-agnostic providers.** Provider records are read, never mutated.
* **Stdlib only.** No new runtime dependency; no network, no sleep — the
  transport and clock are injected, so a test is fully deterministic.

The translation functions (:func:`translate_acp_request`,
:func:`translate_acp_response`) are pure and table-tested. :class:`ACPRouter`
is the in-process aggregator: it carries the same config the HTTP surfaces use
and returns a result envelope (or raises a fail-closed error) without ever
touching a socket on its own.
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from switchboard.availability import BreakerState, Member, breaker_transition, choose
from switchboard.cost import Window, estimate_tokens, expected_cost, gate
from switchboard.providers import Provider
from switchboard.routing import Candidate, RoutingError, select_models

Transport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, dict[str, Any]]]
Clock = Callable[[], float]
Rng = Any  # object with random() -> float, like random.Random

_AUTH_ENV = "SWITCHBOARD_AUTH_TOKEN"

# The closed ACP session-status vocabulary the aggregator reports.
SESSION_STARTED = "started"
SESSION_COMPLETED = "completed"
SESSION_REJECTED = "rejected"
SESSION_STATUSES = frozenset({SESSION_STARTED, SESSION_COMPLETED, SESSION_REJECTED})


class _DeterministicRng:
    def random(self) -> float:
        return 0.99


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class ACPError(ValueError):
    """A malformed ACP request, or a fail-closed routing/cost rejection.

    ``status`` is the session status the envelope carries; ``code`` is a stable
    machine-readable reason. The message never carries credential material.
    """

    def __init__(self, message: str, *, code: str, status: str = SESSION_REJECTED) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


# ---------------------------------------------------------------------------
# Pure shape translation
# ---------------------------------------------------------------------------


def _prompt_to_text(prompt: object) -> tuple[str, bool]:
    """Flatten an ACP prompt into ``(text, has_image)``.

    A prompt is a string or a list of content blocks, mirroring the Anthropic
    content shape. Only ``text`` blocks contribute to the estimate; an ``image``
    block flips ``has_image`` so the request routes to the vision class.
    """
    if isinstance(prompt, str):
        return prompt, False
    if not isinstance(prompt, list):
        return "", False
    parts: list[str] = []
    has_image = False
    for block in prompt:
        if not isinstance(block, Mapping):
            continue
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            parts.append(str(block["text"]))
        elif block_type == "image":
            has_image = True
    return "\n".join(parts), has_image


def translate_acp_request(body: Mapping[str, Any]) -> dict[str, Any]:
    """Translate an ACP session request into the core's payload shape.

    The output is the OpenAI-style mapping the routing core and cost gate
    consume: ``model`` / ``messages`` / ``max_tokens`` plus an
    ``x_switchboard_class`` hint. Pure and total: a malformed request raises
    :class:`ACPError` naming the problem, never a half-translated payload.
    """
    if not isinstance(body, Mapping):
        raise ACPError("request must be a mapping", code="invalid_request")

    model = body.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ACPError("model must be a non-empty string", code="invalid_request")

    prompt = body.get("prompt")
    if prompt is None:
        raise ACPError("prompt is required", code="invalid_request")
    text, has_image = _prompt_to_text(prompt)

    max_tokens = body.get("max_tokens", 256)
    if not _is_number(max_tokens) or float(max_tokens) < 0:
        raise ACPError("max_tokens must be a non-negative number", code="invalid_request")

    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": text}],
        "max_tokens": int(float(max_tokens)),
        "stream": False,
        "x_switchboard_class": "vision" if has_image else "text",
    }
    if isinstance(model, str) and model.strip() and model.strip().lower() != "auto":
        payload["model"] = model.strip()
    return payload


def translate_acp_response(
    payload: Mapping[str, Any],
    model: str,
    *,
    session_id: str,
    status: str = SESSION_COMPLETED,
) -> dict[str, Any]:
    """Translate an OpenAI-shaped reply into an ACP result envelope.

    Pure and total: a reply without ``choices`` yields an envelope with empty
    ``output`` rather than raising.
    """
    if status not in SESSION_STATUSES:
        raise ACPError(f"unknown session status {status!r}", code="invalid_status")
    choices = payload.get("choices")
    output = ""
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            message = first.get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                output = str(message["content"])
    usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
    return {
        "session_id": session_id,
        "status": status,
        "model": model,
        "output": output,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens", 0))
            if isinstance(usage, Mapping) and _is_number(usage.get("prompt_tokens"))
            else 0,
            "output_tokens": int(usage.get("completion_tokens", 0))
            if isinstance(usage, Mapping) and _is_number(usage.get("completion_tokens"))
            else 0,
        },
    }


def translate_acp_error(exc: ACPError, *, session_id: str) -> dict[str, Any]:
    """A fail-closed ACP envelope for a rejected session."""
    return {
        "session_id": session_id,
        "status": exc.status,
        "error": {"code": exc.code, "message": str(exc)},
    }


# ---------------------------------------------------------------------------
# Config + routing core reuse
# ---------------------------------------------------------------------------


@dataclass
class ACPConfig:
    """The ACP aggregator's runtime config.

    Reuses the same ``Provider`` pool, price ``sheet``, spend ceiling, breaker
    and RNG as the HTTP surfaces. ``env`` is injected (tests) and falls back to
    the process environment for ``SWITCHBOARD_AUTH_TOKEN``.
    """

    providers: Sequence[Provider]
    sheet: Mapping[str, Any]
    ceiling_usd: float = 1.0
    window_s: float = 3600.0
    now: Clock = lambda: 0.0
    rng: Rng = None
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_s: float = 30.0
    breaker_failure_threshold: int = 3
    breaker_cooldown_s: float = 30.0
    breaker_states: dict[str, BreakerState] = field(default_factory=dict, repr=False)
    ledger: list[dict[str, object]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.rng is None:
            self.rng = _DeterministicRng()


def _expected_token(env: Mapping[str, str]) -> str:
    token = env.get(_AUTH_ENV)
    if token is None:
        token = os.environ.get(_AUTH_ENV, "")
    return token or ""


def _token_matches(presented: object, expected: str) -> bool:
    """Constant-time token check; a non-string or empty expected fails closed."""
    if not expected or not isinstance(presented, str) or not presented:
        return False
    return hmac.compare_digest(presented, expected)


def _candidates_for_class(providers: Sequence[Provider], class_name: str) -> list[Candidate]:
    return select_models(providers, {"class": class_name})


def _provider_by_name(providers: Sequence[Provider], name: str) -> Provider:
    for provider in providers:
        if provider.name == name:
            return provider
    raise LookupError(f"unknown provider {name!r}")


class ACPRouter:
    """In-process ACP aggregator over the shared routing core.

    One instance carries the config (pool, sheet, ceiling, breaker, ledger) and
    routes session requests. It never opens a socket: the upstream HTTP call is
    an injected ``transport``, so a test drives it with a fake and a literal
    clock — no network, no sleep.
    """

    def __init__(self, config: ACPConfig, *, transport: Transport | None = None) -> None:
        self.config = config
        self._transport = transport

    def authorize(self, presented: object) -> bool:
        """Constant-time bearer check against the configured token."""
        return _token_matches(presented, _expected_token(self.config.env))

    def _select_candidate(self, payload: Mapping[str, Any]) -> Candidate:
        config = self.config
        class_name = payload.get("x_switchboard_class", "text")
        if not isinstance(class_name, str):
            raise ACPError("x_switchboard_class must be a string", code="invalid_request")
        requested = payload.get("model")
        requested_name: str | None = None
        if requested is not None:
            if not isinstance(requested, str) or not requested.strip():
                raise ACPError("model must be a non-empty string", code="invalid_request")
            requested_name = requested.strip()
            if requested_name.lower() == "auto":
                requested_name = None

        now = config.now()
        ranked = _candidates_for_class(config.providers, class_name)
        available: list[Candidate] = []
        for candidate in ranked:
            state = breaker_transition(
                config.breaker_states.get(candidate.provider, BreakerState()),
                now=now,
                failure_threshold=config.breaker_failure_threshold,
                cooldown_s=config.breaker_cooldown_s,
            )
            if state.mode != "open" and not state.probe_in_flight:
                available.append(candidate)
        ranked = available

        if requested_name is not None:
            ranked = [c for c in ranked if c.model.name == requested_name]
            if not ranked:
                raise ACPError(
                    f"no model available for request (model={requested_name!r})",
                    code="unroutable",
                )
        if not ranked:
            raise ACPError(f"no model available for class {class_name!r}", code="unroutable")

        decision = choose(
            [Member(candidate=c) for c in ranked],
            now=config.now,
            rng=config.rng,
            epsilon=0.05,
        )
        if decision.chosen is None:
            raise ACPError("no healthy model available", code="unroutable")
        chosen = decision.chosen.candidate
        assert isinstance(chosen, Candidate)
        return chosen

    def _estimate_cost(self, payload: Mapping[str, Any], model_name: str) -> tuple[int, int, float]:
        max_tokens = payload.get("max_tokens", 256)
        tokens_out = int(float(max_tokens)) if _is_number(max_tokens) else 256
        text_parts: list[str] = []
        messages = payload.get("messages")
        if isinstance(messages, list):
            for message in messages:
                if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                    text_parts.append(str(message["content"]))
        tokens_in = estimate_tokens("\n".join(text_parts)) if text_parts else 1
        cost = expected_cost(tokens_in, tokens_out, model_name, sheet=self.config.sheet)
        return tokens_in, tokens_out, cost

    def _check_cost_gate(self, payload: Mapping[str, Any], model_name: str) -> tuple[int, int]:
        tokens_in, tokens_out, _projected = self._estimate_cost(payload, model_name)
        now = self.config.now()
        window = Window(start=now - self.config.window_s, end=now, now=now)
        record = {
            "model": model_name,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "ts": now,
        }
        allowed, total = gate(
            [*self.config.ledger, record],
            self.config.ceiling_usd,
            window,
            sheet=self.config.sheet,
        )
        if not allowed:
            raise ACPError(
                f"spend ceiling exceeded: projected ${total:.6f} > "
                f"${float(self.config.ceiling_usd):.6f}",
                code="spend_ceiling_exceeded",
            )
        return tokens_in, tokens_out

    def route(self, body: Mapping[str, Any], *, session_id: str) -> dict[str, Any]:
        """Route one ACP session request and return its result envelope.

        Fail closed: any routing, cost or transport failure returns a
        ``rejected`` envelope (never raises, never reaches an upstream on a
        rejection). The transport is only ever called after selection and the
        cost gate both pass.
        """
        try:
            payload = translate_acp_request(body)
        except ACPError as exc:
            return translate_acp_error(exc, session_id=session_id)

        try:
            candidate = self._select_candidate(payload)
            model_name = candidate.model.name
            tokens_in, tokens_out = self._check_cost_gate(payload, model_name)
        except ACPError as exc:
            return translate_acp_error(exc, session_id=session_id)
        except (RoutingError, LookupError, ValueError) as exc:
            return translate_acp_error(ACPError(str(exc), code="unroutable"), session_id=session_id)

        if self._transport is None:
            return translate_acp_error(
                ACPError("no transport configured", code="no_transport"),
                session_id=session_id,
            )

        provider = _provider_by_name(self.config.providers, candidate.provider)
        key = provider.resolve_key(dict(self.config.env))
        url = provider.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        forward = dict(payload)
        forward["model"] = model_name
        forward["stream"] = False

        try:
            status, upstream = self._transport(url, headers, forward, float(self.config.timeout_s))
        except Exception as exc:  # transport failures are fail-closed
            self.config.breaker_states[candidate.provider] = breaker_transition(
                self.config.breaker_states.get(candidate.provider, BreakerState()),
                now=self.config.now(),
                success=False,
                failure_threshold=self.config.breaker_failure_threshold,
                cooldown_s=self.config.breaker_cooldown_s,
            )
            return translate_acp_error(
                ACPError(f"upstream request failed: {type(exc).__name__}", code="upstream_error"),
                session_id=session_id,
            )

        self.config.breaker_states[candidate.provider] = breaker_transition(
            self.config.breaker_states.get(candidate.provider, BreakerState()),
            now=self.config.now(),
            success=status < 500,
            failure_threshold=self.config.breaker_failure_threshold,
            cooldown_s=self.config.breaker_cooldown_s,
        )

        self.config.ledger.append(
            {
                "model": model_name,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "ts": self.config.now(),
            }
        )

        if status >= 400 or not isinstance(upstream, dict):
            return translate_acp_error(
                ACPError("upstream returned an error", code="upstream_error"),
                session_id=session_id,
            )
        return translate_acp_response(
            upstream, model_name, session_id=session_id, status=SESSION_COMPLETED
        )
