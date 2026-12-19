from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from switchboard.cli import main
from switchboard.price_source import (
    FxRate,
    ModelTarget,
    ProviderPage,
    fetch_pages,
    parse_price_quote,
    parse_prices,
    rewrite_verified,
    verify_rows,
)

TODAY = date(2026, 12, 4)
PAGE_URL = "https://example.test/pricing"
DEMO_TARGET = ModelTarget("demo-model", ("Demo Model",))
DEMO_PAGE = ProviderPage("demo", (PAGE_URL,), (DEMO_TARGET,))
PAGE_TEXT = "Demo Model\nInput $1.00 per 1M tokens\nOutput $2.00 per 1M tokens\n"
ROW = {"in": 1.0, "out": 2.0, "source": PAGE_URL, "verified": None}


@pytest.mark.parametrize(
    ("raw", "target", "known", "want"),
    [
        (PAGE_TEXT, DEMO_TARGET, (), (1.0, 2.0)),
        ("Demo Model\nInput $0.14 / 1M\nOutput $0.28 / 1M\n", DEMO_TARGET, (), (0.14, 0.28)),
        (PAGE_TEXT, ModelTarget("absent", ("Absent Model",)), (), None),
        ("Demo Model\nInput $1.00 per 1M tokens\n", DEMO_TARGET, (), None),  # no output
        (PAGE_TEXT, DEMO_TARGET, ("Other Model",), (1.0, 2.0)),  # known name never appears
    ],
)
def test_parse_match_no_match_and_neighbours(
    raw: str,
    target: ModelTarget,
    known: tuple[str, ...],
    want: tuple[float, float] | None,
) -> None:
    assert parse_prices(raw, target, known=known) == want


def test_parse_per_token_variant_is_scaled_to_per_million() -> None:
    raw = "Demo Model\nInput $0.00000014 per token\nOutput $0.00000028 per token\n"
    assert parse_prices(raw, DEMO_TARGET) == (0.14, 0.28)


def test_parse_per_thousand_variant_is_scaled_to_per_million() -> None:
    raw = "Demo Model\nInput $0.00014 per 1K tokens\nOutput $0.00028 per 1K tokens\n"
    assert parse_prices(raw, DEMO_TARGET) == (0.14, 0.28)


def test_parse_ambiguous_page_is_none() -> None:
    raw = "Demo Model\nInput $1.00 per 1M tokens\nInput $1.50 per 1M tokens\nOutput $2.00\n"
    assert parse_prices(raw, DEMO_TARGET) is None


def test_parse_non_usd_page_is_none() -> None:
    raw = "Demo Model\nInput ¥1.00\nOutput ¥2.00\n"
    assert parse_prices(raw, DEMO_TARGET) is None


def test_parse_model_without_price_labels_is_none() -> None:
    assert parse_prices("Demo Model\nAsk us for a quote.\n", DEMO_TARGET) is None


def test_parse_longest_model_name_wins() -> None:
    raw = (
        "GPT-5 mini\nInput $0.25 per 1M tokens\nOutput $2.00 per 1M tokens\n\n"
        "GPT-5\nInput $1.25 per 1M tokens\nOutput $10.00 per 1M tokens\n"
    )
    known = ("GPT-5 mini", "GPT-5")
    assert parse_prices(raw, ModelTarget("gpt-5", ("GPT-5",)), known=known) == (1.25, 10.0)
    assert parse_prices(raw, ModelTarget("gpt-5-mini", ("GPT-5 mini",)), known=known) == (
        0.25,
        2.0,
    )


def test_verify_confirms_only_matching_rows() -> None:
    sheet = {"demo-model": dict(ROW)}
    result = verify_rows(sheet, {PAGE_URL: PAGE_TEXT}, TODAY, pages=(DEMO_PAGE,))
    assert result.unconfirmed == ()
    assert result.rows["demo-model"]["verified"] == "2026-12-04"
    assert result.rows["demo-model"]["in"] == 1.0  # price is never rewritten
    assert sheet["demo-model"]["verified"] is None  # input not mutated


