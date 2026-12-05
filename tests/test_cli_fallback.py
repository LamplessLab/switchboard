"""PLAN 7.2 — dogfood CLI behind the hub, with safe fallback.

Table-driven, no external network, no real CLI binaries. The hub runs in-process
on localhost with an injected transport; the "CLI" is an injected runner.
"""

from __future__ import annotations

import io
import json
import threading
from contextlib import redirect_stdout
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

import pytest

from sources.cli_fallback import (
    build_proxy_config_from_pool,
    run_dogfood,
)
from sources.hermes_pool import build_pool
from switchboard.launcher import start_server
from switchboard.prices import Price
from switchboard.providers import Model, Provider
from switchboard.server import ProxyConfig, make_server

SHEET = {
    "demo-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
}
POOL_CONFIG = {
    "providers": {
        "demo": {
            "api": "https://upstream.example/v1",
            "key_env": "DEMO_API_KEY",
            "default_model": "demo-model",
            "cost_tier": "cheap",
        }
    }
}
SECRET_TOKEN = "hub-secret-token-DO-NOT-LEAK"
UPSTREAM_KEY = "upstream-secret-key-DO-NOT-LEAK"


class _UpstreamHandler(BaseHTTPRequestHandler):
    response_body: ClassVar[dict[str, Any]] = {
        "id": "chatcmpl-stub",
        "object": "chat.completion",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
        ],
    }
    seen_auth: ClassVar[list[str | None]] = []

    def do_POST(self) -> None:
        self.seen_auth.append(self.headers.get("Authorization"))
        raw = json.dumps(self.response_body).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: object) -> None:
        return


def _start_stub_upstream() -> tuple[ThreadingHTTPServer, str]:
    _UpstreamHandler.seen_auth = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}/v1"


def _pool():
    return build_pool(POOL_CONFIG, env={"DEMO_API_KEY": UPSTREAM_KEY})


def _make_proxy_config(*, auth_token: str = SECRET_TOKEN) -> ProxyConfig:
    return ProxyConfig(
        providers=_pool().providers,
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        env={"SWITCHBOARD_AUTH_TOKEN": auth_token, "DEMO_API_KEY": UPSTREAM_KEY},
        auth_mode="single",
        timeout_s=5.0,
    )


def _run(argv: list[str], *, input_text: str | None = None) -> tuple[int, str, str]:
    # Not used; tests inject runner.
    raise AssertionError("unexpected real runner call")


