"""PLAN 6.1 — structured logging with request IDs.

Table-driven server tests: every request gets a uuid4 request id that is
returned in the ``X-Request-ID`` response header and echoed in the JSON log
line. Log lines are JSON (one object per line) and never contain bearer
tokens, api keys, or env var values — including for requests that fail auth.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any

import pytest

import switchboard.server as server_module
from switchboard.logging import LoggingError, RequestLogger
from switchboard.prices import Price
from switchboard.providers import CAPABILITY_CLASSES, Model, Provider
from switchboard.server import ProxyConfig, make_server

TOKEN = "sk-secret-token-123"
BRAVO_KEY = "sk-bravo-secret-key"
ENV = {"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": BRAVO_KEY}

SHEET = {
    "cheap-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
}

PROVIDERS = [
    Provider(
        name="bravo",
        kind="remote",
        base_url="https://bravo.example/v1",
        models=(Model("cheap-model", frozenset({"text", "fast"})),),
        cost_tier="free",
        key_env="BRAVO_KEY",
    ),
]

RECORD_KEYS = {
    "request_id",
    "ts",
    "klass",
    "chosen_provider",
    "chosen_model",
    "latency_ms",
    "outcome",
    "spend_usd",
    "tokens_in",
    "tokens_out",
    "stream",
}

OK_RESPONSE = (
    200,
    {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": "stop",
            }
        ],
    },
)


@dataclass
class Call:
    url: str
    headers: dict[str, str]
    body: dict[str, Any]


class FakeTransport:
    def __init__(self, responses: list[tuple[int, dict[str, Any]]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[Call] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(Call(url=url, headers=dict(headers), body=dict(body)))
        if not self.responses:
            raise AssertionError("unexpected upstream call")
        return self.responses.pop(0)


def _install_logger(monkeypatch: pytest.MonkeyPatch, lines: list[str]) -> None:
    logger = RequestLogger(sink=lines.append)
    monkeypatch.setattr(server_module, "default_logger", lambda: logger)


def _start_server(env: dict[str, str] | None, transport: FakeTransport):
    config = ProxyConfig(
        providers=PROVIDERS,
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env=env if env is not None else ENV,
        timeout_s=10.0,
    )
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    # Keep the serving thread reachable so callers can fully quiesce it before
    # pytest restores monkeypatched module state.
    server._test_thread = thread
    return server, f"http://{host}:{port}"


def _stop_server(server) -> None:
    """Stop the listener and wait for both serving and request threads."""
    server.shutdown()
    server.server_close()
    server._test_thread.join()


def _request(
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
    auth: str | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if auth is not None:
        headers["Authorization"] = auth
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, dict(resp.headers.items()), json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = json.loads(e.read().decode())
        headers = dict(e.headers.items())
        e.close()
        return e.code, headers, body


def _chat_body() -> dict[str, Any]:
    return {"model": "cheap-model", "messages": [{"role": "user", "content": "hi"}]}


def _parse_lines(lines: list[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in lines]


def test_request_id_unique_and_returned_in_header(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    _install_logger(monkeypatch, lines)
    transport = FakeTransport([OK_RESPONSE, OK_RESPONSE])
    server, base = _start_server(ENV, transport)
    try:
        ids: list[str] = []
        for _ in range(2):
            status, headers, _payload = _request(
                "POST",
                f"{base}/v1/chat/completions",
                _chat_body(),
                auth="Bearer " + TOKEN,
            )
            assert status == 200
            rid = headers.get("X-Request-ID")
            assert rid, "response must carry X-Request-ID"
            assert uuid.UUID(rid).version == 4
            ids.append(rid)
        assert ids[0] != ids[1], "request ids must be unique per request"
        records = _parse_lines(lines)
        assert len(records) == 2
        for record, rid in zip(records, ids, strict=True):
            assert record["request_id"] == rid
    finally:
        _stop_server(server)


def test_log_line_json_format(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    _install_logger(monkeypatch, lines)
    transport = FakeTransport([OK_RESPONSE])
    server, base = _start_server(ENV, transport)
    try:
        status, headers, _payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            _chat_body(),
            auth="Bearer " + TOKEN,
        )
        assert status == 200
        assert lines, "expected one log line for the request"
        for line in lines:
            # one JSON object per line, no newline inside
            assert "\n" not in line
            record = json.loads(line)
            assert set(record) == RECORD_KEYS
            assert isinstance(record["request_id"], str) and record["request_id"]
            assert isinstance(record["ts"], (int, float))
            assert record["klass"] in CAPABILITY_CLASSES
            assert record["chosen_provider"] == "bravo"
            assert record["chosen_model"] == "cheap-model"
            assert isinstance(record["latency_ms"], (int, float)) and record["latency_ms"] >= 0
            assert record["outcome"] in {"ok", "error", "denied"}
            assert isinstance(record["spend_usd"], (int, float)) and record["spend_usd"] >= 0
        record = _parse_lines(lines)[0]
        assert record["outcome"] == "ok"
        assert headers.get("X-Request-ID") == record["request_id"]
    finally:
        _stop_server(server)


def test_no_secrets_leak_into_log_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    _install_logger(monkeypatch, lines)
    transport = FakeTransport([OK_RESPONSE])
    server, base = _start_server(ENV, transport)
    try:
        # auth failure: no/invalid token
        status, _headers, _payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            _chat_body(),
            auth="Bearer sk-wrong",
        )
        assert status == 401
        # successful request
        status, _headers, _payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            _chat_body(),
            auth="Bearer " + TOKEN,
        )
        assert status == 200
        assert len(_parse_lines(lines)) == 2
        for line in lines:
            assert TOKEN not in line
            assert BRAVO_KEY not in line
            assert "Bearer " not in line
            assert "sk-" not in line
        assert transport.calls, "upstream must have been called for the authorized request"
    finally:
        _stop_server(server)


def test_stream_read_error_class_and_body_are_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    _install_logger(monkeypatch, lines)

    class FailingResponse:
        def __init__(self) -> None:
            self.read_count = 0

        def read1(self, _size: int) -> bytes:
            self.read_count += 1
            if self.read_count == 1:
                return b"data: partial upstream response\n\n"
            raise RuntimeError("upstream stream truncated")

        def close(self) -> None:
            return

    class StreamTransport:
        def __call__(
            self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
        ) -> tuple[int, Any]:
            return 200, server_module._SSEStream(FailingResponse())

    server, base = _start_server(ENV, StreamTransport())  # type: ignore[arg-type]
    try:
        request = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps({**_chat_body(), "stream": True}).encode(),
            headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
                response.read()
        except (OSError, http.client.HTTPException):
            # The handler already sent stream headers before the upstream
            # failed, so urllib may observe a truncated response.
            pass

        record = _parse_lines(lines)[0]
        assert record["outcome"] == "error"
        assert record["stream"] is True
        error_body = json.loads(record["error_body"])
        assert error_body["type"] == "RuntimeError"
        assert "upstream stream truncated" in error_body["message"]
        assert "partial upstream response" in error_body["response_body"]
    finally:
        _stop_server(server)


def test_logger_works_regardless_of_auth_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    _install_logger(monkeypatch, lines)
    transport = FakeTransport()
    server, base = _start_server(ENV, transport)
    try:
        status, headers, _payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            _chat_body(),
        )
        assert status == 401
        rid = headers.get("X-Request-ID")
        assert rid, "the 401 response must also carry X-Request-ID"
        deadline = time.monotonic() + 2.0
        records = _parse_lines(lines)
        while not records and time.monotonic() < deadline:
            time.sleep(0.01)
            records = _parse_lines(lines)
        assert len(records) == 1, "an auth failure must still leave a log record"
        record = records[0]
        assert record["request_id"] == rid
        assert record["outcome"] == "denied"
        assert record["reason"] == "invalid_api_key"
        assert record["path"] == "/v1/chat/completions"
        assert record["client_ip"] in {"127.0.0.1", "::1"}
        assert record["chosen_provider"] is None
        assert record["chosen_model"] is None
        assert record["spend_usd"] == 0.0
        assert transport.calls == [], "no upstream call without auth"
    finally:
        _stop_server(server)


def test_begin_request_mints_uuid4_and_latency() -> None:
    lines: list[str] = []
    logger = RequestLogger(sink=lines.append, clock=lambda: 1234.5)
    rid = logger.begin_request()
    assert uuid.UUID(rid).version == 4
    logger.emit(rid, klass="text", outcome="ok")
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["request_id"] == rid
    assert record["ts"] == 1234.5
    assert record["outcome"] == "ok"
    assert record["latency_ms"] >= 0
    assert set(record) == RECORD_KEYS


def test_client_disconnect_is_a_loggable_non_error_outcome() -> None:
    lines: list[str] = []
    logger = RequestLogger(sink=lines.append)
    logger.emit(
        logger.begin_request(),
        klass="text",
        outcome="client_disconnect",
        upstream_status=502,
        error_body="ignored",
    )
    record = json.loads(lines[0])
    assert record["outcome"] == "client_disconnect"
    assert "upstream_status" not in record
    assert "error_body" not in record


def test_emit_rejects_bad_vocabulary() -> None:
    logger = RequestLogger()
    with pytest.raises(LoggingError):
        logger.emit("rid", klass="bogus", outcome="ok")
    with pytest.raises(LoggingError):
        logger.emit("rid", klass="text", outcome="nope")
    with pytest.raises(LoggingError):
        logger.emit("", klass="text", outcome="ok")
    with pytest.raises(LoggingError):
        logger.emit("rid", klass="text", outcome="ok", chosen_model="Bearer sk-x")


def test_emit_rejects_credential_shaped_request_id() -> None:
    lines: list[str] = []
    logger = RequestLogger(sink=lines.append)
    with pytest.raises(LoggingError):
        logger.emit("Bearer sk-secret", klass="text", outcome="ok")
    assert lines == []


def test_emit_records_upstream_error_context() -> None:
    """Error records carry upstream_status + a one-line error_body snippet."""
    lines: list[str] = []
    logger = RequestLogger(sink=lines.append)
    logger.emit(
        "req-err",
        klass="text",
        outcome="error",
        chosen_provider="bravo",
        chosen_model="cheap-model",
        upstream_status=502,
        error_body={
            "error": {"message": "upstream truncated\nmid-stream", "type": "upstream_error"}
        },
    )
    record = json.loads(lines[0])
    assert record["outcome"] == "error"
    assert record["upstream_status"] == 502
    # newlines collapse so the JSONL record stays one physical line
    assert "\n" not in record["error_body"]
    assert "upstream truncated" in record["error_body"]
    assert "mid-stream" in record["error_body"]


def test_emit_omits_error_context_for_ok_records() -> None:
    """ok records never carry upstream_status/error_body (RECORD_KEYS stays exact)."""
    lines: list[str] = []
    logger = RequestLogger(sink=lines.append)
    logger.emit("req-ok", klass="text", outcome="ok", upstream_status=200, error_body="ignored")
    record = json.loads(lines[0])
    assert set(record) == RECORD_KEYS
    assert "upstream_status" not in record
    assert "error_body" not in record


def test_emit_rejects_out_of_range_upstream_status() -> None:
    logger = RequestLogger()
    with pytest.raises(LoggingError):
        logger.emit("rid", klass="text", outcome="error", upstream_status=99)
    with pytest.raises(LoggingError):
        logger.emit("rid", klass="text", outcome="error", upstream_status=600)


def test_emit_truncates_long_error_body() -> None:
    lines: list[str] = []
    logger = RequestLogger(sink=lines.append)
    logger.emit("rid", klass="text", outcome="error", error_body="x" * 5000)
    record = json.loads(lines[0])
    assert len(record["error_body"]) == 500


def test_emit_records_token_counts() -> None:
    """Route-log records carry tokens_in/tokens_out (dashboard tally)."""
    lines: list[str] = []

    def sink(line: str) -> None:
        lines.append(line)

    logger = RequestLogger(sink=sink)
    logger.emit(
        "req-tok",
        klass="text",
        outcome="ok",
        chosen_provider="bravo",
        chosen_model="cheap-model",
        spend_usd=0.01,
        tokens_in=123,
        tokens_out=45,
    )
    record = json.loads(lines[0])
    assert record["tokens_in"] == 123
    assert record["tokens_out"] == 45


def test_default_logger_writes_env_log_file(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """default_logger appends to SWITCHBOARD_LOG_FILE instead of stderr."""
    from switchboard import logging as sb_logging

    log = tmp_path / "routes.jsonl"
    monkeypatch.setenv("SWITCHBOARD_LOG_FILE", str(log))
    monkeypatch.setattr(sb_logging, "_default_logger", None)
    monkeypatch.setattr(sb_logging, "_log_file_handle", None)
    try:
        sb_logging.default_logger().emit("req-file", klass="text", outcome="ok")
        lines = [json.loads(line) for line in log.read_text().splitlines()]
        assert lines[-1]["request_id"] == "req-file"
        assert lines[-1]["outcome"] == "ok"
    finally:
        monkeypatch.setattr(sb_logging, "_default_logger", None)
        monkeypatch.setattr(sb_logging, "_log_file_handle", None)
        monkeypatch.delenv("SWITCHBOARD_LOG_FILE", raising=False)