def test_verify_never_trusts_a_failed_fetch() -> None:
    stale = {**ROW, "verified": "2026-01-01"}
    result = verify_rows({"demo-model": stale}, {PAGE_URL: None}, TODAY, pages=(DEMO_PAGE,))
    assert result.unconfirmed == ("demo-model",)
    assert result.rows["demo-model"]["verified"] is None
    assert "could not be fetched" in result.reasons["demo-model"]


def test_verify_price_mismatch_stays_estimated() -> None:
    sheet = {"demo-model": {**ROW, "in": 0.30, "out": 2.50}}
    result = verify_rows(sheet, {PAGE_URL: PAGE_TEXT}, TODAY, pages=(DEMO_PAGE,))
    assert result.unconfirmed == ("demo-model",)
    assert result.rows["demo-model"]["verified"] is None
    assert "differs from sheet" in result.reasons["demo-model"]


def test_row_without_prices_is_unconfirmed() -> None:
    result = verify_rows(
        {"demo-model": {"source": PAGE_URL}}, {PAGE_URL: PAGE_TEXT}, TODAY, pages=(DEMO_PAGE,)
    )
    assert result.unconfirmed == ("demo-model",)
    assert "differs from sheet" in result.reasons["demo-model"]


def test_unknown_model_propagates_to_unconfirmed() -> None:
    result = verify_rows({"mystery": dict(ROW)}, {PAGE_URL: PAGE_TEXT}, TODAY, pages=(DEMO_PAGE,))
    assert result.unconfirmed == ("mystery",)
    assert "unparseable" in result.reasons["mystery"]


def test_page_without_the_model_is_unconfirmed() -> None:
    result = verify_rows(
        {"demo-model": dict(ROW)},
        {PAGE_URL: "Some Other Model\nInput $1\nOutput $2\n"},
        TODAY,
        pages=(DEMO_PAGE,),
    )
    assert result.unconfirmed == ("demo-model",)
    assert "unparseable" in result.reasons["demo-model"]


def test_verify_rejects_a_future_verified_date() -> None:
    future = date.today() + timedelta(days=365)
    result = verify_rows(
        {"demo-model": dict(ROW)}, {PAGE_URL: PAGE_TEXT}, future, pages=(DEMO_PAGE,)
    )
    assert result.unconfirmed == ("demo-model",)
    assert result.rows["demo-model"]["verified"] is None
    assert result.rows["demo-model"]["verified"] != future.isoformat()
    assert "future verified date" in result.reasons["demo-model"]


def test_fetch_pages_fetches_each_url_once() -> None:
    calls: list[str] = []

    def fake(url: str) -> str | None:
        calls.append(url)
        return None

    page = ProviderPage("p", ("https://a.test", "https://b.test"), (DEMO_TARGET,))
    fetched = fetch_pages(fake, pages=(page, page))
    assert calls == ["https://a.test", "https://b.test"]
    assert set(fetched) == {"https://a.test", "https://b.test"}


def test_rewrite_verified_changes_only_the_field() -> None:
    text = (
        "# keep this comment\n"
        "version: 1\n"
        "models:\n"
        "  demo-model: {in: 1.0, out: 2.0, source: https://example.test/pricing, "
        "verified: null}\n"
        "  other-model: {in: 3.0, out: 4.0, source: https://x, verified: '2026-01-01'}\n"
    )
    updated = rewrite_verified(text, {"demo-model": "2026-12-04", "other-model": None})
    assert "# keep this comment" in updated
    assert "demo-model: {in: 1.0, out: 2.0" in updated
    assert "demo-model" in updated and "verified: '2026-12-04'" in updated
    assert "other-model: {in: 3.0, out: 4.0" in updated
    assert "verified: null" in updated
    assert "'2026-01-01'" not in updated
    assert updated != text


def test_rewrite_verified_inserts_a_missing_field() -> None:
    text = "models:\n  demo-model: {in: 1.0, out: 2.0}\n"
    assert "verified: '2026-12-04'" in rewrite_verified(text, {"demo-model": "2026-12-04"})


