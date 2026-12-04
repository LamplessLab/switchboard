"""PLAN 0.2c — verify price-sheet rows against provider pricing pages.

A sheet row is ``published`` only when a *live fetch* of the provider's public
pricing page yields one unambiguous USD input/output price and that price
matches the sheet. Everything else stays ``estimated``: fetch failure, page
shape we cannot parse, ambiguity (two competing numbers), a non-USD page, or a
number that disagrees with the sheet. The parser never guesses and never
converts currency — an unconfirmed row is worth less than a wrong one.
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
from typing import Any

# A fetch returns the page body, or None on any network/HTTP failure. Tests
# inject a fake so the suite never touches the network.
FetchFn = Callable[[str], str | None]

FETCH_TIMEOUT_S = 10.0
MAX_PAGE_BYTES = 2_000_000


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
_PRICE = re.compile(r"(?:US\$|\$|\bUSD)\s*(?P<amount>\d[\d,]*(?:\.\d+)?)", re.I)
_UNIT_MILLION = re.compile(r"(?:per|/)\s*1?\s*(?:m|million)\b", re.I)
_UNIT_THOUSAND = re.compile(r"(?:per|/)\s*1?\s*(?:k|thousand)\b", re.I)
_UNIT_ONE = re.compile(r"(?:per|/)\s*1?\s*tokens?\b", re.I)
_MODEL_LINE = re.compile(r"^(?P<indent>\s+)(?P<key>[A-Za-z0-9][\w.\-]*):\s*\{(?P<body>[^}]*)\}\s*$")
_VERIFIED_FIELD = re.compile(r"verified:\s*(?:null|'[^']*'|\"[^\"]*\"|[^,}]+)")


def html_to_text(raw: str) -> str:
    """Strip tags/scripts and unescape entities; plain text passes through."""
    text = _SCRIPT_STYLE.sub(" ", raw)
    text = _TAG.sub(" ", text)
    return html.unescape(text)


def _name_pattern(name: str) -> re.Pattern[str]:
    """Match a model name without letting it bleed into a longer sibling.

    ``DeepSeek-V3`` must not match ``DeepSeek-V3.2`` and ``GPT-5`` must not
    match ``GPT-5.6``; requiring a non-name character after the match keeps
    the parser fail-closed instead of pricing the wrong model.
    """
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


def _prices_in(segment: str) -> set[float]:
    """Every distinct per-million USD amount in a label's segment."""
    found: set[float] = set()
    for match in _PRICE.finditer(segment):
        amount = float(match.group("amount").replace(",", ""))
        tail = segment[match.end() : match.end() + 40].split("$", 1)[0]
        if _UNIT_MILLION.search(tail):
            scale = 1.0
        elif _UNIT_THOUSAND.search(tail):
            scale = 1_000.0
        elif _UNIT_ONE.search(tail):
            scale = 1_000_000.0
        else:  # the sheet is per million tokens; assume the page's default unit
            scale = 1.0
        found.add(round(amount * scale, 9))
    return found


def parse_prices(
    raw: str,
    target: ModelTarget,
    *,
    known: Sequence[str] = (),
) -> tuple[float, float] | None:
    """Return ``(usd_in, usd_out)`` per million tokens, or None.

    ``known`` lists the other model names on the page so the block for
    ``target`` stops before its neighbour. The result is None unless the block
    has exactly one USD amount per input/output label: an ambiguous page is an
    unconfirmed row, never a guess.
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
        return None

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
        return None

    values: dict[str, set[float]] = {"in": set(), "out": set()}
    for index, (position, kind) in enumerate(labels):
        stop = labels[index + 1][0] if index + 1 < len(labels) else len(block)
        key = "in" if kind in {"input", "prompt"} else "out"
        values[key] |= _prices_in(block[position:stop])

    if len(values["in"]) != 1 or len(values["out"]) != 1:
        return None
    return (next(iter(values["in"])), next(iter(values["out"])))


def fetch_page(url: str, *, timeout: float = FETCH_TIMEOUT_S) -> str | None:
    """Fetch one pricing page; any failure is None (never raises)."""
    request = urllib.request.Request(  # noqa: S310
        url,
        headers={
            "User-Agent": "lampd-price-audit/0.1 (+https://github.com/LamplessLab/switchboard)"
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


def _resolve(slug: str, pages: Sequence[ProviderPage]) -> tuple[ProviderPage, ModelTarget] | None:
    for page in pages:
        for model in page.models:
            if model.slug == slug:
                return page, model
    return None


def _all_names(pages: Sequence[ProviderPage]) -> tuple[str, ...]:
    return tuple(name for page in pages for model in page.models for name in model.names)


def _row_matches(row: Mapping[str, Any], parsed: tuple[float, float]) -> bool:
    try:
        sheet_in = float(row["in"])
        sheet_out = float(row["out"])
    except (KeyError, TypeError, ValueError):
        return False
    return math.isclose(sheet_in, parsed[0], abs_tol=1e-6) and math.isclose(
        sheet_out, parsed[1], abs_tol=1e-6
    )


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
) -> VerifyResult:
    """Stamp rows the fetched pages confirm; demote every other row.

    A row is stamped only when its fetched page parses unambiguously *and* the
    parsed numbers equal the sheet. A failed re-fetch clears any old stamp, so
    a stale ``published`` row can never survive this pass.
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
        text: str | None = None
        if resolved is not None:
            page, target = resolved
            for url in page.urls:
                candidate = fetched.get(url)
                if candidate is not None:
                    text = candidate
                    break
        if target is None:
            reason = "no pricing page mapped for this model"
        elif text is None:
            reason = "pricing page could not be fetched"
        else:
            parsed = parse_prices(text, target, known=known)
            if parsed is None:
                reason = "page did not yield one unambiguous USD input/output price"
            elif not _row_matches(row, parsed):
                reason = (
                    f"page price differs from sheet "
                    f"({parsed[0]:g}/{parsed[1]:g} vs {row.get('in')}/{row.get('out')})"
                )
            else:
                rows[name]["verified"] = today.isoformat()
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
