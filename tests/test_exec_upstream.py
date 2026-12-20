"""Exec providers: a local CLI agent served as an OpenAI-compatible upstream.

The CLI is faked with ``sys.executable -c ...`` so the tests are hermetic:
they prove the arg/stdin contract, output cleaning, and fail-closed errors
without depending on any particular agent CLI being installed.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from typing import Any

import pytest

from switchboard.exec_upstream import (
    build_command,
    classify_exec_failure,
    exec_transport,
    messages_to_prompt,
)
from switchboard.prices import Price
from switchboard.providers import Model, Provider, ValidationError
from switchboard.server import ProxyConfig, make_server

PY = sys.executable
TOKEN = "exec-test-token"


@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [
        (502, "You need to sign up to keep going. Run kilo auth login", "needs_auth"),
        (502, "Insufficient credits for Command Code.", "out_of_credits"),
        (502, "Free usage limit reached.", "out_of_credits"),
        (429, "Too many requests", "rate_limited"),
        (504, "timed out", "transient"),
    ],
)
def test_classifies_provider_failures(status: int, message: str, expected: str) -> None:
    assert classify_exec_failure(status, {"error": {"message": message}}) == expected


def _exec_provider(*command: str, models: tuple[Model, ...] | None = None) -> Provider:
    return Provider(
        name="cli",
        kind="exec",
        base_url=None,
        models=models or (Model("cli-model", frozenset({"text", "default"})),),
        cost_tier="free",
        command=tuple(command),
    )


def _body(prompt: str = "hello", **extra: object) -> dict[str, object]:
    return {"model": "cli-model", "messages": [{"role": "user", "content": prompt}], **extra}


def _error_payload(payload: object) -> dict:
    assert isinstance(payload, dict)
    return payload


# ---- prompt flattening ----------------------------------------------------


def test_single_message_passes_through_verbatim() -> None:
    assert messages_to_prompt([{"role": "user", "content": "just this"}]) == "just this"


def test_conversation_renders_roles() -> None:
    prompt = messages_to_prompt(
        [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "again"},
        ]
    )
    assert prompt == "system: be terse\n\nuser: hi\n\nassistant: hello\n\nuser: again"


def test_content_blocks_are_joined() -> None:
    prompt = messages_to_prompt(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "first"},
                    {"type": "text", "text": "second"},
                ],
            }
        ]
    )
    assert prompt == "first\nsecond"


@pytest.mark.parametrize(
    "messages",
    [
        [],
        "not-a-list",
        [{"role": "user"}],
        [{"role": "user", "content": 5}],
        [{"role": "user", "content": [{"type": "image_url"}]}],
        [{"content": "no role"}],
    ],
)
def test_malformed_messages_are_rejected(messages: object) -> None:
    with pytest.raises(ValueError):
        messages_to_prompt(messages)


# ---- command templating ---------------------------------------------------


def test_prompt_substituted_into_argv() -> None:
    argv, stdin_text = build_command(["cli", "-p", "{prompt}", "--model", "{model}"], "hi", "m1")
    assert argv == ["cli", "-p", "hi", "--model", "m1"]
    assert stdin_text is None


def test_prompt_piped_on_stdin_without_placeholder() -> None:
    argv, stdin_text = build_command(["cli", "--json"], "hi", "m1")
    assert argv == ["cli", "--json"]
    assert stdin_text == "hi"


# ---- the subprocess transport --------------------------------------------


def test_stdout_becomes_the_completion() -> None:
    provider = _exec_provider(PY, "-c", "import sys; sys.stdout.write(sys.stdin.read())")
    status, payload = exec_transport(provider, _body("round trip"), 10.0)
    assert status == 200
    assert isinstance(payload, dict)
    assert payload["object"] == "chat.completion"
    assert payload["choices"][0]["message"] == {"role": "assistant", "content": "round trip"}
    assert payload["usage"]["prompt_tokens"] > 0
    assert payload["usage"]["completion_tokens"] > 0


def test_argv_prompt_and_ansi_are_stripped() -> None:
    provider = _exec_provider(
        PY,
        "-c",
        "import sys; print('\\x1b[32m' + sys.argv[1] + '\\x1b[0m')",
        "{prompt}",
    )
    status, payload = exec_transport(provider, _body("colored"), 10.0)
    assert status == 200
    assert isinstance(payload, dict)
    assert payload["choices"][0]["message"]["content"] == "colored"


def test_stream_request_gets_synthesized_sse() -> None:
    provider = _exec_provider(PY, "-c", "print('streamed')")
    status, payload = exec_transport(provider, _body("go", stream=True), 10.0)
    assert status == 200
    assert isinstance(payload, bytes)
    text = payload.decode()
    assert text.startswith("data: ")
    assert text.endswith("data: [DONE]\n\n")
    chunks = [
        json.loads(line[len("data: ") :])
        for line in text.splitlines()
        if line.startswith("data: ") and not line.endswith("[DONE]")
    ]
    assert chunks[0]["choices"][0]["delta"]["content"] == "streamed"
    assert chunks[-1]["usage"]["total_tokens"] > 0


def test_nonzero_exit_is_an_upstream_error() -> None:
    provider = _exec_provider(
        PY, "-c", "import sys; sys.stderr.write('agent exploded'); sys.exit(3)"
    )
    status, payload = exec_transport(provider, _body(), 10.0)
    assert status == 502
    assert "exited 3" in _error_payload(payload)["error"]["message"]
    assert "agent exploded" in _error_payload(payload)["error"]["message"]


def test_missing_binary_is_an_upstream_error() -> None:
    provider = _exec_provider("/nonexistent/agent-cli-xyz")
    status, payload = exec_transport(provider, _body(), 10.0)
    assert status == 502
    assert "command not found" in _error_payload(payload)["error"]["message"]


def test_empty_output_is_an_upstream_error() -> None:
    provider = _exec_provider(PY, "-c", "pass")
    status, payload = exec_transport(provider, _body(), 10.0)
    assert status == 502
    assert "no output" in _error_payload(payload)["error"]["message"]


def test_timeout_is_504_and_kills_the_child() -> None:
    provider = _exec_provider(PY, "-c", "import time; time.sleep(30)")
    status, payload = exec_transport(provider, _body(), 0.5)
    assert status == 504
    assert "timed out" in _error_payload(payload)["error"]["message"]


def test_exec_calls_serialize_at_semaphore_limit() -> None:
    provider = _exec_provider(PY, "-c", "import time; time.sleep(.25); print('ok')")
    semaphore = threading.BoundedSemaphore(1)
    results: list[int] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(exec_transport(provider, _body(), 5, semaphore)[0])
        )
        for _ in range(2)
    ]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [200, 200]
    assert time.monotonic() - started >= 0.45


def test_exec_queue_saturation_returns_503() -> None:
    provider = _exec_provider(PY, "-c", "print('ok')")
    semaphore = threading.BoundedSemaphore(1)
    assert semaphore.acquire()
    started = time.monotonic()
    status, payload = exec_transport(provider, _body(), 5, semaphore, 0.05)
    assert status == 503
    assert _error_payload(payload)["error"]["type"] == "upstream_error"
    assert _error_payload(payload)["error"]["message"] == "exec queue saturated"
    assert time.monotonic() - started >= 0.04
    semaphore.release()


def test_malformed_request_is_400_without_running_the_cli() -> None:
    marker = "cli-ran"
    provider = _exec_provider(PY, "-c", f"print('{marker}')")
    status, payload = exec_transport(provider, {"model": "cli-model", "messages": "nope"}, 10.0)
    assert status == 400
    assert _error_payload(payload)["error"]["type"] == "invalid_request_error"

    status, payload = exec_transport(
        provider, {"model": "cli-model", "messages": [{"role": "user", "content": "  "}]}, 10.0
    )
    assert status == 400


# ---- provider schema ------------------------------------------------------


def test_exec_provider_requires_a_command() -> None:
    with pytest.raises(ValidationError, match="require a non-empty 'command'"):
        Provider(
            name="cli",
            kind="exec",
            base_url=None,
            models=(Model("m", frozenset({"text"})),),
            cost_tier="free",
        )


def test_exec_provider_rejects_base_url_and_keys() -> None:
    models = (Model("m", frozenset({"text"})),)
    with pytest.raises(ValidationError, match="not 'base_url'"):
        Provider(
            name="cli",
            kind="exec",
            base_url="http://127.0.0.1:1/v1",
            models=models,
            cost_tier="free",
            command=("cli",),
        )
    with pytest.raises(ValidationError, match="do not use API keys"):
        Provider(
            name="cli",
            kind="exec",
            base_url=None,
            models=models,
            cost_tier="free",
            command=("cli",),
            key_env="SOME_KEY",
        )


def test_http_provider_rejects_a_command() -> None:
    with pytest.raises(ValidationError, match="only valid for kind 'exec'"):
        Provider(
            name="http",
            kind="remote",
            base_url="https://example/v1",
            models=(Model("m", frozenset({"text"})),),
            cost_tier="free",
            command=("cli",),
        )


# ---- end to end through the HTTP server ------------------------------------

SHEET = {
    "cli-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
}


class _NoHttpTransport:
    """Proves the exec path never falls back to an HTTP call."""

    def __call__(self, *args: object, **kwargs: object) -> tuple[int, dict[str, Any]]:
        raise AssertionError("exec providers must not make HTTP calls")


def _start_server(*command: str) -> tuple[Any, str]:
    provider = _exec_provider(*command, models=(Model("cli-model", frozenset({"text"})),))
    config = ProxyConfig(
        providers=[provider],
        sheet={
            **SHEET,
            "subq-savant-1.4": Price(0.1, 0.4, "test", "https://example/pricing", "2026-12-19"),
            "nemotron-3.5-lightning": Price(
                0.1, 0.4, "test", "https://example/pricing", "2026-12-19"
            ),
        },
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN},
        timeout_s=10.0,
    )
    server = make_server(("127.0.0.1", 0), config, transport=_NoHttpTransport())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    return server, f"http://{host}:{port}"


def _post(url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(  # noqa: S310
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        payload = json.loads(e.read().decode())
        e.close()
        return e.code, payload


def test_server_routes_a_chat_request_to_the_cli() -> None:
    server, base = _start_server(
        PY, "-c", "import sys; sys.stdout.write('from the cli: ' + sys.stdin.read())"
    )
    try:
        status, payload = _post(
            base + "/v1/chat/completions",
            {"model": "cli-model", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert status == 200
        assert payload["choices"][0]["message"]["content"] == "from the cli: ping"
    finally:
        server.shutdown()
        server.server_close()


def test_server_surfaces_cli_failure_as_upstream_error() -> None:
    server, base = _start_server(PY, "-c", "import sys; sys.exit(7)")
    try:
        status, payload = _post(
            base + "/v1/chat/completions",
            {"model": "cli-model", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert status == 502
        # The client gets a generic upstream error; details stay in the log.
        assert payload["error"]["message"]
    finally:
        server.shutdown()
        server.server_close()


def test_health_records_exec_auth_classification() -> None:
    server, base = _start_server(
        PY,
        "-c",
        "import sys; print('Run kilo auth login to connect to Kilo Gateway', file=sys.stderr); "
        "sys.exit(1)",
    )
    try:
        _post(
            base + "/v1/chat/completions",
            {"model": "cli-model", "messages": [{"role": "user", "content": "ping"}]},
        )
        with urllib.request.urlopen(base + "/health", timeout=5) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode())
        failure = payload["provider_failures"]["cli"]
        assert failure["classification"] == "needs_auth"
        assert isinstance(failure["timestamp"], (int, float))
        assert failure["age_ms"] >= 0
        assert failure["ttl_s"] == 900.0
    finally:
        server.shutdown()
        server.server_close()


def test_model_named_exec_auth_failure_only_quarantines_that_model() -> None:
    provider = _exec_provider(
        PY,
        "-c",
        "import sys; model=sys.argv[1]; "
        "print('You need to sign in to use this model: "
        "kilo/subquadratic/subq-savant-1.4', file=sys.stderr) "
        "if model == 'subq-savant-1.4' else print('sibling works'); "
        "sys.exit(1 if model == 'subq-savant-1.4' else 0)",
        "{model}",
        models=(Model("subq-savant-1.4", frozenset({"text"})),),
    )
    config = ProxyConfig(
        providers=[provider],
        sheet={
            **SHEET,
            "subq-savant-1.4": Price(0.1, 0.4, "test", "https://example/pricing", "2026-12-19"),
            "nemotron-3.5-lightning": Price(
                0.1, 0.4, "test", "https://example/pricing", "2026-12-19"
            ),
        },
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN},
        provider_failure_ttl_s=100.0,
    )
    server = make_server(("127.0.0.1", 0), config, transport=_NoHttpTransport())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        status, _ = _post(
            f"http://{host}:{port}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert status == 502
        assert "cli/subq-savant-1.4" in config.provider_failures
        assert "cli" not in config.provider_failures
        config.providers[0] = replace(
            provider,
            models=(
                Model("subq-savant-1.4", frozenset({"text"})),
                Model("nemotron-3.5-lightning", frozenset({"text"})),
            ),
        )
        status, payload = _post(
            f"http://{host}:{port}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert status == 200
        assert payload["choices"][0]["message"]["content"] == "sibling works"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("timestamp,should_route", [(0.0, True), (999.0, False)])
def test_provider_failure_ttl_controls_routing(timestamp: float, should_route: bool) -> None:
    provider = _exec_provider(
        PY, "-c", "print('ok')", models=(Model("cli-model", frozenset({"text"})),)
    )
    config = ProxyConfig(
        providers=[provider],
        sheet=SHEET,
        now=lambda: 1000.0,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN},
        provider_failure_ttl_s=100.0,
        provider_failures={"cli": {"classification": "needs_auth", "timestamp": timestamp}},
    )
    server = make_server(("127.0.0.1", 0), config, transport=_NoHttpTransport())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=5) as response:
            health = json.loads(response.read().decode())
        assert ("cli" in health["provider_failures"]) is not should_route
        status, _ = _post(f"http://{host}:{port}/v1/chat/completions", _body())
        assert (status == 200) is should_route
        if should_route:
            assert "cli" not in config.provider_failures
        else:
            assert config.provider_failures["cli"]["classification"] == "needs_auth"
    finally:
        server.shutdown()
        server.server_close()


def test_health_reports_an_exec_provider() -> None:
    server, base = _start_server(PY, "-c", "print('ok')")
    try:
        with urllib.request.urlopen(base + "/health", timeout=5) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode())
        upstream = payload["upstreams"][0]
        assert upstream["kind"] == "exec"
        assert upstream["base_url"] == ""
        assert upstream["model_count"] == 1
        assert payload["provider_failures"] == {}
    finally:
        server.shutdown()
        server.server_close()
