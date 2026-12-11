"""PLAN 0.2d — verify price-sheet rows against provider pricing pages.

A sheet row is ``published`` only when a *live fetch* of the provider's public
pricing page yields one unambiguous price and that price matches the sheet.

- USD prices are compared directly.
- CNY prices are converted to USD only with an explicit FX rate from
  ``switchboard/fx.yaml`` (usd_per_cny, as_of, source). No rate literal lives
  in code. If the rate is missing or stale (>14 days), CNY rows stay estimated.
- Any other currency, ambiguity, fetch failure, or mismatch stays ``estimated``.

An unconfirmed row is worth less than a wrong one.
"""

from __future__ import annotations

import html
import math
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml

# A fetch returns the page body, or None on any network/HTTP failure. Tests
# inject a fake so the suite never touches the network.
FetchFn = Callable[[str], str | None]

FETCH_TIMEOUT_S = 10.0
MAX_PAGE_BYTES = 2_000_000
FX_MAX_AGE_DAYS = 14
PRICE_TOLERANCE = 0.01
DEFAULT_FX_PATH = Path(__file__).with_name("fx.yaml")


@dataclass(frozen=True)
class ModelTarget:
    """One sheet slug and the exact text(s) its pricing page uses for it."""

    slug: str
    names: tuple[str, ...]


@dataclass(frozen=True)
class ProviderPage:
    """A provider's public pricing page(s) and the models to look for."""

    provider: str
    urls: tuple[str, ...]
    models: tuple[ModelTarget, ...]


@dataclass(frozen=True)
class FxRate:
    """Explicit CNY->USD conversion rate. Never invented in code."""

    usd_per_cny: float
    as_of: date
    source: str


# Provider -> pricing page(s) -> exact model text on that page. Exact text is
# what the page prints; aliases cover the common "spaced" and "slug" spellings.
PROVIDER_PAGES: tuple[ProviderPage, ...] = (
    ProviderPage(
        "siliconflow",
        ("https://siliconflow.cn/pricing",),
        (
            ModelTarget("deepseek-v4-flash", ("DeepSeek-V4-Flash",)),
            ModelTarget(
                "deepseek-v4-flash-vision-exp",
                ("DeepSeek-V4-Flash-Vision-Exp", "DeepSeek-V4-Flash-Vision"),
            ),
            ModelTarget("deepseek-v4.1-flash", ("DeepSeek-V4.1-Flash",)),
            ModelTarget("deepseek-v4-pro", ("DeepSeek-V4-Pro",)),
            ModelTarget("deepseek-v3", ("DeepSeek-V3",)),
            ModelTarget("xing4.1-preview", ("Xing 4.1 Preview", "xing4.1-preview")),
        ),
    ),
    ProviderPage(
        "google",
        ("https://ai.google.dev/pricing",),
        (
            ModelTarget("gemini-3.8-flash", ("Gemini 3.8 Flash", "gemini-3.8-flash")),
            ModelTarget("gemini-3.8-pro", ("Gemini 3.8 Pro", "gemini-3.8-pro")),
        ),
    ),
    ProviderPage(
        "anthropic",
        ("https://anthropic.com/pricing",),
        (
            ModelTarget("claude-fable-5", ("Claude Fable 5", "claude-fable-5")),
            ModelTarget("claude-sonnet-5", ("Claude Sonnet 5", "claude-sonnet-5")),
        ),
    ),
    ProviderPage(
        "inception",
        ("https://inceptionlabs.ai/pricing",),
        (ModelTarget("mercury-3", ("Mercury 3", "mercury-3")),),
    ),
    ProviderPage(
        "reflection",
        ("https://reflection.ai/pricing",),
        (ModelTarget("beam-1.0-501b", ("Beam 1.0 501B", "beam-1.0-501b")),),
    ),
    ProviderPage(
        "moonshot",
        ("https://moonshot.cn/pricing",),
        (ModelTarget("kimi-k3.1-pro", ("Kimi K3.1 Pro", "kimi-k3.1-pro")),),
    ),
    ProviderPage(
        "minimax",
        ("https://minimax.io/pricing",),
        (ModelTarget("minimax-m2.7", ("MiniMax M2.7", "minimax-m2.7")),),
    ),
    ProviderPage(
        "mistral",
        ("https://mistral.ai/pricing",),
        (ModelTarget("mistral-large-4", ("Mistral Large 4", "mistral-large-4")),),
    ),
    ProviderPage(
        "nvidia",
        ("https://build.nvidia.com/pricing",),
        (ModelTarget("nemotron-3.5-bolt-e4b", ("Nemotron 3.5 Bolt E4B", "nemotron-3.5-bolt-e4b")),),
    ),
    ProviderPage(
        "numes",
        ("https://numes.ai/pricing",),
        (ModelTarget("ergo-1.0", ("Ergo 1.0", "ergo-1.0")),),
    ),
    ProviderPage(
        "tencent",
        ("https://tencentmaas.com/pricing",),
        (ModelTarget("hy4-turbo", ("HY4 Turbo", "hy4-turbo")),),
    ),
    ProviderPage(
        "arena",
        ("https://arena.ai/pricing",),
        (
            ModelTarget(
                "coding-router-preview",
                ("Coding Router Preview", "coding-router-preview"),
            ),
            ModelTarget(
                "claude-coding-router-preview",
                ("Claude Coding Router Preview", "claude-coding-router-preview"),
            ),
        ),
    ),
    ProviderPage(
        "openai",
        ("https://openai.com/api/pricing",),
        (
            ModelTarget("gpt-5-mini", ("GPT-5 mini", "GPT-5 Mini", "gpt-5-mini")),
            ModelTarget("gpt-5", ("GPT-5", "gpt-5")),
        ),
    ),
)

