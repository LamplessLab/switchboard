"""Runtime launcher for the HTTP proxy."""

from __future__ import annotations

from pathlib import Path

from switchboard.config import load_config
from switchboard.server import make_server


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
