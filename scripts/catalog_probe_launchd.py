"""Render the launchd agent for the nightly catalog probe."""

from __future__ import annotations

import plistlib
from pathlib import Path


LABEL = "com.lampless.switchboard-catalog-probe"


def render_plist(home: Path | str) -> bytes:
    """Return launchd plist bytes using paths rooted at *home*."""
    root = Path(home).expanduser()
    hosted = root / "switchboard-hosted"
    payload = {
        "Label": LABEL,
        "ProgramArguments": ["/bin/bash", str(hosted / "catalog_probe_wrapper.sh")],
        "StartCalendarInterval": {"Hour": 3, "Minute": 30},
        "StandardOutPath": str(hosted / "catalog_probe.log"),
        "StandardErrorPath": str(hosted / "catalog_probe.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)