_SCRIPT_STYLE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")
_LABEL = re.compile(r"\b(?P<kind>input|prompt|output|completion)\b", re.I)
_USD_PRICE = re.compile(r"(?:US\$|\$|\bUSD)\s*(?P<amount>\d[\d,]*(?:\.\d+)?)", re.I)
_CNY_PRICE = re.compile(
    r"(?:¥|￥|\bCNY\b|\bRMB\b)\s*(?P<amount>\d[\d,]*(?:\.\d+)?)"
    r"|(?P<amount2>\d[\d,]*(?:\.\d+)?)\s*(?:¥|￥|\bCNY\b|\bRMB\b)",
    re.I,
)
_OTHER_CURRENCY = re.compile(r"\b(?:EUR|GBP|JPY|KRW|INR|AUD|CAD)\b|€|£", re.I)
_UNIT_MILLION = re.compile(r"(?:per|/)\s*1?\s*(?:m|million)\b", re.I)
_UNIT_THOUSAND = re.compile(r"(?:per|/)\s*1?\s*(?:k|thousand)\b", re.I)
_UNIT_ONE = re.compile(r"(?:per|/)\s*1?\s*tokens?\b", re.I)
_MODEL_LINE = re.compile(r"^(?P<indent>\s+)(?P<key>[A-Za-z0-9][\w.\-]*):\s*\{(?P<body>[^}]*)\}\s*$")
_VERIFIED_FIELD = re.compile(r"verified:\s*(?:null|'[^']*'|\"[^\"]*\"|[^,}]+)")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def html_to_text(raw: str) -> str:
    """Strip tags/scripts and unescape entities; plain text passes through."""
    text = _SCRIPT_STYLE.sub(" ", raw)
    text = _TAG.sub(" ", text)
    return html.unescape(text)


