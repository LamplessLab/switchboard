"""PLAN 8.1 — Anthropic Messages surface (``POST /v1/messages``).

A *thin* adapter over the same routing core the OpenAI surface uses. This module
owns no routing, no cost model and no auth policy of its own: it translates the
Anthropic request shape into the OpenAI-style payload the core already
understands, runs the identical capability → availability → cost-gate pipeline,
and translates the OpenAI-shaped upstream reply back into an Anthropic Messages
response.

Design rules (shared with the rest of the hub):

* **Same auth.** ``SWITCHBOARD_AUTH_TOKEN`` with a constant-time compare; an
  unset/empty token fails closed (401) before any upstream call.
* **Same fail-closed cost gate.** An unroutable or over-ceiling request is
  rejected before an upstream call is made; an unknown model prices through the
  estimated tier, never zero.
* **Same capability routing.** ``select_models`` + ``choose`` + the breaker, in
  the same order as :mod:`switchboard.server`.
* **Surface-agnostic providers.** Provider records are read, never mutated; the
  surface only changes the wire format.
* **Stdlib only.** No new runtime dependency.

The translation functions (:func:`translate_request`, :func:`translate_response`,
:func:`translate_error`) are pure and table-tested; the HTTP handler is a thin
shell that injects the transport and clock, exactly like the OpenAI surface.
"""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest

from switchboard.availability import BreakerState, Member, breaker_transition, choose
from switchboard.cost import Window, estimate_tokens, expected_cost, gate
from switchboard.logging import default_logger
from switchboard.prices import Price
from switchboard.providers import Provider
from switchboard.routing import Candidate, RoutingError, select_models

Transport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, dict[str, Any]]]
Clock = Callable[[], float]
Rng = Any  # object with random() -> float, like random.Random

_AUTH_ENV = "SWITCHBOARD_AUTH_TOKEN"
_BEARER_PREFIX = "Bearer "
_ANTHROPIC_VERSION = "2023-06-01"

# Anthropic stop reasons map onto the OpenAI ``finish_reason`` vocabulary the
# core already produces, and back again.
_FINISH_TO_STOP: Mapping[str, str] = {
    "stop": "end_turn",
    "length": "max_tokens",
    "stop_sequence": "stop_sequence",
    "tool_calls": "tool_use",
}


class _DeterministicRng:
    def random(self) -> float:
        return 0.99


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ---------------------------------------------------------------------------
# Pure shape translation
# ---------------------------------------------------------------------------


def _content_to_text(content: object) -> tuple[str, bool]:
    """Flatten Anthropic content into ``(text, has_image)``.

    Anthropic content is either a plain string or a list of typed blocks
    (``text`` / ``image`` / ``tool_result`` / ``tool_use``). Only ``text`` blocks
    contribute to the token estimate; an ``image`` block flips ``has_image`` so
    the caller can route to the vision class.
    """
    if isinstance(content, str):
        return content, False
    if not isinstance(content, list):
        return "", False
    parts: list[str] = []
    has_image = False
    for block in content:
        if not isinstance(block, Mapping):
            continue
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            parts.append(str(block["text"]))
        elif block_type == "image":
            has_image = True
        elif block_type == "tool_result":
            inner = block.get("content")
            text, _ = _content_to_text(inner)
            if text:
                parts.append(text)
    return "\n".join(parts), has_image


def translate_request(body: Mapping[str, Any]) -> dict[str, Any]:
    """Translate an Anthropic Messages request into the core's payload shape.

    The output is the OpenAI-style mapping the routing core and cost gate already
    consume: ``model`` / ``messages`` / ``max_tokens`` plus an
    ``x_switchboard_class`` hint derived from the content (an image block routes
    to ``vision``; otherwise ``text``). The translation is pure and total: a
    malformed body raises :class:`ValueError` naming the problem, never a
    half-translated payload.
    """
    if not isinstance(body, Mapping):
        raise ValueError("request body must be a JSON object")

    model = body.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("model must be a non-empty string")

    messages = body.get("messages")
    if messages is not None and not isinstance(messages, list):
        raise ValueError("messages must be a list")

    system = body.get("system")
    max_tokens = body.get("max_tokens", 256)
    if not _is_number(max_tokens) or float(max_tokens) < 0:
        raise ValueError("max_tokens must be a non-negative number")

    has_image = False
    translated: list[dict[str, Any]] = []
    if isinstance(system, str) and system:
        translated.append({"role": "system", "content": system})
    elif isinstance(system, list):
        system_text, system_image = _content_to_text(system)
        has_image = has_image or system_image
        if system_text:
            translated.append({"role": "system", "content": system_text})

    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, Mapping):
                raise ValueError("each message must be a mapping")
            role = message.get("role", "user")
            if not isinstance(role, str) or not role:
                raise ValueError("message role must be a non-empty string")
            text, image = _content_to_text(message.get("content"))
            has_image = has_image or image
            translated.append({"role": role, "content": text})

    payload: dict[str, Any] = {
        "messages": translated,
        "max_tokens": int(float(max_tokens)),
        "stream": False,
        "x_switchboard_class": "vision" if has_image else "text",
    }
    if isinstance(model, str) and model.strip() and model.strip().lower() != "auto":
        payload["model"] = model.strip()
    return payload


