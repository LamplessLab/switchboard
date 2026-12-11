"""Runtime launcher for the HTTP proxy."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import replace
from pathlib import Path

from switchboard.catalog_probe import build_probe_plan, probe_models, quarantine_plan
from switchboard.config import load_config
from switchboard.server import ProxyConfig, ProxyServer, make_server

logger = logging.getLogger(__name__)
_REPROBE_INTERVAL_S = max(
    30.0,
    float(os.environ.get("SWITCHBOARD_CATALOG_REPROBE_INTERVAL_S", "300")),
)


def serve(config_path: Path | str, *, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Open the proxy listener immediately and probe the catalog in background."""
    config = load_config(config_path)
    server = make_server((host, port), config)
    probe_thread = threading.Thread(target=_catalog_probe_loop, args=(config,), daemon=True)
    probe_thread.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _probe_and_quarantine(config: ProxyConfig) -> None:
    """Probe after bind, then atomically update providers for later requests.

    A quarantined model stays in the configured pool marked
    ``enabled=False`` instead of being removed: routing skips it and
    ``/v1/models`` hides it, while the dashboard and the management API
    still list it with its off state. Removing a model outright would
    erase the provider from the console whenever its *last* model failed
    the probe (``if models:``), which makes a configured upstream
    disappear instead of reporting itself unhealthy.

    When every configured model is quarantined the pool is left
    untouched: a total probe failure (DNS, clock, network) must not
    blackhole routing when the upstreams may in fact be healthy.
    Quarantine is only useful while a healthy model remains.
    """
    providers_before_probe = config.providers
    results = probe_models(build_probe_plan(providers_before_probe))
    quarantined = quarantine_plan(results)
    if quarantined and len(quarantined) < sum(
        len(provider.models) for provider in providers_before_probe
    ):
        config.providers = tuple(
            replace(
                provider,
                models=tuple(
                    model
                    if f"{provider.name}/{model.name}" not in quarantined
                    else replace(model, enabled=False)
                    for model in provider.models
                ),
            )
            for provider in providers_before_probe
        )
    _write_catalog_report(results, Path("data/catalog_probe.json"))


def _catalog_probe_loop(config: ProxyConfig) -> None:
    _probe_and_quarantine(config)
    while True:
        time.sleep(_REPROBE_INTERVAL_S)
        try:
            _reprobe_quarantined(config)
        except Exception:
            # A failed recovery pass must not affect serving or stop future passes.
            logger.exception("Catalog recovery probe failed")
            continue


def _reprobe_quarantined(config: ProxyConfig) -> None:
    """Recheck disabled models and restore those that have recovered."""
    providers = config.providers
    disabled = [
        model_key
        for provider in providers
        for model in provider.models
        if not model.enabled
        for model_key in [f"{provider.name}/{model.name}"]
    ]
    if not disabled:
        return
    probe_providers = tuple(
        replace(
            provider,
            models=tuple(
                replace(model, enabled=True) if not model.enabled else model
                for model in provider.models
            ),
        )
        for provider in providers
    )
    plan = [entry for entry in build_probe_plan(probe_providers) if entry["model_key"] in disabled]
    results = probe_models(plan)
    recovered = {result["model_key"] for result in results if result.get("status") == "ok"}
    if not recovered:
        return
    config.providers = tuple(
        replace(
            provider,
            models=tuple(
                replace(model, enabled=True)
                if f"{provider.name}/{model.name}" in recovered
                else model
                for model in provider.models
            ),
        )
        for provider in providers
    )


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
