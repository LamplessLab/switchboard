"""Runtime launcher for the HTTP proxy."""

from __future__ import annotations

import threading
from pathlib import Path

from switchboard.config import load_config
from switchboard.server import ProxyConfig, ProxyServer, make_server


def serve(config_path: Path | str, *, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Validate configuration before opening the proxy listener."""
    config = load_config(config_path)
    server = make_server((host, port), config)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def start_server(config: ProxyConfig, *, host: str = "127.0.0.1", port: int = 0) -> ProxyServer:
    """Start a validated in-process proxy on a daemon thread.

    Returns the running ``ProxyServer`` (bound to ``host:port``; ``port=0``
    picks a free ephemeral port). The caller owns shutdown via
    ``server.shutdown(); server.server_close()``.
    """
    server = make_server((host, port), config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
