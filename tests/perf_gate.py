"""PLAN 0.5 — perf gate.

Enforces the lightweight budgets from QUALITY.md so they cannot rot.
Deterministic only: injected clock (perf_counter), seeded RNG, no sleep/network.
The cold-start subprocess is the one sanctioned subprocess.
"""

from __future__ import annotations

import os
import random
import subprocess
import sys
import time
from pathlib import Path

import pytest

# QUALITY.md: cold start < 1.5 s. Import is a slice of that; keep a tight ceiling.
IMPORT_BUDGET_S = 0.5
COLD_START_BUDGET_S = 1.5
ROUTING_P50_BUDGET_S = 0.005

REPO_ROOT = Path(__file__).resolve().parents[1]


def _skip_if_overloaded() -> None:
    cpus = os.cpu_count() or 1
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        return
    # Loud skip rather than a flaky failure on a contended machine.
    if load1 > cpus * 2:
        pytest.skip(
            f"machine overloaded (load1={load1:.2f}, cpus={cpus}); "
            "skipping perf assertion to avoid flake"
        )


def _run(cmd: list[str]) -> tuple[int, float, str, str]:
    env = os.environ.copy()
    # Ensure the subprocess measures this worktree's package, not an installed copy.
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) if not existing else f"{REPO_ROOT}{os.pathsep}{existing}"
    started = time.perf_counter()
    proc = subprocess.run(  # noqa: S603 - sanctioned perf-gate subprocess (fixed argv)
        cmd,
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
        env=env,
    )
    elapsed = time.perf_counter() - started
    return proc.returncode, elapsed, proc.stdout, proc.stderr


def test_import_time_budget() -> None:
    """Importing the package must stay well under the cold-start budget."""
    _skip_if_overloaded()
    code = "import switchboard"  # clean interpreter, no warm cache in-process
    rc, elapsed, _out, err = _run([sys.executable, "-c", code])
    assert rc == 0, f"import failed: {err}"
    assert elapsed < IMPORT_BUDGET_S, (
        f"import took {elapsed:.3f}s, budget <{IMPORT_BUDGET_S:.1f}s (QUALITY.md lightweight)"
    )


def test_cold_start_version_budget() -> None:
    """`switchboard --version` cold start must stay under QUALITY.md's 1.5s budget."""
    _skip_if_overloaded()
    switchboard = Path(sys.executable).with_name("switchboard")
    if switchboard.exists():
        cmd = [str(switchboard), "--version"]
    else:
        # Fallback for environments without the console script installed.
        cmd = [
            sys.executable,
            "-c",
            "from switchboard.cli import main; raise SystemExit(main(['--version']))",
        ]
    rc, elapsed, out, err = _run(cmd)
    assert rc == 0, f"switchboard --version failed: {err}"
    assert "switchboard" in out.lower()
    assert elapsed < COLD_START_BUDGET_S, (
        f"cold start took {elapsed:.3f}s, budget <{COLD_START_BUDGET_S:.1f}s "
        "(QUALITY.md: cold start < 1.5 s)"
    )


@pytest.mark.skip(
    reason=(
        "routing core not landed yet (PLAN M1); p50 <5ms budget will be enforced by a "
        "seeded microbenchmark once routing exists. No routing numbers invented."
    )
)
def test_routing_p50_budget_placeholder() -> None:
    """Seeded microbenchmark placeholder for PLAN M1 routing overhead (<5ms p50)."""
    rng = random.Random(0)  # deterministic seed; no sleep/network
    samples_ms: list[float] = []
    for _ in range(100):
        started = time.perf_counter()
        # Placeholder workload: replaced by real routing call when M1 lands.
        rng.random()
        samples_ms.append((time.perf_counter() - started) * 1000)
    samples_ms.sort()
    p50 = samples_ms[len(samples_ms) // 2]
    assert p50 < ROUTING_P50_BUDGET_S * 1000