def _finish_to_stop(finish_reason: object) -> str:
    """Map an OpenAI ``finish_reason`` onto an Anthropic ``stop_reason``."""
    if isinstance(finish_reason, str) and finish_reason in _FINISH_TO_STOP:
        return _FINISH_TO_STOP[finish_reason]
    return "end_turn"


def translate_response(payload: Mapping[str, Any], model: str) -> dict[str, Any]:
    """Translate an OpenAI-shaped reply into an Anthropic Messages response.

    Pure and total: a reply without a ``choices`` list yields an Anthropic
    response with empty ``content`` rather than raising, so a sparse upstream
    still produces a well-formed Messages body.
    """
    choices = payload.get("choices")
    text = ""
    finish = "end_turn"
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, Mapping):
            message = first.get("message")
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                text = str(message["content"])
            finish = _finish_to_stop(first.get("finish_reason"))

    usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
    input_tokens = usage.get("prompt_tokens", 0) if isinstance(usage, Mapping) else 0
    output_tokens = usage.get("completion_tokens", 0) if isinstance(usage, Mapping) else 0

    return {
        "id": payload.get("id", "msg_switchboard"),
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": finish,
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(input_tokens) if _is_number(input_tokens) else 0,
            "output_tokens": int(output_tokens) if _is_number(output_tokens) else 0,
        },
    }


def translate_error(message: str, type_: str, status: int) -> dict[str, Any]:
    """An Anthropic-shaped error body (``{"type": "error", "error": {...}}``)."""
    return {
        "type": "error",
        "error": {
            "type": type_,
            "message": message,
            "status": status,
        },
    }


# ---------------------------------------------------------------------------
# Config + routing core reuse
# ---------------------------------------------------------------------------


@dataclass
class AnthropicConfig:
    """The Anthropic surface's runtime config.

    Reuses the same ``Provider`` pool, price ``sheet``, spend ceiling, breaker
    and RNG as the OpenAI surface. ``env`` is injected (tests) and falls back to
    the process environment for ``SWITCHBOARD_AUTH_TOKEN``.
    """

    providers: Sequence[Provider]
    sheet: Mapping[str, Price]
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


def _extract_bearer(header: str | None) -> str | None:
    if header is None or not header.startswith(_BEARER_PREFIX):
        return None
    token = header[len(_BEARER_PREFIX) :]
    return token or None


def _token_matches(presented: str, expected: str) -> bool:
    if not expected:
        return False
    return hmac.compare_digest(presented, expected)


def _candidates_for_class(providers: Sequence[Provider], class_name: str) -> list[Candidate]:
    return select_models(providers, {"class": class_name})


def _model_breaker_key(candidate: Candidate) -> str:
    return f"{candidate.provider}/{candidate.model.name}"


def _select_candidate(config: AnthropicConfig, payload: Mapping[str, Any]) -> Candidate:
    """Capability → availability selection, identical to the OpenAI surface."""
    class_name = payload.get("x_switchboard_class", "text")
    if not isinstance(class_name, str):
        raise RoutingError("x_switchboard_class must be a string")
    requested = payload.get("model")
    if requested is not None and (not isinstance(requested, str) or not requested.strip()):
        raise ValueError("model must be a non-empty string")
    requested_name = requested.strip() if isinstance(requested, str) else None
    if requested_name is not None and requested_name.lower() == "auto":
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
        model_state = breaker_transition(
            config.breaker_states.get(_model_breaker_key(candidate), BreakerState()),
            now=now,
            failure_threshold=config.breaker_failure_threshold,
            cooldown_s=config.breaker_cooldown_s,
        )
        if (
            state.mode != "open"
            and not state.probe_in_flight
            and model_state.mode != "open"
            and not model_state.probe_in_flight
        ):
            available.append(candidate)
    ranked = available

    if requested_name is not None:
        ranked = [c for c in ranked if c.model.name == requested_name]
        if not ranked:
            lookup = next(
                (
                    c
                    for c in _candidates_for_class(config.providers, class_name)
                    if c.model.name == requested_name
                ),
                None,
            )
            if lookup is not None:
                raise LookupError(f"model {requested_name!r} breaker open")
            raise LookupError(f"no model available for request (model={requested_name!r})")
    if not ranked:
        raise LookupError(f"no model available for class {class_name!r}")

    decision = choose(
        [Member(candidate=c) for c in ranked],
        now=config.now,
        rng=config.rng,
        epsilon=0.05,
    )
    if decision.chosen is None:
        raise LookupError("no healthy model available")
    chosen = decision.chosen.candidate
    assert isinstance(chosen, Candidate)
    for key in (chosen.provider, _model_breaker_key(chosen)):
        state = breaker_transition(
            config.breaker_states.get(key, BreakerState()),
            now=now,
            failure_threshold=config.breaker_failure_threshold,
            cooldown_s=config.breaker_cooldown_s,
        )
        if state.mode == "half-open":
            config.breaker_states[key] = state
    return chosen


