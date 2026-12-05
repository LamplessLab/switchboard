import json
import threading
import urllib.request

from switchboard.canary import CanaryMonitor
from switchboard.prices import Price
from switchboard.providers import Model, Provider
from switchboard.server import ProxyConfig, make_server


def _row(latency: float, outcome: str = "ok", ts: float = 0.0) -> dict[str, object]:
    return {"latency_ms": latency, "outcome": outcome, "ts": ts}


def test_degrades_on_p95_breach() -> None:
    monitor = CanaryMonitor(p95_ms=100, success_min=0.9)
    assert monitor.add(_row(101), now=0)


def test_degrades_on_success_rate_breach() -> None:
    monitor = CanaryMonitor(p95_ms=100, success_min=0.9)
    assert monitor.add(_row(10, "error"), now=0)


def test_recovery_requires_cooldown() -> None:
    monitor = CanaryMonitor(p95_ms=100, success_min=0.9, cooldown_s=60, window_s=1)
    assert monitor.add(_row(101), now=0)
    assert monitor.add(_row(10, ts=2), now=2)
    monitor.add(_row(10, ts=62), now=62)
    assert not monitor.degraded


def test_healthy_canary_routes_to_target_provider() -> None:
    providers = [
        Provider(
            name=name,
            kind="remote",
            base_url=f"https://{name}.example/v1",
            models=(Model("model", frozenset({"text"})),),
            cost_tier="free",
        )
        for name in ("fallback", "target")
    ]
    config = ProxyConfig(
        providers=providers,
        sheet={"model": Price(0.1, 0.1, "test", "https://example", "2026-01-01")},
        ceiling_usd=100,
        now=lambda: 1000,
        canary={"enabled": True, "target_provider": "target", "p95_ms": 100, "success_min": 0.9},
        env={"SWITCHBOARD_AUTH_TOKEN": "test-token"},
    )
    called: list[str] = []

    def transport(url, headers, payload, timeout):
        called.append(url)
        return 200, {"choices": []}

    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        body = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
        request = urllib.request.Request(
            f"http://{host}:{port}/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            assert response.status == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert called == ["https://target.example/v1/chat/completions"]