def test_hub_down_falls_back_to_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, str]] = []

    def runner(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
        calls.append(dict(env))
        return 0, f"direct:{argv[-1]}"

    def broken_starter(config: ProxyConfig):
        raise OSError("listen failed")

    buf = io.StringIO()
    with redirect_stdout(buf):
        result = run_dogfood(
            "ping",
            ["fake-cli"],
            pool=_pool(),
            env={"DEMO_API_KEY": UPSTREAM_KEY, "PATH": "/usr/bin"},
            sheet_path="unused",
            hub_token=SECRET_TOKEN,
            runner=runner,
            server_starter=broken_starter,
            config=_make_proxy_config(),
        )
    out = buf.getvalue()

    assert result.used_hub is False
    assert result.fallback_used is True
    assert result.direct_exit == 0
    assert result.direct_output == "direct:ping"
    assert result.routed_output.startswith("hub unavailable:")
    assert "fallback" in result.verdict
    # Only direct call happened.
    assert len(calls) == 1
    assert calls[0]["OPENAI_BASE_URL"] == "https://upstream.example/v1"
    assert calls[0]["OPENAI_API_KEY"] == UPSTREAM_KEY
    assert SECRET_TOKEN not in out
    assert UPSTREAM_KEY not in out


def test_no_token_returns_401_before_upstream_call() -> None:
    upstream_calls: list[str] = []

    def transport(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float):
        upstream_calls.append(url)
        return 200, {"id": "x", "object": "chat.completion", "choices": []}

    config = _make_proxy_config()
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            f"http://{host}:{port}/v1/chat/completions",
            data=json.dumps(
                {"model": "demo-model", "messages": [{"role": "user", "content": "hi"}]}
            ).encode(),
            headers={"Content-Type": "application/json"},  # no Authorization
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=5)  # noqa: S310
        assert err.value.code == 401
        body = json.loads(err.value.read().decode())
        assert body["error"]["code"] == "invalid_api_key"
        assert upstream_calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_end_to_end_smoke_against_local_stub_upstream() -> None:
    upstream, upstream_base = _start_stub_upstream()
    try:
        provider = Provider(
            name="stub",
            kind="remote",
            base_url=upstream_base,
            models=(Model("demo-model", frozenset({"text", "default"})),),
            cost_tier="cheap",
            key_env="DEMO_API_KEY",
        )
        config = ProxyConfig(
            providers=[provider],
            sheet=SHEET,
            ceiling_usd=10.0,
            window_s=3600.0,
            now=lambda: 1000.0,
            env={"SWITCHBOARD_AUTH_TOKEN": SECRET_TOKEN, "DEMO_API_KEY": UPSTREAM_KEY},
            auth_mode="single",
            timeout_s=5.0,
        )

        calls: list[dict[str, str]] = []

        def runner(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
            calls.append(
                {
                    "url": env.get("OPENAI_BASE_URL", ""),
                    "key": env.get("OPENAI_API_KEY", ""),
                }
            )
            # Simulate a non-interactive CLI that POSTs to the configured base URL.
            import urllib.request

            req = urllib.request.Request(  # noqa: S310 - localhost test server
                env["OPENAI_BASE_URL"].rstrip("/") + "/chat/completions",
                data=json.dumps(
                    {
                        "model": "demo-model",
                        "messages": [{"role": "user", "content": argv[-1]}],
                    }
                ).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {env['OPENAI_API_KEY']}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                payload = json.loads(resp.read().decode())
            return 0, payload["choices"][0]["message"]["content"]

        buf = io.StringIO()
        with redirect_stdout(buf):
            result = run_dogfood(
                "hello",
                ["fake-cli"],
                pool=build_pool(
                    {
                        "providers": {
                            "stub": {
                                "api": upstream_base,
                                "key_env": "DEMO_API_KEY",
                                "default_model": "demo-model",
                            }
                        }
                    },
                    env={"DEMO_API_KEY": UPSTREAM_KEY},
                ),
                env={"DEMO_API_KEY": UPSTREAM_KEY},
                hub_token=SECRET_TOKEN,
                runner=runner,
                config=config,
                server_starter=lambda cfg: start_server(cfg, host="127.0.0.1", port=0),
            )
        out = buf.getvalue()

        assert result.used_hub is True
        assert result.fallback_used is False
        assert result.routed_exit == 0
        assert result.direct_exit == 0
        assert result.routed_output == "ok"
        assert result.direct_output == "ok"
        assert result.verdict.startswith("verdict=match")
        assert len(result.comparisons) == 1
        assert result.comparisons[0].equal is True

        # Routed call went to hub with hub token; direct call went to upstream with upstream key.
        assert len(calls) == 2
        assert calls[0]["url"].startswith("http://127.0.0.1:")
        assert calls[0]["key"] == SECRET_TOKEN
        assert calls[1]["url"] == upstream_base
        assert calls[1]["key"] == UPSTREAM_KEY

        # Upstream saw hub-forwarded call + direct call, both with upstream key.
        # The hub token must never be sent upstream.
        assert _UpstreamHandler.seen_auth == [
            f"Bearer {UPSTREAM_KEY}",
            f"Bearer {UPSTREAM_KEY}",
        ]
        assert all(entry != f"Bearer {SECRET_TOKEN}" for entry in _UpstreamHandler.seen_auth)
        assert SECRET_TOKEN not in out
        assert UPSTREAM_KEY not in out
        assert "api_key" not in out.lower()
    finally:
        upstream.shutdown()
        upstream.server_close()


def test_routed_failure_falls_back_to_direct() -> None:
    calls: list[str] = []

    def runner(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
        calls.append(env["OPENAI_BASE_URL"])
        if env["OPENAI_BASE_URL"].startswith("http://127.0.0.1:"):
            return 2, "hub route failed"
        return 0, "direct-ok"

    # A server that will accept requests but upstream transport fails.
    def bad_transport(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float):
        return 502, {"error": {"message": "upstream down", "type": "upstream_error"}}

    config = _make_proxy_config()
    buf = io.StringIO()
    with redirect_stdout(buf):
        result = run_dogfood(
            "ping",
            ["fake-cli"],
            pool=_pool(),
            env={"DEMO_API_KEY": UPSTREAM_KEY},
            hub_token=SECRET_TOKEN,
            runner=runner,
            config=config,
            server_starter=lambda cfg: start_server(cfg, host="127.0.0.1", port=0),
        )

    # The runner treats the hub URL as a routed failure and direct URL as success.
    assert result.fallback_used is True
    assert result.direct_output == "direct-ok"
    assert calls[0].startswith("http://127.0.0.1:")
    assert calls[-1] == "https://upstream.example/v1"
    assert SECRET_TOKEN not in buf.getvalue()
    assert UPSTREAM_KEY not in buf.getvalue()


def test_build_proxy_config_from_pool_rejects_empty_pool() -> None:
    empty = build_pool({"providers": {}}, env={})
    with pytest.raises(ValueError, match="no usable providers"):
        build_proxy_config_from_pool(empty, auth_token=SECRET_TOKEN, env={})


def test_build_proxy_config_from_pool_rejects_empty_token() -> None:
    with pytest.raises(ValueError, match="auth_token"):
        build_proxy_config_from_pool(_pool(), auth_token="", env={})