def test_cli_source_dry_run_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n"
        "  deepseek-v4-flash: {in: 0.14, out: 0.28, "
        "source: https://siliconflow.cn/pricing, verified: null}\n"
        "  mystery-model: {in: 1.0, out: 3.0, source: https://x/pricing, verified: null}\n"
    )
    before = sheet_path.read_text()

    def fake(url: str) -> str | None:
        if url == "https://siliconflow.cn/pricing":
            return "DeepSeek-V4-Flash\nInput $0.14 per 1M tokens\nOutput $0.28 per 1M tokens\n"
        return "nothing priced here"

    code = main(["prices", "--sheet", str(sheet_path), "--source", "--dry-run"], fetch=fake)
    assert code == 0
    assert sheet_path.read_text() == before
    out = capsys.readouterr().out
    assert "dry run: 1 would be stamped, 1 unconfirmed" in out
    assert date.today().isoformat() in out


def test_cli_source_stamps_only_confirmed_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n"
        "  deepseek-v4-flash: {in: 0.14, out: 0.28, "
        "source: https://siliconflow.cn/pricing, verified: null}\n"
        "  mystery-model: {in: 1.0, out: 3.0, source: https://x/pricing, verified: null}\n"
    )

    def fake(url: str) -> str | None:
        if url == "https://siliconflow.cn/pricing":
            return "DeepSeek-V4-Flash\nInput $0.14 per 1M tokens\nOutput $0.28 per 1M tokens\n"
        return "nothing priced here"

    assert main(["prices", "--sheet", str(sheet_path), "--source"], fetch=fake) == 0
    written = sheet_path.read_text()
    assert f"verified: '{date.today().isoformat()}'" in written
    assert (
        "mystery-model: {in: 1.0, out: 3.0, source: https://x/pricing, verified: null}" in written
    )
    assert "1 verified, 1 unconfirmed" in capsys.readouterr().out


def test_cli_dry_run_without_source_is_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["prices", "--dry-run"]) == 2
    assert "--dry-run only applies with --source" in capsys.readouterr().err


# --- 0.2d: CNY + FX ---


def test_parse_cny_converted_with_fx() -> None:
    fx = FxRate(0.1449, TODAY, "https://example.test/fx")
    raw = "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"
    quote, reason = parse_price_quote(raw, DEMO_TARGET, fx=fx)
    assert reason is None
    assert quote is not None
    assert quote.source_currency == "CNY"
    assert quote.raw_in == 1.0
    assert quote.raw_out == 2.0
    assert quote.usd_in == pytest.approx(0.1449)
    assert quote.usd_out == pytest.approx(0.2898)


def test_parse_cny_without_fx_is_fx_missing() -> None:
    raw = "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"
    quote, reason = parse_price_quote(raw, DEMO_TARGET, fx=None, fx_reason="fx-missing: no fx.yaml")
    assert quote is None
    assert reason == "fx-missing: no fx.yaml"


def test_parse_cny_with_stale_fx_reason() -> None:
    raw = "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"
    quote, reason = parse_price_quote(
        raw,
        DEMO_TARGET,
        fx=None,
        fx_reason="fx-stale: as_of 2026-11-01 is 33 days old (> 14)",
    )
    assert quote is None
    assert reason is not None
    assert "fx-stale" in reason


def test_parse_non_usd_non_cny_is_reported() -> None:
    raw = "Demo Model\nInput €1.00 per 1M tokens\nOutput €2.00 per 1M tokens\n"
    quote, reason = parse_price_quote(raw, DEMO_TARGET)
    assert quote is None
    assert reason is not None
    assert reason.startswith("non-USD:")


def test_parse_mixed_usd_cny_is_unparseable() -> None:
    raw = "Demo Model\nInput $1.00 per 1M tokens\nOutput ¥2.00 per 1M tokens\n"
    quote, reason = parse_price_quote(raw, DEMO_TARGET, fx=FxRate(0.14, TODAY, "x"))
    assert quote is None
    assert reason is not None
    assert "unparseable" in reason


def test_verify_cny_row_confirmed_with_fx() -> None:
    fx = FxRate(0.1, TODAY, "https://example.test/fx")
    sheet = {"demo-model": {**ROW, "in": 0.1, "out": 0.2}}
    page = "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"
    result = verify_rows(sheet, {PAGE_URL: page}, TODAY, pages=(DEMO_PAGE,), fx=fx)
    assert result.unconfirmed == ()
    assert result.rows["demo-model"]["verified"] == "2026-12-04"


