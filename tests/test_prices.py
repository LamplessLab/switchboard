from __future__ import annotations

import json
from pathlib import Path

import pytest

from switchboard.cli import main
from switchboard.prices import (
    DEFAULT_SHEET,
    Price,
    attach_prices,
    load_sheet,
    lookup,
    normalize,
    price_table,
)

SHEET = {
    "deepseek-v4-flash": Price(0.14, 0.28, "published", "sheet"),
    "deepseek-v4-pro": Price(0.55, 2.19, "published", "sheet"),
    "claude-fable-5": Price(3.00, 15.00, "published", "sheet"),
}


@pytest.mark.parametrize(
    ("model", "want"),
    [
        ("deepseek-v4-flash", (0.14, 0.28, "published")),
        ("deepseek/DeepSeek-V4-Flash", (0.14, 0.28, "published")),  # vendor prefix
        ("deepseek-v4-flash-202605", (0.14, 0.28, "published")),  # dated variant
        ("deepseek-v4-pro", (0.55, 2.19, "published")),  # exact beats prefix flash
        ("claude-fable-5", (3.00, 15.00, "published")),
        ("amazon/ergo-1.0:free", (0.0, 0.0, "published")),  # free tier is exact
        ("mystery-flash-model", (0.15, 0.45, "estimated")),  # flash tier
        ("mystery-opus-model", (2.50, 10.00, "estimated")),  # premium tier
        ("mystery-model", (1.00, 3.00, "estimated")),  # mid default, fail closed
    ],
)
def test_lookup_table(model: str, want: tuple[float, float, str]) -> None:
    got = lookup(model, SHEET)
    assert (got.usd_in, got.usd_out, got.source) == want


def test_normalize_strips_vendor_and_date() -> None:
    assert normalize("moonshotai/Kimi-K3.1-Pro-202605") == "kimi-k3.1-pro"
    assert normalize("mercury-3") == "mercury-3"


def test_attach_prices_never_mutates_and_prices_every_record() -> None:
    records = [
        {"provider": "a", "model": "deepseek-v4-flash", "alive": True},
        {"provider": "b", "model": "nope-9000", "alive": False},
        {"provider": "c", "alive": True},  # no model at all
    ]
    priced = attach_prices(records, SHEET)
    assert "price_in_per_mtok" not in records[0]
    assert priced[0]["price_in_per_mtok"] == 0.14
    assert priced[0]["price_source"] == "published"
    assert priced[1]["price_source"] == "estimated"
    assert priced[2]["price_in_per_mtok"] > 0  # unpriced model is never free
    assert all("price_basis" in r for r in priced)


def test_default_sheet_is_loadable_and_covers_the_pool() -> None:
    sheet = load_sheet(DEFAULT_SHEET)
    assert sheet["deepseek-v4-flash"].usd_in == 0.14
    for model in ("nvidia/nemotron-3.5-bolt-e4b", "mercury-3", "mercury-3-202607"):
        assert lookup(model, sheet).source == "published"


def test_price_table_one_line_each() -> None:
    lines = price_table(attach_prices([{"provider": "p", "model": "m"}], SHEET))
    assert len(lines) == 1
    assert "1.00" in lines[0]


def test_cli_prices_rewrites_probe_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    probe = tmp_path / "probe.json"
    probe.write_text(
        json.dumps([{"provider": "p", "model": "claude-fable-5", "alive": True, "latency_ms": 1.0}])
    )
    assert main(["prices", "--probe", str(probe), "--sheet", str(DEFAULT_SHEET)]) == 0
    out = capsys.readouterr().out
    assert "1 priced (0 estimated)" in out
    assert json.loads(probe.read_text())[0]["price_out_per_mtok"] == 15.0


def test_cli_prices_missing_probe_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["prices", "--probe", str(tmp_path / "absent.json")]) == 2
    assert "run `lampd probe` first" in capsys.readouterr().err
