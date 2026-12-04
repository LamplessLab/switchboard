from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from switchboard.price_source import FxRate, load_fx_rate

TODAY = date(2026, 12, 4)


def _write(path: Path, text: str) -> Path:
    path.write_text(text)
    return path


def test_load_fx_rate_ok(tmp_path: Path) -> None:
    fx_path = _write(
        tmp_path / "fx.yaml",
        "usd_per_cny: 0.1449\nas_of: '2026-12-01'\nsource: https://open.er-api.com/v6/latest/CNY\n",
    )
    fx, reason = load_fx_rate(fx_path, today=TODAY)
    assert reason is None
    assert fx == FxRate(0.1449, date(2026, 12, 1), "https://open.er-api.com/v6/latest/CNY")


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        ("", "fx-missing"),
        ("usd_per_cny: null\nas_of: null\nsource: null\n", "fx-missing"),
        ("usd_per_cny: 0.14\nas_of: '2026-12-01'\n", "fx-missing"),
        ("usd_per_cny: 0\nas_of: '2026-12-01'\nsource: x\n", "positive number"),
        ("usd_per_cny: -1\nas_of: '2026-12-01'\nsource: x\n", "positive number"),
        ("usd_per_cny: nope\nas_of: '2026-12-01'\nsource: x\n", "positive number"),
        ("usd_per_cny: 0.14\nas_of: '2026-12-4'\nsource: x\n", "YYYY-MM-DD"),
        ("usd_per_cny: 0.14\nas_of: 'yesterday'\nsource: x\n", "YYYY-MM-DD"),
        ("usd_per_cny: 0.14\nas_of: '2026-12-01'\nsource: ''\n", "source required"),
    ],
)
def test_load_fx_rate_missing_or_invalid(tmp_path: Path, text: str, fragment: str) -> None:
    fx_path = _write(tmp_path / "fx.yaml", text)
    fx, reason = load_fx_rate(fx_path, today=TODAY)
    assert fx is None
    assert reason is not None
    assert fragment in reason


def test_load_fx_rate_missing_file(tmp_path: Path) -> None:
    fx, reason = load_fx_rate(tmp_path / "nope.yaml", today=TODAY)
    assert fx is None
    assert reason == "fx-missing: no fx.yaml"


def test_load_fx_rate_stale(tmp_path: Path) -> None:
    fx_path = _write(
        tmp_path / "fx.yaml",
        "usd_per_cny: 0.1449\nas_of: '2026-11-01'\nsource: https://example.test/fx\n",
    )
    fx, reason = load_fx_rate(fx_path, today=TODAY)
    assert fx is None
    assert reason is not None
    assert "fx-stale" in reason
    assert "33 days old" in reason


def test_load_fx_rate_future(tmp_path: Path) -> None:
    fx_path = _write(
        tmp_path / "fx.yaml",
        "usd_per_cny: 0.1449\nas_of: '2026-12-05'\nsource: https://example.test/fx\n",
    )
    fx, reason = load_fx_rate(fx_path, today=TODAY)
    assert fx is None
    assert reason is not None
    assert "fx-stale" in reason
    assert "future" in reason


def test_load_fx_rate_exactly_14_days_old_is_ok(tmp_path: Path) -> None:
    fx_path = _write(
        tmp_path / "fx.yaml",
        "usd_per_cny: 0.1449\nas_of: '2026-11-20'\nsource: https://example.test/fx\n",
    )
    fx, reason = load_fx_rate(fx_path, today=TODAY)
    assert reason is None
    assert fx is not None
    assert fx.as_of == date(2026, 11, 20)