def load_fx_rate(
    path: Path = DEFAULT_FX_PATH,
    *,
    today: date,
) -> tuple[FxRate | None, str | None]:
    """Load FX rate from YAML; return (rate, reason_if_unusable)."""
    if not path.exists():
        return None, "fx-missing: no fx.yaml"
    try:
        raw: Any = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return None, "fx-missing: could not read fx.yaml"
    if not isinstance(raw, dict):
        return None, "fx-missing: fx.yaml is not a mapping"

    rate = raw.get("usd_per_cny")
    as_of_raw = raw.get("as_of")
    source = raw.get("source")

    if rate is None or as_of_raw is None or source is None:
        return None, "fx-missing: usd_per_cny/as_of/source required"
    if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate <= 0:
        return None, "fx-missing: usd_per_cny must be a positive number"
    if not isinstance(as_of_raw, str) or not _DATE_RE.match(as_of_raw):
        return None, "fx-missing: as_of must be YYYY-MM-DD"
    try:
        as_of = date.fromisoformat(as_of_raw)
    except ValueError:
        return None, "fx-missing: as_of must be YYYY-MM-DD"
    if not isinstance(source, str) or not source.strip():
        return None, "fx-missing: source required"

    age_days = (today - as_of).days
    if age_days < 0:
        return None, f"fx-stale: as_of is in the future ({as_of.isoformat()})"
    if age_days > FX_MAX_AGE_DAYS:
        return (
            None,
            f"fx-stale: as_of {as_of.isoformat()} is {age_days} days old (> {FX_MAX_AGE_DAYS})",
        )

    return FxRate(float(rate), as_of, source.strip()), None


def _name_pattern(name: str) -> re.Pattern[str]:
    """Match a model name without letting it bleed into a longer sibling."""
    return re.compile(
        r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9._/-])",
        re.I,
    )


def _best_name(line: str, patterns: Sequence[tuple[str, re.Pattern[str]]]) -> str | None:
    """Longest known model name appearing on a line, or None."""
    for name, pattern in patterns:
        if pattern.search(line):
            return name
    return None


def _page_patterns(target: ModelTarget, known: Sequence[str]) -> list[tuple[str, re.Pattern[str]]]:
    names = sorted(set((*known, *target.names)), key=len, reverse=True)
    return [(name.lower(), _name_pattern(name)) for name in names]


def _unit_scale(segment: str) -> float:
    """Return the multiplier to convert a price to per-million-tokens."""
    tail = segment.split("$", 1)[0].split("¥", 1)[0].split("￥", 1)[0]
    if _UNIT_MILLION.search(tail):
        return 1.0
    if _UNIT_THOUSAND.search(tail):
        return 1_000.0
    if _UNIT_ONE.search(tail):
        return 1_000_000.0
    return 1.0  # sheet is per million tokens; assume the page's default unit


def _prices_in(segment: str) -> tuple[set[float], set[float], set[str]]:
    """Return (usd_per_mtok, cny_per_mtok, other_currencies)."""
    usd: set[float] = set()
    cny: set[float] = set()
    other: set[str] = set()

    for match in _USD_PRICE.finditer(segment):
        amount = float(match.group("amount").replace(",", ""))
        tail = segment[match.end() : match.end() + 40]
        usd.add(round(amount * _unit_scale(tail), 9))

    for match in _CNY_PRICE.finditer(segment):
        raw_amount = match.group("amount") or match.group("amount2")
        if raw_amount is None:
            continue
        amount = float(raw_amount.replace(",", ""))
        tail = segment[match.end() : match.end() + 40]
        cny.add(round(amount * _unit_scale(tail), 9))

    for match in _OTHER_CURRENCY.finditer(segment):
        # Only flag "other currency" when it looks like a price context.
        window = segment[max(0, match.start() - 12) : match.end() + 20]
        if re.search(r"\d", window):
            other.add(match.group(0).upper())

    return usd, cny, other


@dataclass(frozen=True)
class PriceQuote:
    """A parsed per-million-token price quote from a page."""

    usd_in: float
    usd_out: float
    currency: str  # "USD" or "CNY" (converted to USD) or "USD+CNY" never happens
    source_currency: str  # "USD" or "CNY"
    raw_in: float
    raw_out: float


