"""PLAN 1.1 — provider schema tests.

Table-driven, deterministic, no network: every case is an in-memory record or
a tmp_path YAML file. Keys come from an injected env mapping, never the real
environment.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from switchboard.providers import (
    CAPABILITY_CLASSES,
    COST_TIERS,
    KINDS,
    Model,
    Provider,
    ValidationError,
    load_providers,
    parse_providers,
    pool_context_window,
)

# A minimal valid record; each malformed case below mutates one thing.
VALID = {
    "name": "deepseek",
    "kind": "remote",
    "base_url": "https://api.deepseek.com/v1",
    "models": [
        {"name": "deepseek-v4-flash", "capabilities": ["text", "fast"]},
        {"name": "deepseek-v4-vision", "capabilities": ["text", "vision", "long"]},
    ],
    "cost_tier": "cheap",
    "key_env": "DEEPSEEK_API_KEY",
}

LOCAL = {
    "name": "ollama",
    "kind": "local",
    "base_url": "http://localhost:11434/v1",
    "models": [{"name": "qwen3-8b", "capabilities": ["text"]}],
    "cost_tier": "free",
}


def _one(record: object) -> list[Provider]:
    return parse_providers([record])


def test_valid_load_round_trips() -> None:
    (provider,) = _one(VALID)
    assert provider.name == "deepseek"
    assert provider.kind == "remote"
    assert provider.base_url == "https://api.deepseek.com/v1"
    assert provider.cost_tier == "cheap"
    assert provider.key_env == "DEEPSEEK_API_KEY"
    assert [model.name for model in provider.models] == [
        "deepseek-v4-flash",
        "deepseek-v4-vision",
    ]
    assert provider.models[0].capabilities == frozenset({"text", "fast"})
    assert provider.models[1].capabilities == frozenset({"text", "vision", "long"})
    assert provider.models[1].has("vision")
    assert not provider.models[1].has("fast")
    assert provider.model("deepseek-v4-flash") is provider.models[0]
    assert provider.model("absent") is None


def test_valid_load_from_yaml_file(tmp_path: Path) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(json.dumps({"providers": [VALID, LOCAL]}))
    providers = load_providers(path)
    assert [p.name for p in providers] == ["deepseek", "ollama"]
    assert providers[1].kind == "local"
    assert providers[1].key_env is None


def test_bare_list_and_empty_pool(tmp_path: Path) -> None:
    assert [p.name for p in parse_providers([VALID])] == ["deepseek"]
    assert parse_providers({"providers": []}) == []
    assert parse_providers([]) == []
    empty = tmp_path / "empty.yaml"
    empty.write_text("providers: []\n")
    assert load_providers(empty) == []


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        # missing required field
        (lambda r: r.pop("base_url"), "missing required field(s) ['base_url']"),
        (lambda r: r.pop("cost_tier"), "missing required field(s) ['cost_tier']"),
        (lambda r: r.pop("models"), "missing required field(s) ['models']"),
        (lambda r: r.pop("name"), "missing required field(s) ['name']"),
        (lambda r: r.pop("kind"), "missing required field(s) ['kind']"),
        # wrong types
        (lambda r: r.update(name=123), "'name' must be a non-empty string"),
        (lambda r: r.update(name="   "), "'name' must be a non-empty string"),
        (lambda r: r.update(kind=7), "'kind' must be a string"),
        (lambda r: r.update(kind="cloud"), "kind must be one of"),
        (lambda r: r.update(base_url=""), "'base_url' must be a non-empty string"),
        (lambda r: r.update(base_url=None), "'base_url' must be a non-empty string"),
        (lambda r: r.update(models="deepseek-v4-flash"), "'models' must be a list"),
        (lambda r: r.update(models=[]), "'models' must not be empty"),
        (lambda r: r.update(models=[{"name": "m"}, "not-a-mapping"]), "must be a mapping"),
        (lambda r: r.update(cost_tier=1), "'cost_tier' must be a string"),
        (lambda r: r.update(cost_tier="extortionate"), "cost_tier must be one of"),
        (lambda r: r.update(key_env=""), "'key_env' must be a non-empty env var name"),
        (lambda r: r.update(key_env=42), "'key_env' must be a non-empty env var name"),
        (lambda r: r.update(api_key=""), "'api_key' must be a non-empty string or null"),
        # unknown fields
        (lambda r: r.update(price=0.5), "unknown field(s) ['price']"),
        # model-entry problems
        (lambda r: r["models"].append({"capabilities": ["text"]}), "missing required field 'name'"),
        (lambda r: r["models"].append({"name": ""}), "'name' must be a non-empty string"),
        (
            lambda r: r["models"].append({"name": "m", "capabilities": []}),
            "'capabilities' must not be empty",
        ),
        (
            lambda r: r["models"].append({"name": "m", "capabilities": "text"}),
            "'capabilities' must be a list of classes",
        ),
        (
            lambda r: r["models"].append({"name": "m", "capabilities": [1]}),
            "capability entries must be strings",
        ),
        (
            lambda r: r["models"].append({"name": "m", "capabilities": ["telepathy"]}),
            "unknown capability class 'telepathy'",
        ),
        (
            lambda r: r["models"].append({"name": "m", "capabilities": ["text"], "ctx": 128}),
            "unknown model field(s) ['ctx']",
        ),
    ],
)
def test_malformed_record_raises_clean_error(mutate: object, fragment: str) -> None:
    record = copy.deepcopy(VALID)
    mutate(record)  # type: ignore[operator]
    with pytest.raises(ValidationError) as excinfo:
        _one(record)
    assert fragment in str(excinfo.value)


def test_duplicate_provider_name_is_rejected() -> None:
    with pytest.raises(ValidationError) as excinfo:
        parse_providers([VALID, copy.deepcopy(VALID)])
    message = str(excinfo.value)
    assert "duplicate provider name 'deepseek'" in message
    assert "first seen at providers[0]" in message


def test_all_problems_reported_at_once() -> None:
    with pytest.raises(ValidationError) as excinfo:
        parse_providers([{"name": "a"}, {"name": "b", "kind": "remote"}])
    message = str(excinfo.value)
    assert "providers[0]" in message
    assert "providers[1]" in message


@pytest.mark.parametrize(
    "raw",
    [
        "providers: {name: x}\n",  # mapping, not a list
        "just-a-string\n",  # scalar
        "providers:\n  - name: a\n    kind: remote\n    base_url: u\n    models: [{name: m}]\n"
        "    cost_tier: free\n    bogus: 1\n",  # top-level list entry w/ unknown field
    ],
)
def test_bad_top_level_shape_raises(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(raw)
    with pytest.raises(ValidationError):
        load_providers(path)


def test_unknown_top_level_field_is_rejected() -> None:
    with pytest.raises(ValidationError) as excinfo:
        parse_providers({"providers": [], "keys": {}})
    assert "unknown top-level field(s) ['keys']" in str(excinfo.value)


def test_invalid_yaml_raises_validation_error(tmp_path: Path) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text("providers: [{\n")
    with pytest.raises(ValidationError, match="invalid YAML"):
        load_providers(path)


def test_missing_file_propagates(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_providers(tmp_path / "absent.yaml")


def test_env_key_resolution_set_and_unset() -> None:
    (provider,) = _one(VALID)
    assert provider.resolve_key({"DEEPSEEK_API_KEY": "sk-from-env"}) == "sk-from-env"
    assert provider.resolve_key({}) is None  # unset fails closed
    assert provider.resolve_key({"DEEPSEEK_API_KEY": ""}) is None  # empty fails closed
    # unrelated variables are never consulted
    assert provider.resolve_key({"OTHER_KEY": "sk-nope"}) is None


def test_local_provider_without_key_env_resolves_none() -> None:
    (provider,) = _one(LOCAL)
    assert provider.key_env is None
    assert provider.resolve_key({"ANYTHING": "sk"}) is None


def test_no_secret_in_provider_attrs_or_repr() -> None:
    (provider,) = _one(VALID)
    key = provider.resolve_key({"DEEPSEEK_API_KEY": "sk-live-DO-NOT-LEAK"})
    assert key == "sk-live-DO-NOT-LEAK"
    # the resolved key is stored nowhere on the object
    for field in ("name", "kind", "base_url", "cost_tier", "key_env"):
        assert "sk-live" not in repr(getattr(provider, field))
    assert "sk-live" not in repr(provider)
    assert "sk-live" not in repr(provider.models)
    assert "sk-live" not in json.dumps(
        {
            "name": provider.name,
            "models": [
                {"name": m.name, "capabilities": sorted(m.capabilities)} for m in provider.models
            ],
        }
    )
    # `key_env` is a variable *name*, not a value
    assert provider.key_env == "DEEPSEEK_API_KEY"


EXEC = {
    "name": "cline",
    "kind": "exec",
    "command": ["cline", "-p", "{prompt}"],
    "models": [{"name": "cline-default", "capabilities": ["text"]}],
    "cost_tier": "free",
}


def test_exec_provider_round_trips() -> None:
    (provider,) = _one(EXEC)
    assert provider.kind == "exec"
    assert provider.base_url is None
    assert provider.command == ("cline", "-p", "{prompt}")
    assert provider.key_env is None


def test_exec_provider_requires_command() -> None:
    record = copy.deepcopy(EXEC)
    del record["command"]
    with pytest.raises(ValidationError, match=r"missing required field\(s\) \['command'\]"):
        _one(record)


def test_exec_provider_rejects_base_url_and_keys() -> None:
    with pytest.raises(ValidationError, match="not 'base_url'"):
        _one(dict(EXEC, base_url="http://127.0.0.1:1/v1"))
    with pytest.raises(ValidationError, match="do not use API keys"):
        _one(dict(EXEC, key_env="CLINE_KEY"))


def test_exec_provider_rejects_a_malformed_command() -> None:
    for bad in ("cline -p", [], [""], [1, "x"], ["cline", 1]):
        with pytest.raises(ValidationError, match="'command'"):
            _one(dict(EXEC, command=bad))


def test_exec_provider_allows_an_empty_flag_value() -> None:
    (provider,) = _one(dict(EXEC, command=["codebuddy", "-p", "--tools", "", "{prompt}"]))
    assert provider.command == ("codebuddy", "-p", "--tools", "", "{prompt}")


def test_http_provider_rejects_a_command() -> None:
    with pytest.raises(ValidationError, match="only valid for kind 'exec'"):
        _one(dict(VALID, command=["cline"]))


def test_fixed_vocabularies_are_small_and_closed() -> None:
    assert {"local", "remote", "exec"} == KINDS
    assert "vision" in CAPABILITY_CLASSES and "default" in CAPABILITY_CLASSES
    assert COST_TIERS[0] == "free"
    with pytest.raises(ValidationError):
        Model("m", frozenset({"anything-else"}))  # type: ignore[arg-type]


def test_model_and_provider_are_frozen() -> None:
    (provider,) = _one(VALID)
    with pytest.raises(AttributeError):
        provider.name = "other"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        provider.models[0].name = "other"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("name", "caps", "fragment"),
    [
        ("m", frozenset(), "must name at least one class"),
        ("", frozenset({"text"}), "name must be a non-empty string"),
        ("m", frozenset({"telepathy"}), "unknown capability class"),
        ("m", ["text"], "capabilities must be a frozenset of classes"),
    ],
)
def test_model_dataclass_validates_direct_construction(
    name: str, caps: object, fragment: str
) -> None:
    with pytest.raises(ValidationError, match=fragment):
        Model(name, caps)  # type: ignore[arg-type]


def test_model_capabilities_default_to_default_class() -> None:
    (provider,) = parse_providers(
        [
            {
                "name": "p",
                "kind": "local",
                "base_url": "http://host/v1",
                "models": [{"name": "m"}],
                "cost_tier": "free",
            }
        ]
    )
    assert provider.models[0].capabilities == frozenset({"default"})


def test_non_mapping_entries_are_rejected() -> None:
    with pytest.raises(ValidationError, match="provider entry must be a mapping"):
        parse_providers(["not-a-provider"])
    with pytest.raises(ValidationError, match="providers must be a list"):
        parse_providers("nope")


def test_provider_dataclass_validates_direct_construction() -> None:
    base = {
        "name": "p",
        "kind": "local",
        "base_url": "http://host/v1",
        "models": (Model("m"),),
        "cost_tier": "free",
    }
    with pytest.raises(ValidationError, match="name must be a non-empty string"):
        Provider(**{**base, "name": " "})
    with pytest.raises(ValidationError, match="base_url must be a non-empty string"):
        Provider(**{**base, "base_url": " "})
    with pytest.raises(ValidationError, match="models must be a non-empty list"):
        Provider(**{**base, "models": ()})
    with pytest.raises(ValidationError, match="models must contain Model entries"):
        Provider(**{**base, "models": ("m",)})  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="key_env must be a non-empty env var name"):
        Provider(**{**base, "key_env": " "})


def test_resolve_key_reads_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    (provider,) = _one(VALID)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-from-process-env")
    assert provider.resolve_key() == "sk-from-process-env"
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    assert provider.resolve_key() is None


def _ctx_pool(*windows: int | None) -> list[Provider]:
    models = tuple(
        Model(f"m{i}", frozenset({"text"}), context_window=window)
        for i, window in enumerate(windows)
    )
    return [
        Provider(
            name="p",
            kind="remote",
            base_url="https://p.example/v1",
            models=models,
            cost_tier="free",
        )
    ]


def test_pool_context_takes_largest_size_most_models_can_serve() -> None:
    # 512k is served by 3 of 5 declared models: most of the pool.
    info = pool_context_window(_ctx_pool(512_000, 512_000, 512_000, 128_000, 128_000))
    assert info == {"window": 512_000, "declared": 5, "models": 5}


def test_pool_context_even_split_does_not_inflate() -> None:
    # Exactly half can serve 4M: not "most", so step down to what all serve.
    info = pool_context_window(_ctx_pool(4_000_000, 4_000_000, 128_000, 128_000))
    assert info["window"] == 128_000


def test_pool_context_excludes_undeclared_from_the_vote() -> None:
    info = pool_context_window(_ctx_pool(1_000_000, None, None))
    assert info == {"window": 1_000_000, "declared": 1, "models": 3}


def test_pool_context_without_declarations_is_unbounded() -> None:
    assert pool_context_window(_ctx_pool(None, None)) == {
        "window": None,
        "declared": 0,
        "models": 2,
    }


def test_pool_context_skips_disabled_models() -> None:
    provider = _ctx_pool(4_000_000, 128_000)[0]
    enabled_model, disabled_model = provider.models
    provider = Provider(
        name=provider.name,
        kind=provider.kind,
        base_url=provider.base_url,
        models=(
            Model(enabled_model.name, enabled_model.capabilities, context_window=128_000),
            Model(
                disabled_model.name,
                disabled_model.capabilities,
                context_window=4_000_000,
                enabled=False,
            ),
        ),
        cost_tier="free",
    )
    info = pool_context_window([provider])
    assert info["window"] == 128_000
    assert info["declared"] == 1
