"""PLAN 4.3 — static contracts for the Dockerfile and docker-compose packaging.

These tests parse the packaging files (no Docker daemon, no network) and assert
the deployment contract: the image builds the package, copies only what it
needs, bakes in no secrets, single-user auth comes from the environment, spend
caps default sanely, the routing log lives on a volume, and the healthcheck
hits /health.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"

# A value that looks like a baked-in credential: a long high-entropy token-ish
# literal assigned to something secret-shaped. Env references (${NAME}, $NAME)
# and empty placeholders are fine.
_SECRET_ASSIGN = re.compile(
    r"(?i)(token|secret|api[_-]?key|password|passwd|credential)\s*[:=]\s*['\"]?([A-Za-z0-9._\-]{12,})"
)
_ENV_REF = re.compile(r"^\$\{?[A-Za-z_][A-Za-z0-9_]*\}?$")


def _read(path: Path) -> str:
    return path.read_text()


def _compose() -> dict[str, Any]:
    raw = yaml.safe_load(_read(COMPOSE))
    assert isinstance(raw, dict)
    return raw


def _service(compose: dict[str, Any]) -> dict[str, Any]:
    services = compose.get("services")
    assert isinstance(services, dict) and services
    first = next(iter(services.values()))
    assert isinstance(first, dict)
    return first


def _env_map(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment")
    assert isinstance(env, dict)
    return {str(k): str(v) for k, v in env.items()}


# --- Dockerfile -----------------------------------------------------------


def test_dockerfile_exists() -> None:
    assert DOCKERFILE.is_file()


def test_dockerfile_builds_and_installs_the_package() -> None:
    text = _read(DOCKERFILE)
    assert "pyproject.toml" in text
    assert "pip wheel" in text or "pip install" in text
    # The default command runs the server via the installed console script.
    assert "switchboard" in text
    assert "serve" in text


def test_dockerfile_copies_only_needed_files() -> None:
    text = _read(DOCKERFILE)
    # Only the package, build metadata, and the sample config are copied in.
    for needed in ("switchboard", "pyproject.toml", "README.md", "switchboard.yaml"):
        assert needed in text, needed
    # Inspect COPY sources only: nothing from tests/evals/scripts/venv/git and
    # no host data directory is copied into the image.
    copy_lines = [ln for ln in text.splitlines() if ln.lstrip().upper().startswith("COPY")]
    assert copy_lines
    for line in copy_lines:
        for forbidden in ("tests", "evals", "scripts", ".venv", ".git", "data"):
            assert forbidden not in line, line


def test_dockerfile_bakes_no_secrets() -> None:
    text = _read(DOCKERFILE)
    for line in text.splitlines():
        for match in _SECRET_ASSIGN.finditer(line):
            value = match.group(2)
            assert _ENV_REF.match(value), f"literal secret in Dockerfile: {line!r}"


def test_dockerfile_runs_as_non_root() -> None:
    text = _read(DOCKERFILE)
    assert re.search(r"(?m)^USER\s+(?!root)\S+", text)


# --- docker-compose -------------------------------------------------------


def test_compose_exists_and_parses() -> None:
    assert COMPOSE.is_file()
    assert _compose()


def test_compose_requires_auth_token_from_env() -> None:
    env = _env_map(_service(_compose()))
    assert "SWITCHBOARD_AUTH_TOKEN" in env
    # Required: the ${VAR:?...} form fails fast when unset.
    assert re.search(r"\$\{SWITCHBOARD_AUTH_TOKEN:\?", env["SWITCHBOARD_AUTH_TOKEN"])


def test_compose_spend_caps_have_sane_defaults() -> None:
    env = _env_map(_service(_compose()))
    ceiling = env.get("SWITCHBOARD_SPEND_CEILING_USD", "")
    window = env.get("SWITCHBOARD_SPEND_WINDOW_S", "")
    assert re.search(r"\$\{SWITCHBOARD_SPEND_CEILING_USD:-5\.0\}", ceiling)
    assert re.search(r"\$\{SWITCHBOARD_SPEND_WINDOW_S:-3600\}", window)


def test_compose_bakes_no_literal_secrets() -> None:
    for line in _read(COMPOSE).splitlines():
        for match in _SECRET_ASSIGN.finditer(line):
            value = match.group(2)
            assert _ENV_REF.match(value), f"literal secret in compose: {line!r}"


def test_compose_mounts_routing_log_volume() -> None:
    compose = _compose()
    service = _service(compose)
    volumes = service.get("volumes")
    assert isinstance(volumes, list) and volumes
    assert any("/data" in str(v) for v in volumes)
    top = compose.get("volumes")
    assert isinstance(top, dict) and "routing_log" in top


def test_compose_healthcheck_hits_health_endpoint() -> None:
    service = _service(_compose())
    check = service.get("healthcheck")
    assert isinstance(check, dict)
    assert "/health" in str(check.get("test"))


# --- table-driven cross-file contract -------------------------------------


CONTRACT_ROWS = [
    ("SWITCHBOARD_AUTH_TOKEN", "required"),
    ("SWITCHBOARD_SPEND_CEILING_USD", "optional"),
    ("SWITCHBOARD_SPEND_WINDOW_S", "optional"),
]


def test_compose_env_contract_table() -> None:
    env = _env_map(_service(_compose()))
    for name, required in CONTRACT_ROWS:
        assert name in env, name
        value = env[name]
        if required == "required":
            assert ":?" in value, name
        else:
            assert ":-" in value, name


def test_healthcheck_path_is_health_table() -> None:
    service = _service(_compose())
    check = service.get("healthcheck")
    assert isinstance(check, dict)
    blob = str(check.get("test"))
    for path in ("/health",):
        assert path in blob


# --- package data ----------------------------------------------------------


def test_package_data_ships_every_runtime_yaml() -> None:
    """Every data file the code loads from its own package dir is shipped.

    ``price_source``/``prices`` read ``fx.yaml``/``prices.yaml`` next to the
    module; a wheel that omits one silently loses the feature, so the
    package-data list in pyproject.toml must name every yaml in the package.
    """
    pyproject = _read(ROOT / "pyproject.toml")
    package_yamls = sorted(p.name for p in (ROOT / "switchboard").glob("*.yaml"))
    assert package_yamls
    for name in package_yamls:
        assert name in pyproject, f"{name} missing from [tool.setuptools.package-data]"