def parse_price_quote(
    raw: str,
    target: ModelTarget,
    *,
    known: Sequence[str] = (),
    fx: FxRate | None = None,
    fx_reason: str | None = None,
) -> tuple[PriceQuote | None, str | None]:
    """Parse a page into a USD price quote, or (None, reason).

    Reasons use stable categories: unparseable, non-USD, fx-missing, fx-stale.
    """
    text = html_to_text(raw)
    lines = text.splitlines()
    patterns = _page_patterns(target, known)
    target_names = {name.lower() for name in target.names}

    start: int | None = None
    for index, line in enumerate(lines):
        best = _best_name(line, patterns)
        if best is not None and best in target_names:
            start = index
            break
    if start is None:
        return None, "unparseable: model not found on page"

    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _best_name(lines[index], patterns) is not None:
            end = index
            break
    else:
        end = min(end, start + 41)
    block = "\n".join(lines[start:end])

    labels = [(m.start(), m.group("kind").lower()) for m in _LABEL.finditer(block)]
    if not labels:
        return None, "unparseable: no input/output price labels found"

    usd_vals: dict[str, set[float]] = {"in": set(), "out": set()}
    cny_vals: dict[str, set[float]] = {"in": set(), "out": set()}
    other_vals: dict[str, set[str]] = {"in": set(), "out": set()}
    for index, (position, kind) in enumerate(labels):
        stop = labels[index + 1][0] if index + 1 < len(labels) else len(block)
        key = "in" if kind in {"input", "prompt"} else "out"
        usd, cny, other = _prices_in(block[position:stop])
        usd_vals[key] |= usd
        cny_vals[key] |= cny
        other_vals[key] |= other

    # Prefer USD when unambiguous.
    if len(usd_vals["in"]) == 1 and len(usd_vals["out"]) == 1:
        in_usd = next(iter(usd_vals["in"]))
        out_usd = next(iter(usd_vals["out"]))
        return (
            PriceQuote(in_usd, out_usd, "USD", "USD", in_usd, out_usd),
            None,
        )

    # CNY path: only when unambiguous and no conflicting USD.
    if len(cny_vals["in"]) == 1 and len(cny_vals["out"]) == 1:
        if usd_vals["in"] or usd_vals["out"]:
            return None, "unparseable: mixed USD and CNY prices"
        if fx is None:
            return None, fx_reason or "fx-missing: no FX rate configured"
        raw_in = next(iter(cny_vals["in"]))
        raw_out = next(iter(cny_vals["out"]))
        usd_in = round(raw_in * fx.usd_per_cny, 9)
        usd_out = round(raw_out * fx.usd_per_cny, 9)
        return (
            PriceQuote(usd_in, usd_out, "USD", "CNY", raw_in, raw_out),
            None,
        )

    # Ambiguity / unsupported currency.
    if (cny_vals["in"] or cny_vals["out"]) and (
        len(cny_vals["in"]) != 1 or len(cny_vals["out"]) != 1
    ):
        return None, "unparseable: ambiguous CNY prices"
    if (usd_vals["in"] or usd_vals["out"]) and (
        len(usd_vals["in"]) != 1 or len(usd_vals["out"]) != 1
    ):
        return None, "unparseable: ambiguous USD prices"
    if other_vals["in"] or other_vals["out"]:
        currencies = sorted(other_vals["in"] | other_vals["out"])
        return None, f"non-USD: unsupported currency ({', '.join(currencies)})"
    if cny_vals["in"] or cny_vals["out"]:
        return None, "unparseable: incomplete CNY price"
    if usd_vals["in"] or usd_vals["out"]:
        return None, "unparseable: incomplete USD price"
    # Detect CNY/USD markers without parseable amounts? rare; fall through.
    if "¥" in block or "￥" in block or re.search(r"\bCNY\b|\bRMB\b", block, re.I):
        return None, "unparseable: CNY marker found but no usable price"
    if "$" in block or re.search(r"\bUSD\b", block, re.I):
        return None, "unparseable: USD marker found but no usable price"
    return None, "unparseable: no recognizable USD/CNY price"


