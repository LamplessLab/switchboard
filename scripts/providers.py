#!/usr/bin/env python3
"""Live discovery of the T3 agent fleet: enabled providers + usable model slugs.

The static roster in PROVIDERS.md is a snapshot; this script is the truth at
dispatch time. Model slugs and provider availability change without notice, so
the supervisor runs this before every dispatch.

Sources:
  ~/.t3/userdata/settings.json        -> providerInstances (enabled drivers)
  ~/.t3/userdata/model-manifest.json  -> currentModels per native driver
  t3 thread list --project <id> --json -> (provider, model) pairs actually used

Read-only. No network. Prints a compact table.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import defaultdict

T3_HOME = os.path.expanduser("~/.t3")
SETTINGS = os.path.join(T3_HOME, "userdata", "settings.json")
MANIFEST = os.path.join(T3_HOME, "userdata", "model-manifest.json")


def load(path: str) -> dict:
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def enabled_providers(settings: dict) -> list[str]:
    instances = settings.get("providerInstances") or {}
    return sorted(k for k, v in instances.items() if isinstance(v, dict) and v.get("enabled"))


def native_models(manifest: dict) -> dict[str, list[str]]:
    return (manifest.get("manifest") or {}).get("currentModels") or {}


def recent_usage(project_id: str) -> dict[str, set[str]]:
    """(provider, model) pairs from recent threads, best effort."""
    used: dict[str, set[str]] = defaultdict(set)
    try:
        out = subprocess.run(
            ["t3", "thread", "list", "--project", project_id, "--json"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        ).stdout
        threads = json.loads(out) if out.strip() else []
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return used
    for t in threads if isinstance(threads, list) else []:
        prov = t.get("providerInstanceId")
        model = t.get("model")
        if prov and model:
            used[prov].add(model)
    return used


def main() -> int:
    project = sys.argv[1] if len(sys.argv) > 1 else ""
    settings = load(SETTINGS)
    manifest = load(MANIFEST)
    provs = enabled_providers(settings)
    models = native_models(manifest)
    used = recent_usage(project) if project else {}

    if not provs:
        print("no enabled providers found in settings.json")
        return 1

    print(f"enabled providers ({len(provs)}):")
    for p in provs:
        listed = models.get(p) or sorted(used.get(p, ()))
        tag = "" if listed else " (no model list cached - probe before dispatch)"
        print(f"  {p:28} {', '.join(listed) if listed else '-'}{tag}")

    if used:
        print("\nrecently used (provider -> models):")
        for p, ms in sorted(used.items()):
            print(f"  {p:28} {', '.join(sorted(ms))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
