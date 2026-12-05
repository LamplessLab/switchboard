"""Regression: stream_options must not reach upstreams on non-stream requests.

SiliconFlow rejects stream_options without stream:true (HTTP 400, code 20015),
while other OpenAI-compatible upstreams tolerate it. The hub sanitizes.
"""

from __future__ import annotations

import json
import urllib.request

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
