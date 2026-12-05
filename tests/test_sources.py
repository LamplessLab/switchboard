"""PLAN 7.1 — Hermes pool import tests.

Table-driven, deterministic, offline: every case feeds an in-memory config
mapping and an injected env mapping to ``build_pool``. No test reads
``~/.hermes/config.yaml``, no test touches ``os.environ``, no test opens a
socket, no test sleeps. The comparison harness is exercised purely through
injected transports.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sources.hermes_pool import (
    COST_TIERS,
    Comparison,
    HermesPoolError,
    Pool,
    SkippedProvider,
    build_pool,
    compare,
    export_pool,
    load_hermes_config,
    redact,
)
from switchboard.providers import Provider

# --- fixtures: Hermes-shaped config mappings --------------------------------

# A complete, valid entry. ``key_env`` names an env var the test injects.
SILICONFLOW: dict[str, Any] = {
    "api": "https://api.siliconflow.cn/v1",
    "key_env": "SILICONFLOW_API_KEY",
    "default_model": "deepseek-ai/DeepSeek-V3",
    "discover_models": False,
    "models": ["deepseek-ai/DeepSeek-V4.1-Flash", "XingChenAGI/Xing4.1-Preview"],
}

# A local entry with an inline key; no key_env.
CMDC_LOCAL: dict[str, Any] = {
    "api": "http://127.0.0.1:8787/v1",
    "api_key": "local-inline-key",
    "default_model": "deepseek/deepseek-v4-flash",
    "discover_models": True,
    "models": ["deepseek/deepseek-v4-flash", "moonshotai/Kimi-K3.1-Pro"],
}

# An entry whose key_env is not present in the injected env: unresolvable.
REFLECTION: dict[str, Any] = {
    "api": "https://api.reflection.ai/openai/v1",
    "key_env": "REFLECTION_API_KEY",
    "default_model": "Beam-1.0-501B-A23B",
}

# The full injected env: only SILICONFLOW_API_KEY resolves.
ENV: dict[str, str] = {"SILICONFLOW_API_KEY": "sk-siliconflow-test"}


def _config(*entries: tuple[str, Any]) -> dict[str, Any]:
    return {"providers": dict(entries)}


# --- conversion: the happy path ---------------------------------------------


def test_build_pool_converts_valid_entries() -> None:
    pool = build_pool(_config(("siliconflow", SILICONFLOW), ("cmdc-local", CMDC_LOCAL)), ENV)
    assert isinstance(pool, Pool)
    assert [p.name for p in pool.providers] == ["siliconflow", "cmdc-local"]
    assert pool.skipped == ()
    siliconflow = pool.providers[0]
    assert siliconflow.kind == "remote"
    assert siliconflow.base_url == "https://api.siliconflow.cn/v1"
    assert siliconflow.key_env == "SILICONFLOW_API_KEY"
    assert siliconflow.cost_tier == "mid"  # no declared tier -> fail-closed default
    assert [m.name for m in siliconflow.models] == [
        "deepseek-ai/DeepSeek-V3",  # default_model leads
        "deepseek-ai/DeepSeek-V4.1-Flash",
        "XingChenAGI/Xing4.1-Preview",
    ]
    assert all(m.capabilities == frozenset({"default"}) for m in siliconflow.models)


def test_local_entry_is_detected_and_free() -> None:
    pool = build_pool(_config(("cmdc-local", CMDC_LOCAL)), ENV)
    (local,) = pool.providers
    assert local.kind == "local"
    assert local.cost_tier == "free"
    assert local.key_env is None
    # the inline key resolved, so the provider is usable...
    assert local.resolve_key(ENV) == "local-inline-key"
    # ...but it is repr=False on the record, so it cannot leak
    assert "local-inline-key" not in repr(local)


def test_pool_order_is_preserved() -> None:
    entries = [
        ("zeta", {"api": "https://z/v1", "key_env": "SILICONFLOW_API_KEY", "default_model": "m"}),
        ("alpha", {"api": "https://a/v1", "key_env": "SILICONFLOW_API_KEY", "default_model": "m"}),
        ("mu", {"api": "https://m/v1", "key_env": "SILICONFLOW_API_KEY", "default_model": "m"}),
    ]
    pool = build_pool(_config(*entries), ENV)
    assert [p.name for p in pool.providers] == ["zeta", "alpha", "mu"]


def test_limit_caps_entries_considered() -> None:
    entries = [
        ("one", {"api": "https://1/v1", "key_env": "SILICONFLOW_API_KEY", "default_model": "m"}),
        ("two", {"api": "https://2/v1", "key_env": "SILICONFLOW_API_KEY", "default_model": "m"}),
    ]
    pool = build_pool(_config(*entries), ENV, limit=1)
    assert [p.name for p in pool.providers] == ["one"]


@pytest.mark.parametrize("bad_limit", [-1, 1.5, "1", True])
def test_bad_limit_is_rejected(bad_limit: object) -> None:
    with pytest.raises(HermesPoolError, match="limit must be a non-negative int"):
        build_pool(_config(), ENV, limit=bad_limit)  # type: ignore[arg-type]


# --- conversion: skip with a reason, never crash ----------------------------


def test_missing_key_skips_provider_with_reason() -> None:
    pool = build_pool(_config(("reflection", REFLECTION)), ENV)
    assert pool.providers == ()
    (skipped,) = pool.skipped
    assert skipped.name == "reflection"
    assert "no API key resolved" in skipped.reason
    assert "REFLECTION_API_KEY" in skipped.reason


def test_empty_env_var_skips_provider() -> None:
    pool = build_pool(_config(("siliconflow", SILICONFLOW)), {"SILICONFLOW_API_KEY": "   "})
    assert pool.providers == ()
    assert "no API key resolved" in pool.skipped[0].reason


def test_one_bad_entry_does_not_drop_the_good_ones() -> None:
    pool = build_pool(
        _config(
            ("siliconflow", SILICONFLOW),
            ("broken", {"api": "https://b/v1", "default_model": "m"}),  # no key at all
            ("cmdc-local", CMDC_LOCAL),
        ),
        ENV,
    )
    assert [p.name for p in pool.providers] == ["siliconflow", "cmdc-local"]
    assert [s.name for s in pool.skipped] == ["broken"]


@pytest.mark.parametrize(
    ("entry", "fragment"),
    [
        ({"key_env": "SILICONFLOW_API_KEY", "default_model": "m"}, "'api' must be a non-empty"),
        ({"api": "   ", "key_env": "SILICONFLOW_API_KEY", "default_model": "m"}, "'api' must be"),
        ({"api": "https://x/v1", "key_env": "SILICONFLOW_API_KEY"}, "no model names"),
        (
            {
                "api": "https://x/v1",
                "key_env": "SILICONFLOW_API_KEY",
                "default_model": "   ",
                "models": [],
            },
            "no model names",
        ),
        (
            {"api": "https://x/v1", "key_env": 7, "default_model": "m"},
            "'key_env' must be a non-empty env var name",
        ),
        (
            {
                "api": "https://x/v1",
                "key_env": "SILICONFLOW_API_KEY",
                "api_key": "",
                "default_model": "m",
            },
            "'api_key' must be a non-empty string",
        ),
        (
            {
                "api": "https://x/v1",
                "key_env": "SILICONFLOW_API_KEY",
                "default_model": "m",
                "bogus": 1,
            },
            "unknown field(s) ['bogus']",
        ),
        (
            {
                "api": "https://x/v1",
                "key_env": "SILICONFLOW_API_KEY",
                "default_model": "m",
                "capabilities": {"m": ["telepathy"]},
            },
            "unknown capability class",
        ),
        (
            {
                "api": "https://x/v1",
                "key_env": "SILICONFLOW_API_KEY",
                "default_model": "m",
                "kind": "cloud",
            },
            "'kind' must be 'local' or 'remote'",
        ),
    ],
)
def test_malformed_entries_are_skipped_with_reason(entry: dict[str, Any], fragment: str) -> None:
    pool = build_pool(_config(("p", entry)), ENV)
    assert pool.providers == ()
    (skipped,) = pool.skipped
    assert skipped.name == "p"
    assert fragment in skipped.reason


def test_non_mapping_entry_is_skipped() -> None:
    pool = build_pool(_config(("p", "not-a-mapping")), ENV)  # type: ignore[arg-type]
    assert pool.providers == ()
    assert "entry must be a mapping" in pool.skipped[0].reason


def test_inline_capabilities_are_honoured() -> None:
    entry = {
        "api": "https://x/v1",
        "key_env": "SILICONFLOW_API_KEY",
        "default_model": "m",
        "capabilities": {"m": ["text", "vision"]},
    }
    (provider,) = build_pool(_config(("p", entry)), ENV).providers
    assert provider.models[0].capabilities == frozenset({"text", "vision"})


def test_declared_cost_tier_is_kept() -> None:
    entry = {**SILICONFLOW, "cost_tier": "cheap"}
    (provider,) = build_pool(_config(("p", entry)), ENV).providers
    assert provider.cost_tier == "cheap"


# --- top-level shape handling ----------------------------------------------


def test_empty_and_missing_providers_yield_empty_pool() -> None:
    assert build_pool({}, ENV) == Pool(providers=(), skipped=())
    assert build_pool({"providers": {}}, ENV).providers == ()
    assert build_pool({"providers": []}, ENV).providers == ()


def test_switchboard_list_shape_is_accepted() -> None:
    raw = {
        "providers": [
            {
                "name": "p",
                "api": "https://x/v1",
                "key_env": "SILICONFLOW_API_KEY",
                "default_model": "m",
            }
        ]
    }
    pool = build_pool(raw, ENV)
    assert [p.name for p in pool.providers] == ["p"]


@pytest.mark.parametrize("bad", ["nope", 7, ["a"]])
def test_bad_top_level_shape_raises(bad: object) -> None:
    with pytest.raises(HermesPoolError):
        build_pool(bad, ENV)  # type: ignore[arg-type]


def test_bad_providers_type_raises() -> None:
    with pytest.raises(HermesPoolError, match="'providers' must be a mapping or a list"):
        build_pool({"providers": "nope"}, ENV)


# --- file loading (the one path-touching function) --------------------------


def test_load_hermes_config_reads_mapping(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "providers:\n  p:\n    api: https://x/v1\n    key_env: K\n    default_model: m\n"
    )
    cfg = load_hermes_config(path)
    pool = build_pool(cfg, {"K": "sk-test"})
    assert [p.name for p in pool.providers] == ["p"]


def test_load_hermes_config_rejects_non_mapping(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("- just\n- a\n- list\n")
    with pytest.raises(HermesPoolError, match="config must be a mapping"):
        load_hermes_config(path)


def test_load_hermes_config_invalid_yaml(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("providers: [{\n")
    with pytest.raises(HermesPoolError, match="invalid YAML"):
        load_hermes_config(path)


def test_load_hermes_config_missing_file(tmp_path: Path) -> None:
    with pytest.raises(HermesPoolError, match="cannot read Hermes config"):
        load_hermes_config(tmp_path / "absent.yaml")


# --- export shape -----------------------------------------------------------


def test_export_shape_matches_provider_schema() -> None:
    pool = build_pool(_config(("siliconflow", SILICONFLOW)), ENV)
    (exported,) = export_pool(pool.providers)
    assert set(exported) == {"name", "kind", "base_url", "cost_tier", "key_env", "models"}
    assert exported["name"] == "siliconflow"
    assert exported["key_env"] == "SILICONFLOW_API_KEY"
    assert exported["models"][0] == {"name": "deepseek-ai/DeepSeek-V3", "capabilities": ["default"]}


def test_export_never_carries_a_resolved_key() -> None:
    pool = build_pool(_config(("siliconflow", SILICONFLOW), ("cmdc-local", CMDC_LOCAL)), ENV)
    exported = export_pool(pool.providers)
    blob = json.dumps(exported)
    assert "sk-siliconflow-test" not in blob
    assert "local-inline-key" not in blob
    # key_env is a variable NAME, not a value
    assert "SILICONFLOW_API_KEY" in blob


def test_exported_entries_are_provider_records() -> None:
    pool = build_pool(_config(("siliconflow", SILICONFLOW)), ENV)
    assert all(isinstance(p, Provider) for p in pool.providers)


# --- redaction --------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://api.x.com/v1", "https://api.x.com/v1"),
        ("https://user:pass@api.x.com/v1", "https://api.x.com/v1"),
        ("https://user:pass@api.x.com:8443/v1?token=abc#frag", "https://api.x.com:8443/v1"),
        ("http://localhost:11434/v1", "http://localhost:11434/v1"),
    ],
)
def test_redact_strips_credentials(raw: str, expected: str) -> None:
    assert redact(raw) == expected


def test_export_redacts_url_credentials() -> None:
    entry = {
        "api": "https://user:secret@api.x.com/v1",
        "key_env": "SILICONFLOW_API_KEY",
        "default_model": "m",
    }
    (provider,) = build_pool(_config(("p", entry)), ENV).providers
    (exported,) = export_pool([provider])
    assert exported["base_url"] == "https://api.x.com/v1"
    assert "secret" not in json.dumps(exported)


# --- no secret leaks --------------------------------------------------------


def test_no_secret_in_provider_reprs_or_exports() -> None:
    pool = build_pool(_config(("siliconflow", SILICONFLOW), ("cmdc-local", CMDC_LOCAL)), ENV)
    for provider in pool.providers:
        assert "sk-siliconflow-test" not in repr(provider)
        assert "local-inline-key" not in repr(provider)
        assert "sk-siliconflow-test" not in repr(provider.models)
    assert "sk-siliconflow-test" not in repr(pool)
    assert "local-inline-key" not in repr(pool)
    # skip reasons are built from names, never values
    assert "sk-" not in repr(pool.skipped)


def test_skip_reason_never_contains_key_material() -> None:
    entry = {"api": "https://x/v1", "api_key": "sk-live-DO-NOT-LEAK", "default_model": "m"}
    pool = build_pool(_config(("p", {**entry, "api_key": ""})), ENV)
    assert "sk-live" not in pool.skipped[0].reason


# --- deterministic offline comparison harness ------------------------------


def test_compare_reports_equal_for_identical_transports() -> None:
    prompts = ["hello", "write a poem", "2+2"]
    routed = lambda prompt: f"routed:{prompt}"  # noqa: E731
    direct = lambda prompt: f"routed:{prompt}"  # noqa: E731
    result = compare(prompts, routed, direct)
    assert all(row.equal for row in result)
    assert [row.prompt for row in result] == prompts


def test_compare_reports_difference() -> None:
    result = compare(["p"], lambda p: "hub", lambda p: "direct")
    (row,) = result
    assert isinstance(row, Comparison)
    assert row.routed == "hub"
    assert row.direct == "direct"
    assert not row.equal


def test_compare_is_pure_and_ordered() -> None:
    calls: list[str] = []

    def routed(prompt: str) -> str:
        calls.append(f"r:{prompt}")
        return prompt.upper()

    def direct(prompt: str) -> str:
        calls.append(f"d:{prompt}")
        return prompt.upper()

    first = compare(["a", "b"], routed, direct)
    second = compare(["a", "b"], routed, direct)
    assert first == second  # same inputs -> same tuple
    assert calls == ["r:a", "d:a", "r:b", "d:b", "r:a", "d:a", "r:b", "d:b"]


def test_compare_empty_prompts_yield_empty_tuple() -> None:
    assert compare([], lambda p: p, lambda p: p) == ()


def test_compare_uses_injected_transports_only() -> None:
    # A transport that would touch the network is never called here; the
    # injected one is a plain function, so no socket is involved.
    result = compare(["x"], lambda p: "ok", lambda p: "ok")
    assert result[0].equal


# --- vocabulary parity with the Provider record -----------------------------


def test_cost_tiers_match_provider_vocabulary() -> None:
    from switchboard.providers import COST_TIERS as PROVIDER_COST_TIERS

    assert COST_TIERS == PROVIDER_COST_TIERS


def test_skipped_provider_is_a_plain_record() -> None:
    skipped = SkippedProvider(name="p", reason="why")
    assert skipped.name == "p"
    assert skipped.reason == "why"
