"""Upstream transport compatibility fixes (param translation + sanitization).

SiliconFlow rejects stream_options without stream:true (HTTP 400, code 20015)
while Azure rejects max_tokens on newer models (wants max_completion_tokens).
The hub sanitizes/translates at the single forward choke point.
"""

from __future__ import annotations

import json
import urllib.request
from typing import ClassVar

import pytest

from switchboard.server import _http_transport


class _FakeResponse:
    status = 200

    def read(self) -> bytes:
        return b'{"ok": true}'

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _ChunkedResponse(_FakeResponse):
    headers: ClassVar[dict[str, str]] = {"Content-Type": "text/event-stream"}

    def __init__(self) -> None:
        self.chunks = iter(
            [b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n', b"data: [DONE]\n\n", b""]
        )

    def read1(self, _size: int) -> bytes:
        return next(self.chunks)


def test_stream_sse_transport_yields_chunks_incrementally(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _ChunkedResponse()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_args, **_kwargs: response)
    status, stream = _http_transport(
        "http://upstream/v1/chat/completions", {}, {"model": "m", "stream": True}, 1.0
    )
    assert status == 200
    # Transport returns before body consumption; each upstream chunk, including
    # the terminal marker, remains a separate yielded item.
    chunks = iter(stream)
    assert next(chunks).endswith(b"\n\n")
    assert next(chunks) == b"data: [DONE]\n\n"
    assert list(chunks) == []


def _capture(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    captured: dict[str, object] = {}

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> _FakeResponse:
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["url"] = req.full_url
        return _FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return captured


def test_stream_options_stripped_on_nonstream(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch)
    status, payload = _http_transport(
        "http://upstream/v1/chat/completions",
        {},
        {"model": "m", "messages": [], "stream_options": {"include_usage": True}},
        1.0,
    )
    assert status == 200
    body = captured["body"]
    assert isinstance(body, dict)
    assert "stream_options" not in body
    assert payload == {"ok": True}


def test_stream_options_kept_on_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch)
    status, _payload = _http_transport(
        "http://upstream/v1/chat/completions",
        {},
        {
            "model": "m",
            "messages": [],
            "stream": True,
            "stream_options": {"include_usage": True},
        },
        1.0,
    )
    assert status == 200
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["stream_options"] == {"include_usage": True}


def test_max_tokens_translated_on_azure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Azure rejects max_tokens on newer models; the hub translates."""
    captured = _capture(monkeypatch)
    status, _payload = _http_transport(
        "https://example.openai.azure.com/openai/v1",
        {},
        {"model": "gpt-5-mini", "messages": [], "max_tokens": 64},
        1.0,
    )
    assert status == 200
    body = captured["body"]
    assert isinstance(body, dict)
    assert "max_tokens" not in body
    assert body["max_completion_tokens"] == 64


def test_max_tokens_kept_on_nonazure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-Azure upstreams receive max_tokens untouched."""
    captured = _capture(monkeypatch)
    _http_transport(
        "https://api.siliconflow.cn/v1/chat/completions",
        {},
        {"model": "Xing4.1", "messages": [], "max_tokens": 32},
        1.0,
    )
    body = captured["body"]
    assert body["max_tokens"] == 32
    assert "max_completion_tokens" not in body


def test_mercury_3_stream_uses_max_completion_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mercury 3 defaults to 256 tokens when sent the legacy field."""
    captured = _capture(monkeypatch)
    status, _payload = _http_transport(
        "https://api.inceptionlabs.ai/v1/chat/completions",
        {},
        {
            "model": "mercury-3",
            "messages": [],
            "max_tokens": 2048,
            "stream": True,
        },
        1.0,
    )
    assert status == 200
    body = captured["body"]
    assert isinstance(body, dict)
    assert "max_tokens" not in body
    assert body["max_completion_tokens"] == 2048
    assert body["stream"] is True


class _EmptyStreamResponse(_FakeResponse):
    """200 with an event-stream content type but zero bytes before close."""

    headers: ClassVar[dict[str, str]] = {"Content-Type": "text/event-stream"}

    def __init__(self) -> None:
        self.closed = False

    def read1(self, _size: int) -> bytes:
        return b""

    def close(self) -> None:
        self.closed = True


def test_empty_stream_becomes_502_not_200(monkeypatch: pytest.MonkeyPatch) -> None:
    """An upstream that answers 200/sse but sends no bytes must fail over.

    Previously the transport returned a 200 with a zero-byte stream, the client
    saw "HTTP 200, 0 bytes", raised EmptyStreamError, and the router never got a
    chance to try the next candidate. The eager first-chunk probe turns this into
    a retryable 502.
    """
    response = _EmptyStreamResponse()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_args, **_kwargs: response)
    status, payload = _http_transport(
        "http://upstream/v1/chat/completions", {}, {"model": "m", "stream": True}, 1.0
    )
    assert status == 502
    assert isinstance(payload, dict)
    err = payload.get("error", {})
    assert "empty" in err.get("message", "").lower()
    assert response.closed is True


@pytest.mark.parametrize("stream", [False, True])
def test_mercury_3_defaults_completion_limit_when_omitted(
    monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    """Avoid InceptionLabs' 256-token implicit default on either request path."""
    captured = _capture(monkeypatch)
    request_body: dict[str, object] = {
        "model": "mercury-3",
        "messages": [{"role": "user", "content": "long context"}],
    }
    if stream:
        request_body["stream"] = True
    status, _payload = _http_transport(
        "https://api.inceptionlabs.ai/v1/chat/completions", {}, request_body, 1.0
    )
    assert status == 200
    body = captured["body"]
    assert isinstance(body, dict)
    assert "max_tokens" not in body
    assert body["max_completion_tokens"] == 4096


def test_mercury_3_preserves_explicit_completion_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch)
    _http_transport(
        "https://api.inceptionlabs.ai/v1/chat/completions",
        {},
        {"model": "mercury-3", "messages": [], "max_completion_tokens": 8192, "max_tokens": 256},
        1.0,
    )
    body = captured["body"]
    assert isinstance(body, dict)
    assert body["max_completion_tokens"] == 8192
    assert "max_tokens" not in body


def test_mercury_3_downgrades_max_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mercury 3 rejects reasoning_effort=max/ultra with a bare 400.

    Hermes requests "max" effort; downgrading to "high" (a supported value) at
    the single forward choke point avoids a full validation-error round trip.
    """
    captured = _capture(monkeypatch)
    status, _payload = _http_transport(
        "https://api.inceptionlabs.ai/v1/chat/completions",
        {},
        {"model": "mercury-3", "messages": [], "reasoning_effort": "max"},
        1.0,
    )
    assert status == 200
    assert captured["body"]["reasoning_effort"] == "high"


def test_mercury_3_keeps_supported_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch)
    _http_transport(
        "https://api.inceptionlabs.ai/v1/chat/completions",
        {},
        {"model": "mercury-3", "messages": [], "reasoning_effort": "medium"},
        1.0,
    )
    assert captured["body"]["reasoning_effort"] == "medium"
