"""PLAN 9.3 — user-set price overrides and the effective price sheet.

The operator sets per-model USD-in/out prices (per 1M tokens) from the
dashboard; those override the shipped sheet at pricing time. Deterministic:
tmp files only, no network.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from switchboard.price_overrides import (
    effective_sheet,
    load_overrides,
    resolve_overrides_path,
    save_overrides,
)
from switchboard.prices import Price


def test_missing_file_loads_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWITCHBOARD_PRICE_OVERRIDES", str(tmp_path / "none.json"))
    assert load_overrides() == {}


def test_save_then_load_roundtrip(tmp_path: Path) -> None:
    target = tmp_path / "price_overrides.json"
    saved = save_overrides(target, "vendor/Model-X", 1.5, 2.5)
    assert saved == {"vendor/Model-X": {"in": 1.5, "out": 2.5}}
    assert load_overrides(target) == saved
    raw = json.loads(target.read_text())
    assert raw["vendor/Model-X"] == {"in": 1.5, "out": 2.5}


def test_save_rejects_empty_model(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        save_overrides(tmp_path / "p.json", "  ", 1.0, 1.0)


def test_load_skips_malformed_rows(tmp_path: Path) -> None:
    target = tmp_path / "price_overrides.json"
    target.write_text(
        json.dumps(
            {
                "good/model": {"in": 0.5, "out": 1.0},
                "bad/model": {"in": "free", "out": 1.0},
                "not-a-row": "nope",
                "": {"in": 1.0, "out": 1.0},
            }
        )
    )
    assert load_overrides(target) == {"good/model": {"in": 0.5, "out": 1.0}}


def test_corrupt_file_loads_empty(tmp_path: Path) -> None:
    target = tmp_path / "price_overrides.json"
    target.write_text("{not json")
    assert load_overrides(target) == {}


def test_effective_sheet_merges_and_wins(tmp_path: Path) -> None:
    base = {"cheap-model": Price(0.10, 0.40, "published", "sheet")}
    target = tmp_path / "price_overrides.json"
    save_overrides(target, "cheap-model", 0.9, 3.2)
    sheet = effective_sheet(base, target)
    assert sheet["cheap-model"].usd_in == 0.9
    assert sheet["cheap-model"].usd_out == 3.2
    assert sheet["cheap-model"].source == "user"


def test_effective_sheet_vendor_prefix_lookup(tmp_path: Path) -> None:
    base: dict[str, Price] = {}
    target = tmp_path / "price_overrides.json"
    save_overrides(target, "acme/gpt-x", 0.25, 1.0)
    sheet = effective_sheet(base, target)
    assert sheet["gpt-x"].usd_in == 0.25
    assert sheet["acme/gpt-x"].usd_out == 1.0


def test_effective_sheet_ttl_rereads_after_save(tmp_path: Path) -> None:
    base: dict[str, Price] = {}
    target = tmp_path / "price_overrides.json"
    save_overrides(target, "m1", 1.0, 1.0)
    effective_sheet(base, target)  # warm the cache
    save_overrides(target, "m1", 2.0, 2.0)
    # A save invalidates the cache: the next call sees the fresh price.
    second = effective_sheet(base, target)
    assert second["m1"].usd_in == 2.0


def test_effective_sheet_without_overrides_equals_base(tmp_path: Path) -> None:
    base = {"m": Price(1.0, 2.0, "published", "sheet")}
    sheet = effective_sheet(base, tmp_path / "missing.json")
    assert sheet["m"].usd_in == 1.0
    assert sheet["m"].usd_out == 2.0


def test_resolve_overrides_path_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "custom.json"
    monkeypatch.setenv("SWITCHBOARD_PRICE_OVERRIDES", str(target))
    assert resolve_overrides_path() == target
