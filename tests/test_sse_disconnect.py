from __future__ import annotations

import json
import socket
import struct
import threading

import switchboard.server as server_module
from switchboard.availability import BreakerState
from switchboard.logging import RequestLogger
from switchboard.prices import Price
from switchboard.providers import Model, Provider
from switchboard.server import ProxyConfig, _SSEStream, make_server

TOKEN = "sk-disconnect-test"


class BlockingResponse:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.closed = False
        self.reads = 0

    def read1(self, _size: int) -> bytes:
        self.reads += 1
        if self.reads == 1:
            return b"data: first\n\n"
        assert self.release.wait(5)
        return b"data: second\n\n"

    def close(self) -> None:
        self.closed = True


def test_sse_client_disconnect_does_not_fail_breakers(monkeypatch) -> None:
    records: list[str] = []
    monkeypatch.setattr(server_module, "default_logger", lambda: RequestLogger(sink=records.append))
    response = BlockingResponse()
    stream = _SSEStream(response)

    def transport(_url, _headers, _body, _timeout):
        return 200, stream

    provider = Provider(
        name="bravo",
        kind="remote",
        base_url="https://bravo.example/v1",
        models=(Model("cheap-model", frozenset({"text", "fast"})),),
        cost_tier="free",
        key_env="BRAVO_KEY",
    )
    initial = {
        "bravo": BreakerState("closed", 1),
        "bravo/cheap-model": BreakerState("closed", 2),
    }
    config = ProxyConfig(
        providers=[provider],
        sheet={"cheap-model": Price(0.1, 0.4, "published", "https://example", "2026-12-04")},
        ceiling_usd=10,
        window_s=3600,
        now=lambda: 1000,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN, "BRAVO_KEY": "sk-bravo"},
        breaker_states=dict(initial),
    )
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.create_connection(server.server_address, timeout=5)
    client.settimeout(5)
    try:
        payload = json.dumps(
            {
                "model": "cheap-model",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()
        request = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            + f"Host: 127.0.0.1:{server.server_address[1]}\r\n".encode()
            + f"Authorization: Bearer {TOKEN}\r\n".encode()
            + b"Content-Type: application/json\r\nConnection: close\r\n"
            + f"Content-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )
        client.sendall(request)
        received = bytearray()
        while b"data: first\n\n" not in received:
            received.extend(client.recv(4096))
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        client.close()
        response.release.set()
        for _ in range(100):
            if records:
                break
            threading.Event().wait(0.01)
        assert records
        record = json.loads(records[0])
        assert record["outcome"] == "client_disconnect"
        assert config.breaker_states == initial
        assert response.closed
    finally:
        response.release.set()
        try:
            client.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
