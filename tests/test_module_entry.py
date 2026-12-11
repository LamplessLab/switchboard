"""`python -m switchboard` is a supported entry point (no console script needed)."""

from __future__ import annotations

import subprocess
import sys

from switchboard import __version__


def test_python_dash_m_switchboard_reports_version() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "switchboard", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == f"switchboard {__version__}"
