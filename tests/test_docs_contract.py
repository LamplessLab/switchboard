"""PLAN 6.3 — documentation contracts.

The docs are executable contracts, not prose:

* every relative file reference in `README.md` and `docs/*.md` resolves to a
  real file;
* the config keys and closed vocabularies documented in `docs/CONFIG.md` match
  the loader schema imported from `switchboard.config` / `switchboard.providers`
  (the test never re-declares the schema it checks);
* every complete YAML example in the docs actually loads through
  `load_config` with the real loader;
* the quickstarts contain the commands a reader needs and a loadable config;
* no doc contains a committed key, token, or private-key block.

Deterministic, offline, no subprocess.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from switchboard import config as config_module
from switchboard import providers as providers_module
from switchboard.auth import AUTH_MODES
from switchboard.config import load_config
from switchboard.providers import ValidationError

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
README = ROOT / "README.md"

CONFIG_DOC = DOCS / "CONFIG.md"
TROUBLESHOOTING = DOCS / "TROUBLESHOOTING.md"
QUICKSTARTS = [
    DOCS / "QUICKSTART_OLLAMA.md",
    DOCS / "QUICKSTART_SILICONFLOW.md",
    DOCS / "QUICKSTART_OPENAI.md",
]

# `switchboard/config.py` validates spend_caps against an inline literal set
# rather than exporting a constant. Keep the two names here so the required-key
# behaviour can be proven against the real loader below; the schema equality
# test still derives every other key from the imported modules.
SPEND_CAP_FIELDS = ("ceiling_usd", "window_s")

_FENCE = re.compile(r"```([A-Za-z0-9_-]*)[ \t]*\n(.*?)```", re.DOTALL)
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MD_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")

# Shapes of real credentials. Placeholders (`sk-...`, `${NAME}`, `<token>`)
# never match because they carry no long alphanumeric run.
_SECRET_SHAPES = (
    re.compile(r"\bsk-[A-Za-z0-9]{8,}\b"),
    re.compile(r"\bsk-proj-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\b[0-9a-f]{40,}\b"),
)
_SECRET_ASSIGN = re.compile(
    r"(?i)(token|secret|api[_-]?key|password|credential)\s*[:=]\s*['\"]?([^\s'\"|`)]+)"
)
_PLACEHOLDER_WORDS = (
    "your",
    "example",
    "dummy",
    "placeholder",
    "changeme",
    "redacted",
    "token",
    "secret",
    "none",
    "null",
    "...",
    "openssl",
)
_HEXISH = re.compile(r"^[0-9a-fA-F]{32,}$")

_FILE_SUFFIXES = (
    ".md",
    ".yaml",
    ".yml",
    ".sh",
    ".py",
    ".txt",
    ".json",
    ".toml",
    ".cfg",
    ".conf",
)
_RUNTIME_PREFIXES = ("data/", "dist/", "build/", ".venv/", "/" + "tmp/", "/data/", "~/")
_RUNTIME_NAMES = {"users.json", "routing_log", "keys.sqlite", "routing_log.sqlite"}


def _docs() -> list[Path]:
    return [README, *sorted(DOCS.glob("*.md"))]


def _blocks(text: str, info: str) -> list[str]:
    """Bodies of every fenced block whose info string is exactly ``info``."""
    return [body for label, body in _FENCE.findall(text) if label == info]


def _schema_keys() -> set[str]:
    keys = set(config_module._TOP_LEVEL_FIELDS)
    keys |= {f"providers[].{name}" for name in providers_module._PROVIDER_FIELDS}
    keys |= {f"providers[].models[].{name}" for name in providers_module._MODEL_FIELDS}
    keys |= {f"auth.{name}" for name in config_module._AUTH_FIELDS}
    keys |= {f"spend_caps.{name}" for name in SPEND_CAP_FIELDS}
    return keys


def _documented_keys() -> set[str]:
    blocks = _blocks(CONFIG_DOC.read_text(), "config-keys")
    assert len(blocks) == 1, "docs/CONFIG.md must have exactly one ```config-keys block"
    return {line.strip() for line in blocks[0].splitlines() if line.strip()}


def _documented_values() -> dict[str, set[str]]:
    blocks = _blocks(CONFIG_DOC.read_text(), "config-values")
    assert len(blocks) == 1, "docs/CONFIG.md must have exactly one ```config-values block"
    values: dict[str, set[str]] = {}
    for line in blocks[0].splitlines():
        line = line.strip()
        if not line:
            continue
        name, separator, raw = line.partition(":")
        assert separator, f"config-values line is not 'name: values': {line!r}"
        values[name.strip()] = set(raw.split())
    return values


def _full_examples(path: Path) -> list[tuple[str, dict[str, Any]]]:
    """Complete YAML examples: a mapping with providers, auth, and spend_caps."""
    examples: list[tuple[str, dict[str, Any]]] = []
    for body in _blocks(path.read_text(), "yaml"):
        try:
            raw = yaml.safe_load(body)
        except yaml.YAMLError:
            continue
        if isinstance(raw, dict) and {"providers", "auth", "spend_caps"} <= set(raw):
            examples.append((body, raw))
    return examples


def _env_for(text: str) -> dict[str, str]:
    env = {"SWITCHBOARD_AUTH_TOKEN": "test-token"}
    env.update({name: f"test-{name.lower()}" for name in _ENV_REF.findall(text)})
    return env


def _load_text(tmp_path: Path, text: str) -> Any:
    path = tmp_path / "switchboard.yaml"
    path.write_text(text)
    return load_config(path, env=_env_for(text))


def _load_mapping(tmp_path: Path, raw: dict[str, Any]) -> Any:
    text = yaml.safe_dump(raw)
    return _load_text(tmp_path, text)


# --- file references -------------------------------------------------------


def test_readme_and_docs_exist() -> None:
    for path in _docs():
        assert path.is_file(), path
        assert path.read_text().strip(), path


@pytest.mark.parametrize("path", _docs(), ids=lambda p: p.name)
def test_relative_markdown_links_resolve(path: Path) -> None:
    for target in _MD_LINK.findall(path.read_text()):
        if target.startswith(("http://", "https://", "mailto:", "tel:", "#")):
            continue
        relative = target.split("#", 1)[0]
        if not relative:
            continue
        resolved = (path.parent / relative).resolve()
        assert resolved.exists(), f"{path.name} links to missing {relative}"


def _inline_file_refs(text: str) -> set[str]:
    refs: set[str] = set()
    for value in _INLINE_CODE.findall(text):
        candidate = value.strip()
        if not candidate or candidate.startswith(("http://", "https://", "mailto:")):
            continue
        if any(char in candidate for char in " \t<>*$|(){}=\"'[]"):
            continue
        candidate = candidate.split("#", 1)[0]
        if candidate.startswith(_RUNTIME_PREFIXES):
            continue
        if Path(candidate).name in _RUNTIME_NAMES:
            continue
        if not candidate.endswith(_FILE_SUFFIXES):
            continue
        # Bare config filenames in a quickstart ("save this as foo.yaml") are
        # files the reader creates, not repo references. Only check paths that
        # point into the repo (a directory component) plus the shipped sample.
        if "/" not in candidate and candidate != "switchboard.yaml":
            continue
        refs.add(candidate)
    return refs


@pytest.mark.parametrize("path", _docs(), ids=lambda p: p.name)
def test_inline_file_references_exist(path: Path) -> None:
    for relative in _inline_file_refs(path.read_text()):
        assert (ROOT / relative).resolve().exists(), f"{path.name} references missing {relative}"


def test_docs_link_the_config_and_troubleshooting_pages() -> None:
    config_text = CONFIG_DOC.read_text()
    assert "QUICKSTART_OLLAMA.md" in config_text
    assert "QUICKSTART_SILICONFLOW.md" in config_text
    assert "QUICKSTART_OPENAI.md" in config_text
    assert "TROUBLESHOOTING.md" in config_text
    assert "CONFIG.md" in TROUBLESHOOTING.read_text()


# --- config schema contract ------------------------------------------------


def test_documented_keys_match_loader_schema() -> None:
    assert _documented_keys() == _schema_keys()


def test_documented_values_match_loader_vocabularies() -> None:
    assert _documented_values() == {
        "kinds": set(providers_module.KINDS),
        "tiers": set(providers_module.COST_TIERS),
        "capabilities": set(providers_module.CAPABILITY_CLASSES),
        "auth_modes": set(AUTH_MODES),
    }


def test_config_doc_has_a_complete_loadable_example(tmp_path: Path) -> None:
    examples = _full_examples(CONFIG_DOC)
    assert len(examples) == 1, "docs/CONFIG.md must have one complete example"
    body, _ = examples[0]
    loaded = _load_text(tmp_path, body)
    assert loaded.providers
    assert loaded.ceiling_usd > 0
    assert loaded.window_s > 0


def test_documented_spend_caps_are_required_by_loader(tmp_path: Path) -> None:
    _, raw = _full_examples(CONFIG_DOC)[0]
    for field in SPEND_CAP_FIELDS:
        caps = {
            key: value
            for key, value in raw["spend_caps"].items()  # type: ignore[union-attr]
            if key != field
        }
        with pytest.raises(ValidationError, match="spend_caps must define"):
            _load_mapping(tmp_path, {**raw, "spend_caps": caps})


def test_undocumented_spend_cap_key_is_rejected(tmp_path: Path) -> None:
    _, raw = _full_examples(CONFIG_DOC)[0]
    caps = {**raw["spend_caps"], "bogus": 1}  # type: ignore[index]
    with pytest.raises(ValidationError, match="spend_caps must define"):
        _load_mapping(tmp_path, {**raw, "spend_caps": caps})


# --- quickstarts -----------------------------------------------------------


@pytest.mark.parametrize("path", QUICKSTARTS, ids=lambda p: p.name)
def test_quickstart_exists_and_shows_the_workflow(path: Path) -> None:
    assert path.is_file(), path
    text = path.read_text()
    assert "pip install git+https://github.com/LamplessLab/switchboard" in text
    assert "switchboard serve --config" in text
    assert "SWITCHBOARD_AUTH_TOKEN" in text
    assert "/health" in text
    assert "/v1/models" in text
    assert "/v1/chat/completions" in text


@pytest.mark.parametrize("path", QUICKSTARTS, ids=lambda p: p.name)
def test_quickstart_config_loads_through_the_real_loader(path: Path, tmp_path: Path) -> None:
    examples = _full_examples(path)
    assert len(examples) == 1, f"{path.name} must have one complete YAML config"
    loaded = _load_text(tmp_path, examples[0][0])
    assert loaded.providers


# --- secrets ---------------------------------------------------------------


@pytest.mark.parametrize("path", _docs(), ids=lambda p: p.name)
def test_docs_contain_no_secret_shaped_literals(path: Path) -> None:
    text = path.read_text()
    for shape in _SECRET_SHAPES:
        for match in shape.finditer(text):
            pytest.fail(f"{path.name} contains a secret-shaped literal: {match.group(0)!r}")


@pytest.mark.parametrize("path", _docs(), ids=lambda p: p.name)
def test_docs_contain_no_private_key_blocks(path: Path) -> None:
    assert "BEGIN PRIVATE KEY" not in path.read_text(), path.name
    assert "BEGIN RSA PRIVATE KEY" not in path.read_text(), path.name


@pytest.mark.parametrize("path", _docs(), ids=lambda p: p.name)
def test_secret_assignments_are_placeholders(path: Path) -> None:
    """A token/key assignment must point at env, a placeholder, or a label."""
    for line in path.read_text().splitlines():
        for match in _SECRET_ASSIGN.finditer(line):
            value = match.group(2)
            lowered = value.lower()
            if len(value) < 12:
                continue
            if any(marker in lowered for marker in _PLACEHOLDER_WORDS):
                continue
            if value.startswith(("${", "$(", "<", "your-", "sk-...", "xxxx")):
                continue
            if _HEXISH.match(value):
                pytest.fail(f"{path.name} assigns a hex secret: {line.strip()!r}")
            has_upper = any(char.isupper() for char in value)
            has_lower = any(char.islower() for char in value)
            has_digit = any(char.isdigit() for char in value)
            if has_upper and has_lower and has_digit:
                pytest.fail(f"{path.name} assigns a secret-looking value: {line.strip()!r}")
