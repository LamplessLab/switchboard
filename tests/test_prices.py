from __future__ import annotations

import json
from datetime import date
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
    unverified_rows,
)

TODAY = date(2026, 12, 4)
SHEET = {
    "deepseek-v4-flash": Price(0.14, 0.28, "published", "https://example/pricing", "2026-12-04"),
    "deepseek-v4-pro": Price(0.55, 2.19, "published", "https://example/pricing", "2026-12-04"),
    "claude-fable-5": Price(3.00, 15.00, "published", "https://example/pricing", "2026-12-04"),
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
    assert priced[0]["price_verified"] == "2026-12-04"
    assert priced[1]["price_source"] == "estimated"
    assert priced[2]["price_in_per_mtok"] > 0  # unpriced model is never free
    assert all("price_basis" in r for r in priced)


@pytest.mark.parametrize(
    ("row", "want_source", "basis_fragment"),
    [
        (
            {"in": 0.1, "out": 0.2, "source": "https://x/pricing", "verified": "2026-12-04"},
            "published",
            "https://x/pricing",
        ),
        (
            {"in": 0.1, "out": 0.2, "source": "https://x/pricing"},
            "estimated",
            "sheet row unverified",
        ),
        (
            {"in": 0.1, "out": 0.2, "source": "https://x/pricing", "verified": "2026-12-4"},
            "estimated",
            "bad verified date",
        ),
        (
            {"in": 0.1, "out": 0.2, "source": "https://x/pricing", "verified": "not-a-date"},
            "estimated",
            "bad verified date",
        ),
        (
            {"in": 0.1, "out": 0.2, "source": "https://x/pricing", "verified": "2026-12-05"},
            "estimated",
            "future verified date",
        ),
    ],
)
def test_load_sheet_verification_status(
    tmp_path: Path, row: dict[str, object], want_source: str, basis_fragment: str
) -> None:
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n  demo-model: " + json.dumps(row) + "\n",
    )
    sheet = load_sheet(sheet_path, today=TODAY)
    price = sheet["demo-model"]
    assert price.source == want_source
    assert basis_fragment in price.basis
    if want_source == "published":
        assert price.verified == "2026-12-04"
    else:
        assert price.verified is None


def test_load_sheet_future_date_never_upconverts(tmp_path: Path) -> None:
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n  m: {in: 1.0, out: 2.0, source: https://x, verified: '2099-01-01'}\n"
    )
    price = load_sheet(sheet_path, today=TODAY)["m"]
    assert price.source == "estimated"
    assert "future verified date" in price.basis


def test_default_sheet_rows_are_not_silently_published() -> None:
    sheet = load_sheet(DEFAULT_SHEET, today=TODAY)
    assert sheet
    for model, price in sheet.items():
        assert price.source in {"published", "estimated"}, model
        if price.source == "published":
            assert price.verified is not None
        else:
            assert any(token in price.basis for token in ("verified", "unverified", "date"))


def test_unknown_models_still_fail_closed() -> None:
    sheet = load_sheet(DEFAULT_SHEET, today=TODAY)
    for model in ("totally-unknown-model", "vendor/unknown-thing", ""):
        price = lookup(model, sheet)
        assert price.source == "estimated"
        assert price.usd_in > 0


def test_price_table_one_line_each() -> None:
    lines = price_table(attach_prices([{"provider": "p", "model": "m"}], SHEET))
    assert len(lines) == 1
    assert "1.00" in lines[0]
    assert "estimated" in lines[0]


def test_unverified_rows_reports_estimated_sheet_entries(tmp_path: Path) -> None:
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n"
        "  ok: {in: 1, out: 2, source: https://x, verified: '2026-12-04'}\n"
        "  bad: {in: 1, out: 2, source: https://x}\n"
    )
    sheet = load_sheet(sheet_path, today=TODAY)
    assert unverified_rows(sheet) == ["bad"]


def test_cli_prices_rewrites_probe_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    probe = tmp_path / "probe.json"
    probe.write_text(
        json.dumps([{"provider": "p", "model": "claude-fable-5", "alive": True, "latency_ms": 1.0}])
    )
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n"
        "  claude-fable-5: {in: 3.00, out: 15.00, source: https://anthropic.com/pricing, "
        "verified: '2026-12-04'}\n"
    )
    assert main(["prices", "--probe", str(probe), "--sheet", str(sheet_path)]) == 0
    out = capsys.readouterr().out
    assert "1 priced (0 estimated)" in out
    written = json.loads(probe.read_text())[0]
    assert written["price_out_per_mtok"] == 15.0
    assert written["price_source"] == "published"


def test_cli_prices_missing_probe_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["prices", "--probe", str(tmp_path / "absent.json")]) == 2
    assert "run `switchboard probe` first" in capsys.readouterr().err


def test_cli_prices_audit_reports_unverified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    probe = tmp_path / "probe.json"
    probe.write_text(json.dumps([{"provider": "p", "model": "m", "alive": True}]))
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n"
        "  ok: {in: 1, out: 2, source: https://x, verified: '2026-12-04'}\n"
        "  bad: {in: 1, out: 2, source: https://x}\n"
    )
    assert main(["prices", "--probe", str(probe), "--sheet", str(sheet_path), "--audit"]) == 0
    out = capsys.readouterr().out
    assert "unverified sheet rows: 1" in out
    assert "bad" in out
    assert "sheet row unverified" in out