def parse_prices(
    raw: str,
    target: ModelTarget,
    *,
    known: Sequence[str] = (),
) -> tuple[float, float] | None:
    """Return ``(usd_in, usd_out)`` per million tokens, or None.

    Backward-compatible wrapper over :func:`parse_price_quote`.
    """
    quote, _reason = parse_price_quote(raw, target, known=known)
    if quote is None:
        return None
    return (quote.usd_in, quote.usd_out)


def fetch_page(url: str, *, timeout: float = FETCH_TIMEOUT_S) -> str | None:
    """Fetch one pricing page; any failure is None (never raises)."""
    request = urllib.request.Request(  # noqa: S310
        url,
        headers={
            "User-Agent": "switchboard-price-audit/0.1 (+https://github.com/LamplessLab/switchboard)"
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            body: bytes = response.read(MAX_PAGE_BYTES)
            charset: str = response.headers.get_content_charset() or "utf-8"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    return body.decode(charset, errors="replace")


def fetch_pages(
    fetch: FetchFn,
    pages: Sequence[ProviderPage] = PROVIDER_PAGES,
) -> dict[str, str | None]:
    """Fetch every unique URL once; the map is keyed by URL, None on failure."""
    fetched: dict[str, str | None] = {}
    for page in pages:
        for url in page.urls:
            if url not in fetched:
                fetched[url] = fetch(url)
    return fetched


def fetch_pages_for_sheet(
    fetch: FetchFn,
    sheet: Mapping[str, Mapping[str, Any]],
    pages: Sequence[ProviderPage] = PROVIDER_PAGES,
) -> dict[str, str | None]:
    """Fetch provider pages plus any sheet row source URLs (once each)."""
    fetched = fetch_pages(fetch, pages)
    for row in sheet.values():
        if not isinstance(row, Mapping):
            continue
        source = row.get("source")
        if (
            isinstance(source, str)
            and source.startswith(("http://", "https://"))
            and source not in fetched
        ):
            fetched[source] = fetch(source)
    return fetched


def _resolve(slug: str, pages: Sequence[ProviderPage]) -> tuple[ProviderPage, ModelTarget] | None:
    for page in pages:
        for model in page.models:
            if model.slug == slug:
                return page, model
    return None


def _all_names(pages: Sequence[ProviderPage]) -> tuple[str, ...]:
    return tuple(name for page in pages for model in page.models for name in model.names)


def _close_enough(sheet_val: float, actual_val: float) -> bool:
    if sheet_val == 0.0:
        return math.isclose(actual_val, 0.0, abs_tol=1e-9)
    return abs(actual_val - sheet_val) / abs(sheet_val) <= PRICE_TOLERANCE


def _row_matches(row: Mapping[str, Any], quote: PriceQuote) -> bool:
    try:
        sheet_in = float(row["in"])
        sheet_out = float(row["out"])
    except (KeyError, TypeError, ValueError):
        return False
    return _close_enough(sheet_in, quote.usd_in) and _close_enough(sheet_out, quote.usd_out)


@dataclass(frozen=True)
class VerifyResult:
    """Updated sheet rows plus the names and reasons that stayed estimated."""

    rows: dict[str, dict[str, Any]]
    unconfirmed: tuple[str, ...]
    reasons: dict[str, str]


def verify_rows(
    sheet: Mapping[str, Mapping[str, Any]],
    fetched: Mapping[str, str | None],
    today: date,
    *,
    pages: Sequence[ProviderPage] | None = None,
    fx: FxRate | None = None,
    fx_reason: str | None = None,
) -> VerifyResult:
    """Stamp rows the fetched pages confirm; demote every other row.

    A row is stamped only when its fetched page parses unambiguously *and* the
    parsed numbers equal the sheet within 1% (after documented FX conversion for
    CNY). A failed re-fetch clears any old stamp.
    """
    table = PROVIDER_PAGES if pages is None else pages
    rows: dict[str, dict[str, Any]] = {name: dict(row) for name, row in sheet.items()}
    reasons: dict[str, str] = {}
    unconfirmed: list[str] = []

    if today > date.today():
        reason = f"refusing future verified date ({today.isoformat()})"
        for name in rows:
            rows[name]["verified"] = None
            unconfirmed.append(name)
            reasons[name] = reason
        return VerifyResult(rows, tuple(sorted(unconfirmed)), reasons)

    known = _all_names(table)
    for name, row in rows.items():
        resolved = _resolve(name, table)
        target: ModelTarget | None = None
        urls: tuple[str, ...] = ()
        if resolved is not None:
            page, target = resolved
            urls = page.urls
        else:
            source = row.get("source")
            if isinstance(source, str) and source.startswith(("http://", "https://")):
                # Fallback: use the sheet's own source URL with conservative name matching.
                pretty = " ".join(
                    part for part in name.replace("_", "-").split("-") if part
                ).title()
                target = ModelTarget(name, (name, pretty))
                urls = (source,)

        text: str | None = None
        source_url: str | None = None
        for url in urls:
            candidate = fetched.get(url)
            if candidate is not None:
                text = candidate
                source_url = url
                break

        if target is None:
            reason = "unparseable: no pricing page mapped for this model"
        elif not urls:
            reason = "unparseable: no pricing page URL for this model"
        elif text is None:
            reason = "fetch-fail: pricing page could not be fetched"
        else:
            quote, parse_reason = parse_price_quote(
                text, target, known=known, fx=fx, fx_reason=fx_reason
            )
            if quote is None:
                reason = parse_reason or "unparseable: no recognizable price"
            elif not _row_matches(row, quote):
                reason = (
                    f"mismatch: page price differs from sheet "
                    f"({quote.usd_in:g}/{quote.usd_out:g} USD vs {row.get('in')}/{row.get('out')}; "
                    f"source {quote.source_currency} {quote.raw_in:g}/{quote.raw_out:g})"
                )
            else:
                rows[name]["verified"] = today.isoformat()
                if source_url:
                    rows[name]["source"] = source_url
                continue

        rows[name]["verified"] = None
        unconfirmed.append(name)
        reasons[name] = reason

    return VerifyResult(rows, tuple(sorted(unconfirmed)), reasons)


def rewrite_verified(text: str, stamps: Mapping[str, str | None]) -> str:
    """Rewrite only each model line's ``verified`` field; every other byte stays."""
    lines: list[str] = []
    for line in text.splitlines():
        match = _MODEL_LINE.match(line)
        if match is not None and match.group("key") in stamps:
            value = stamps[match.group("key")]
            rendered = "null" if value is None else f"'{value}'"
            body = match.group("body")
            if _VERIFIED_FIELD.search(body):
                body = _VERIFIED_FIELD.sub(f"verified: {rendered}", body, count=1)
            else:
                body = f"{body.rstrip()}, verified: {rendered}"
            line = f"{match.group('indent')}{match.group('key')}: {{{body}}}"
        lines.append(line)
    suffix = "\n" if text.endswith("\n") else ""
    return "\n".join(lines) + suffix


def rewrite_rows(text: str, rows: Mapping[str, Mapping[str, Any]]) -> str:
    """Rewrite only each model line's ``verified`` field; every other byte stays."""
    stamps: dict[str, str | None] = {}
    for name, row in rows.items():
        value = row.get("verified")
        stamps[name] = value.isoformat() if isinstance(value, date) else value
    return rewrite_verified(text, stamps)
