"""Runtime launcher for the HTTP proxy."""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path

from switchboard.catalog_probe import build_probe_plan, probe_models, quarantine_plan
from switchboard.config import load_config
from switchboard.server import ProxyConfig, ProxyServer, make_server


def serve(config_path: Path | str, *, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Open the proxy listener immediately and probe the catalog in background."""
    config = load_config(config_path)
    server = make_server((host, port), config)
    probe_thread = threading.Thread(target=_probe_and_quarantine, args=(config,), daemon=True)
    probe_thread.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _probe_and_quarantine(config: ProxyConfig) -> None:
    """Probe after bind, then atomically update providers for later requests."""
    providers_before_probe = config.providers
    results = probe_models(build_probe_plan(providers_before_probe))
    quarantined = quarantine_plan(results)
    if quarantined:
        providers = []
        for provider in providers_before_probe:
            models = tuple(
                model
                for model in provider.models
                if f"{provider.name}/{model.name}" not in quarantined
            )
            if models:
                providers.append(replace(provider, models=models))
        # Keep serving with the configured catalog if every probe failed.
        # Quarantine is only useful when at least one healthy model remains.
        if providers:
            config.providers = tuple(providers)
    _write_catalog_report(results, Path("data/catalog_probe.json"))


def _write_catalog_report(results: list[dict[str, object]], path: Path) -> None:
    """Persist probe outcomes without credentials for the nightly job/dashboard."""
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    report = [
        {
            "provider": result["provider"],
            "model": result["model"],
            "status": result["status"],
            "reason": result["reason"],
        }
        for result in results
    ]
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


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