def _estimate_cost(
    config: AnthropicConfig, payload: Mapping[str, Any], model_name: str
) -> tuple[int, int, float]:
    max_tokens = payload.get("max_tokens", 256)
    tokens_out = int(float(max_tokens)) if _is_number(max_tokens) else 256
    text_parts: list[str] = []
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, Mapping) and isinstance(message.get("content"), str):
                text_parts.append(str(message["content"]))
    tokens_in = estimate_tokens("\n".join(text_parts)) if text_parts else 1
    cost = expected_cost(tokens_in, tokens_out, model_name, sheet=config.sheet)
    return tokens_in, tokens_out, cost


def _check_cost_gate(
    config: AnthropicConfig, payload: Mapping[str, Any], model_name: str
) -> tuple[int, int, float]:
    tokens_in, tokens_out, projected = _estimate_cost(config, payload, model_name)
    now = config.now()
    window = Window(start=now - config.window_s, end=now, now=now)
    record = {
        "model": model_name,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "ts": now,
    }
    allowed, total = gate([*config.ledger, record], config.ceiling_usd, window, sheet=config.sheet)
    if not allowed:
        raise PermissionError(
            f"spend ceiling exceeded: projected ${total:.6f} > ${float(config.ceiling_usd):.6f}"
        )
    return tokens_in, tokens_out, projected


def _provider_by_name(providers: Sequence[Provider], name: str) -> Provider:
    for provider in providers:
        if provider.name == name:
            return provider
    raise LookupError(f"unknown provider {name!r}")


