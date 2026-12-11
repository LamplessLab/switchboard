"""PLAN 4.4 — install docs and cold-start smoke contracts.

Table-driven, no network, no Docker: parse README.md and the smoke script and
assert the documented install path matches what the script actually shells out
to. Every row is (env var, required, substring the README must document).
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
SMOKE = ROOT / "scripts" / "cold_start_smoke.sh"
INSTALL_SH = ROOT / "install.sh"
UNINSTALL_SH = ROOT / "uninstall.sh"

README_TEXT = README.read_text()
SMOKE_TEXT = SMOKE.read_text()

# (variable, required, documented meaning fragment)
ENV_ROWS = [
    ("SWITCHBOARD_AUTH_TOKEN", True, "yes", "Authorization: Bearer"),
    ("SWITCHBOARD_SPEND_CEILING_USD", False, "no", "Spend cap in USD"),
    ("SWITCHBOARD_SPEND_WINDOW_S", False, "no", "Spend window in seconds"),
    ("SWITCHBOARD_KEY_<NAME>", False, "per upstream", "api_key: ${SWITCHBOARD_KEY_<NAME>}"),
    ("<NAME>_API_KEY", False, "per upstream", "key_env: <NAME>"),
]

# Commands the smoke script is allowed to shell out to, and the README snippet
# that must document each one.
DOCUMENTED_COMMANDS = [
    ("switchboard --version", "switchboard --version"),
    ("switchboard serve --help", "switchboard serve --help"),
]


def test_readme_exists() -> None:
    assert README.is_file()
    assert README_TEXT.strip()


def test_readme_has_install_section() -> None:
    assert re.search(r"(?m)^## Install\s*$", README_TEXT)


def test_readme_has_quick_start_section() -> None:
    assert re.search(r"(?m)^## Quick start\s*$", README_TEXT)


def test_readme_documents_github_install() -> None:
    assert "git+https://github.com/LamplessLab/switchboard" in README_TEXT
    assert "./install.sh" in README_TEXT


def test_readme_documents_local_wheel_install() -> None:
    assert "pip wheel" in README_TEXT
    assert ".whl" in README_TEXT


@pytest.mark.parametrize(("variable", "required", "cell", "meaning"), ENV_ROWS)
def test_readme_documents_env_var(variable: str, required: bool, cell: str, meaning: str) -> None:
    assert variable in README_TEXT, variable
    assert meaning in README_TEXT, meaning
    # The variable must have its own reference-table row whose Required cell is
    # exactly "yes" (required), or "no"/"per upstream" (optional).
    row = next(
        (ln for ln in README_TEXT.splitlines() if ln.startswith("| `") and f"`{variable}`" in ln),
        None,
    )
    assert row is not None, variable
    cells = [part.strip() for part in row.strip().strip("|").split("|")]
    assert cells[0] == f"`{variable}`", variable
    if required:
        assert cells[1] == "yes", variable
    else:
        assert cells[1] in {"no", "per upstream"}, variable
    assert cell in row, variable


def test_readme_env_table_has_no_literal_secrets() -> None:
    pattern = re.compile(r"(?i)(token|secret|api[_-]?key)\s*[:=]\s*['\"]?([A-Za-z0-9._\-]{12,})")
    for line in README_TEXT.splitlines():
        if not line.startswith("| `"):
            continue
        for match in pattern.finditer(line):
            value = match.group(2)
            assert value.startswith("${") or value.startswith("<"), line


# --- cold-start smoke script ----------------------------------------------


def test_smoke_script_exists_and_is_executable() -> None:
    assert SMOKE.is_file()
    mode = SMOKE.stat().st_mode
    assert mode & stat.S_IXUSR, "cold_start_smoke.sh must be executable"


def test_smoke_script_is_dependency_free() -> None:
    # Only bash builtins, the standard library via python3 -m venv/pip, and the
    # documented switchboard commands. No curl, docker, network fetchers, or jq.
    for forbidden in ("curl", "wget", "docker", "npm", "jq", "brew"):
        assert forbidden not in SMOKE_TEXT, forbidden


def test_smoke_script_creates_fresh_venv_and_installs() -> None:
    assert "-m venv" in SMOKE_TEXT
    assert "pip install" in SMOKE_TEXT


def test_smoke_script_fails_hard() -> None:
    assert "set -euo pipefail" in SMOKE_TEXT
    assert SMOKE_TEXT.count("fail ") >= 3


@pytest.mark.parametrize(("command", "documented"), DOCUMENTED_COMMANDS)
def test_smoke_only_runs_documented_commands(command: str, documented: str) -> None:
    assert command in SMOKE_TEXT, command
    assert documented in README_TEXT, documented


def test_smoke_runs_no_undocumented_switchboard_subcommand() -> None:
    used = set(re.findall(r"\$SWITCHBOARD\s+([a-z-]+)", SMOKE_TEXT))
    assert used <= {"--version", "serve"}, used


def test_smoke_cleans_up_and_reports_ok() -> None:
    assert "trap" in SMOKE_TEXT and "rm -rf" in SMOKE_TEXT
    assert "== OK" in SMOKE_TEXT


def test_smoke_script_runs_green(tmp_path: Path) -> None:
    """Execute the smoke script itself: fresh venv, install, documented commands."""
    import subprocess
    import sys

    python = sys.executable
    env = dict(os.environ)
    env["PY"] = python
    proc = subprocess.run(  # noqa: S603 - fixed argv, repo-local script
        [str(SMOKE)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "switchboard" in proc.stdout
    assert "== OK" in proc.stdout


def test_install_scripts_exist_and_are_executable() -> None:
    for script in (INSTALL_SH, UNINSTALL_SH):
        assert script.is_file(), script
        assert script.stat().st_mode & stat.S_IXUSR, f"{script.name} must be executable"


def test_install_script_contract() -> None:
    text = INSTALL_SH.read_text()
    assert "set -euo pipefail" in text
    assert "-m venv" in text and "pip" in text
    assert "ln -sf" in text and "switchboard" in text