def test_verify_cny_row_stays_estimated_when_fx_missing() -> None:
    sheet = {"demo-model": {**ROW, "in": 0.1, "out": 0.2}}
    page = "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"
    result = verify_rows(
        sheet,
        {PAGE_URL: page},
        TODAY,
        pages=(DEMO_PAGE,),
        fx=None,
        fx_reason="fx-missing: no fx.yaml",
    )
    assert result.unconfirmed == ("demo-model",)
    assert result.reasons["demo-model"] == "fx-missing: no fx.yaml"


def test_verify_cny_mismatch_within_tolerance_not_confirmed() -> None:
    fx = FxRate(0.1, TODAY, "https://example.test/fx")
    # 1.00 * 0.1 = 0.1, sheet says 0.2 -> 100% off
    sheet = {"demo-model": {**ROW, "in": 0.2, "out": 0.2}}
    page = "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"
    result = verify_rows(sheet, {PAGE_URL: page}, TODAY, pages=(DEMO_PAGE,), fx=fx)
    assert result.unconfirmed == ("demo-model",)
    assert "mismatch" in result.reasons["demo-model"]


def test_verify_cny_within_one_percent_is_confirmed() -> None:
    fx = FxRate(0.1, TODAY, "https://example.test/fx")
    # 1% tolerance: 0.1005 is within 1% of 0.1
    sheet = {"demo-model": {**ROW, "in": 0.1005, "out": 0.201}}
    page = "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"
    result = verify_rows(sheet, {PAGE_URL: page}, TODAY, pages=(DEMO_PAGE,), fx=fx)
    assert result.unconfirmed == ()


def test_verify_fetch_fail_reason_category() -> None:
    result = verify_rows({"demo-model": dict(ROW)}, {PAGE_URL: None}, TODAY, pages=(DEMO_PAGE,))
    assert result.unconfirmed == ("demo-model",)
    assert result.reasons["demo-model"].startswith("fetch-fail:")


def test_verify_unparseable_reason_category() -> None:
    result = verify_rows(
        {"demo-model": dict(ROW)},
        {PAGE_URL: "Demo Model\nAsk us for a quote.\n"},
        TODAY,
        pages=(DEMO_PAGE,),
    )
    assert result.unconfirmed == ("demo-model",)
    assert result.reasons["demo-model"].startswith("unparseable:")


def test_cli_source_cny_confirmed_with_fx(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n"
        "  demo-model: {in: 0.1449, out: 0.2898, "
        "source: https://example.test/pricing, verified: null}\n"
    )
    fx_path = tmp_path / "fx.yaml"
    fx_path.write_text(
        f"usd_per_cny: 0.1449\nas_of: '{date.today().isoformat()}'\nsource: https://example.test/fx\n"
    )

    def fake(_url: str) -> str | None:
        return "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"

    code = main(
        [
            "prices",
            "--sheet",
            str(sheet_path),
            "--source",
            "--fx",
            str(fx_path),
        ],
        fetch=fake,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "1 verified, 0 unconfirmed" in out
    assert "fx:" in out
    assert "1 CNY = 0.1449 USD" in out
    written = sheet_path.read_text()
    assert f"verified: '{date.today().isoformat()}'" in written


def test_cli_source_cny_stays_estimated_when_fx_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet_path = tmp_path / "prices.yaml"
    sheet_path.write_text(
        "version: 1\nmodels:\n"
        "  demo-model: {in: 0.1449, out: 0.2898, "
        "source: https://example.test/pricing, verified: null}\n"
    )
    fx_path = tmp_path / "fx.yaml"
    fx_path.write_text("usd_per_cny: null\nas_of: null\nsource: null\n")

    def fake(_url: str) -> str | None:
        return "Demo Model\nInput ¥1.00 / 1M tokens\nOutput ¥2.00 / 1M tokens\n"

    code = main(
        ["prices", "--sheet", str(sheet_path), "--source", "--fx", str(fx_path)],
        fetch=fake,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "fx-missing" in out
    assert "0 verified, 1 unconfirmed" in out
    assert "verified: null" in sheet_path.read_text()