def _http_transport(
    url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8")
    req = urlrequest.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8"))
            if not isinstance(payload, dict):
                return resp.status, {"error": {"message": "upstream returned non-object JSON"}}
            return resp.status, payload
    except urlerror.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"error": {"message": raw or str(exc), "code": str(exc.code)}}
        if not isinstance(payload, dict):
            payload = {"error": {"message": raw or str(exc), "code": str(exc.code)}}
        return exc.code, payload
    except (urlerror.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return 502, {"error": {"message": str(exc)[:500]}}


def process_messages(
    config: AnthropicConfig,
    body: Mapping[str, Any],
    *,
    transport: Transport,
) -> tuple[int, dict[str, Any]]:
    """Route one Messages request; returns ``(http_status, response_payload)``.

    The whole Messages pipeline behind the HTTP shell: translate, select,
    cost-gate, forward, account, translate back. The payload is always
    Anthropic-shaped JSON, so the standalone Messages server and the combined
    proxy serve it from one code path.
    """
    if not isinstance(body, Mapping):
        return (
            HTTPStatus.BAD_REQUEST,
            translate_error("request body must be a JSON object", "invalid_request_error", 400),
        )
    try:
        payload = translate_request(body)
    except ValueError as exc:
        return (
            HTTPStatus.BAD_REQUEST,
            translate_error(str(exc), "invalid_request_error", HTTPStatus.BAD_REQUEST),
        )

    timeout = config.timeout_s

    try:
        candidate = _select_candidate(config, payload)
    except RoutingError as exc:
        return (
            HTTPStatus.BAD_REQUEST,
            translate_error(str(exc), "routing_error", HTTPStatus.BAD_REQUEST),
        )
    except LookupError as exc:
        return (
            HTTPStatus.SERVICE_UNAVAILABLE,
            translate_error(str(exc), "routing_error", HTTPStatus.SERVICE_UNAVAILABLE),
        )
    except ValueError as exc:
        return (
            HTTPStatus.BAD_REQUEST,
            translate_error(str(exc), "invalid_request_error", HTTPStatus.BAD_REQUEST),
        )

    model_name = candidate.model.name
    chosen_provider = candidate.provider
    try:
        tokens_in, tokens_out, _projected = _check_cost_gate(config, payload, model_name)
    except PermissionError as exc:
        return (
            HTTPStatus.TOO_MANY_REQUESTS,
            translate_error(str(exc), "rate_limit_error", HTTPStatus.TOO_MANY_REQUESTS),
        )
    except ValueError as exc:
        return (
            HTTPStatus.BAD_REQUEST,
            translate_error(str(exc), "invalid_request_error", HTTPStatus.BAD_REQUEST),
        )

    provider = _provider_by_name(config.providers, chosen_provider)
    key = provider.resolve_key(dict(config.env))
    url = provider.base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    forward = dict(payload)
    forward["model"] = model_name
    forward["stream"] = False

    try:
        status, upstream = transport(url, headers, forward, float(timeout))
    except Exception as exc:  # transport failures are fail-closed
        for breaker_key in (chosen_provider, _model_breaker_key(candidate)):
            config.breaker_states[breaker_key] = breaker_transition(
                config.breaker_states.get(breaker_key, BreakerState()),
                now=config.now(),
                success=False,
                failure_threshold=config.breaker_failure_threshold,
                cooldown_s=config.breaker_cooldown_s,
            )
        return (
            HTTPStatus.BAD_GATEWAY,
            translate_error(
                f"upstream request failed: {type(exc).__name__}",
                "api_error",
                HTTPStatus.BAD_GATEWAY,
            ),
        )

    for breaker_key in (chosen_provider, _model_breaker_key(candidate)):
        config.breaker_states[breaker_key] = breaker_transition(
            config.breaker_states.get(breaker_key, BreakerState()),
            now=config.now(),
            success=status < 500,
            failure_threshold=config.breaker_failure_threshold,
            cooldown_s=config.breaker_cooldown_s,
        )

    record = {
        "model": model_name,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "ts": config.now(),
    }
    config.ledger.append(record)

    if not isinstance(upstream, dict):
        return (
            HTTPStatus.BAD_GATEWAY,
            translate_error(
                "upstream returned non-object JSON", "api_error", HTTPStatus.BAD_GATEWAY
            ),
        )

    if status >= 400:
        message = "upstream error"
        err = upstream.get("error")
        if isinstance(err, Mapping) and isinstance(err.get("message"), str):
            message = str(err["message"])
        return status, translate_error(message, "api_error", status)

    return HTTPStatus.OK, translate_response(upstream, model_name)


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


class _AnthropicHandler(BaseHTTPRequestHandler):
    server_version = "switchboard-anthropic/0.1"
    sys_version = ""

    _request_id: str | None = None

    @property
    def config(self) -> AnthropicConfig:
        server = self.server
        assert isinstance(server, AnthropicProxyServer)
        return server.proxy_config

    @property
    def transport(self) -> Transport:
        server = self.server
        assert isinstance(server, AnthropicProxyServer)
        return server.transport

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _begin_request(self) -> str:
        self._request_id = default_logger().begin_request()
        return self._request_id

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("anthropic-version", _ANTHROPIC_VERSION)
        if self._request_id is not None:
            self.send_header("X-Request-ID", self._request_id)
        self.end_headers()
        self.wfile.write(raw)

    def _send_error(self, status: int, message: str, type_: str) -> None:
        self._send_json(status, translate_error(message, type_, status))

    def _authorized(self) -> bool:
        presented = _extract_bearer(self.headers.get("Authorization"))
        expected = _expected_token(self.config.env)
        if presented is None or not _token_matches(presented, expected):
            self._send_error(
                HTTPStatus.UNAUTHORIZED,
                "missing or invalid API key",
                "authentication_error",
            )
            return False
        return True

    def do_POST(self) -> None:
        self._begin_request()
        if not self._authorized():
            return
        if self.path.rstrip("/") != "/v1/messages":
            self._send_error(HTTPStatus.NOT_FOUND, "not found", "not_found_error")
            return

        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid JSON body", "invalid_request_error")
            return
        if not isinstance(body, dict):
            self._send_error(
                HTTPStatus.BAD_REQUEST,
                "request body must be a JSON object",
                "invalid_request_error",
            )
            return

        status, payload = process_messages(self.config, body, transport=self.transport)
        self._send_json(status, payload)


class AnthropicProxyServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address: tuple[str, int],
        config: AnthropicConfig,
        transport: Transport,
    ):
        super().__init__(server_address, _AnthropicHandler)
        self.proxy_config = config
        self.transport = transport


def make_anthropic_server(
    server_address: tuple[str, int],
    config: AnthropicConfig,
    *,
    transport: Transport | None = None,
) -> AnthropicProxyServer:
    """Build an Anthropic Messages server over the shared routing core."""
    return AnthropicProxyServer(server_address, config, transport or _http_transport)
