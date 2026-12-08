"""Render the weekly launchd agent for the decision model probe."""

from __future__ import annotations

import plistlib
from pathlib import Path

LABEL = "com.lampless.switchboard-decider-probe"


def render_plist(home: Path | str) -> bytes:
    """Return launchd plist bytes using paths rooted at *home*."""
    root = Path(home).expanduser()
    hosted = root / "switchboard-hosted"
    payload = {
        "Label": LABEL,
        "ProgramArguments": ["/bin/bash", str(hosted / "decider_probe_wrapper.sh")],
        "StartCalendarInterval": {"Weekday": 1, "Hour": 3, "Minute": 40},
        "StandardOutPath": str(hosted / "decider_probe.log"),
        "StandardErrorPath": str(hosted / "decider_probe.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)
