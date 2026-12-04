"""M0.2 — attach USD prices to probe records.

Prices live in a sheet (`switchboard/prices.yaml`, model names only) so the
numbers can be corrected without touching code. A model the sheet does not
name is *estimated* from its name (free / flash-tier / premium-tier), never
left unpriced: the router's spend guard must fail closed on an unknown model,
so an unknown price resolves to the mid-tier default rather than zero.

A sheet row is ``published`` only when it carries a valid ``verified``
YYYY-MM-DD stamp not in the future; otherwise it loads as ``estimated`` with a
basis naming the reason. Never up-convert silently.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml

DEFAULT_SHEET = Path(__file__).with_name("prices.yaml")

PUBLISHED, ESTIMATED = "published", "estimated"
FREE = PUBLISHED  # backward-compatible alias

# Name tokens that imply a tier when the sheet has no entry for the model.
_CHEAP_TOKENS = frozenset({"flash", "mini", "lite", "light", "small", "nano", "air", "bolt", "e4b"})
_PREMIUM_TOKENS = frozenset({"pro", "max", "large", "opus", "ultra", "reason", "thinking"})

_CHEAP = (0.15, 0.45)
_MID = (1.00, 3.00)
_PREMIUM = (2.50, 10.00)

_DATE_SUFFIX = re.compile(r"-\d{6,8}$")
_SPLIT = re.compile(r"[^a-z0-9.]+")
_VERIFIED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class Price:
    usd_in: float
    usd_out: float
    source: str  # "published" | "estimated"
    basis: str
    verified: str | None = None
    source_url: str = ""


def normalize(model: str) -> str:
    """Drop vendor prefix and dated suffix: `v/DeepSeek-V4-202605` -> `deepseek-v4`."""
    slug = model.strip().lower().rsplit("/", 1)[-1]
    return _DATE_SUFFIX.sub("", slug)


def _as_verified_date(value: object) -> date | None:
    """Return a parsed date for strict YYYY-MM-DD input, else None."""
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not _VERIFIED_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _row_status(row: dict[str, Any], today: date) -> tuple[str, str, str | None]:
    """Return (status, basis, verified_iso) for a sheet row.

    A row is published only when it has a valid verified date not in the future.
    Any other case is estimated with an explicit reason.
    """
    verified_raw = row.get("verified")
    source_url = str(row.get("source") or "")
    if verified_raw is None:
        basis = "sheet row unverified"
        if source_url:
            basis = f"{basis} ({source_url})"
        return ESTIMATED, basis, None

    parsed = _as_verified_date(verified_raw)
    if parsed is None:
        return ESTIMATED, f"bad verified date ({verified_raw!r})", None
    if parsed > today:
        return ESTIMATED, f"future verified date ({parsed.isoformat()})", None

    basis = source_url or "price sheet"
    return PUBLISHED, basis, parsed.isoformat()


def load_sheet(path: Path = DEFAULT_SHEET, *, today: date | None = None) -> dict[str, Price]:
    """Read the price sheet; missing file means an empty sheet (all estimated)."""
    if not path.exists():
        return {}
    as_of = today if today is not None else date.today()
    raw = yaml.safe_load(path.read_text()) or {}
    sheet: dict[str, Price] = {}
    for key, row in (raw.get("models") or {}).items():
        if not isinstance(row, dict) or "in" not in row or "out" not in row:
            continue
        status, basis, verified = _row_status(row, as_of)
        sheet[str(key).lower()] = Price(
            float(row["in"]),
            float(row["out"]),
            status,
            basis,
            verified=verified,
            source_url=str(row.get("source") or ""),
        )
    return sheet


def lookup(model: str, sheet: dict[str, Price]) -> Price:
    """Exact slug, longest prefix match, then a tier estimate from the name."""
    slug = model.strip().lower()
    if ":free" in slug:
        return Price(0.0, 0.0, PUBLISHED, "free tier (`:free` suffix)")
    norm = normalize(slug)
    for cand in (slug, norm):
        if cand in sheet:
            return sheet[cand]
    prefix = max((k for k in sheet if norm.startswith(k)), key=len, default=None)
    if prefix is not None:
        return sheet[prefix]
    tokens = set(_SPLIT.split(norm)) - {""}
    if tokens & _CHEAP_TOKENS:
        return Price(*_CHEAP, ESTIMATED, "flash-tier name")
    if tokens & _PREMIUM_TOKENS:
        return Price(*_PREMIUM, ESTIMATED, "premium-tier name")
    return Price(*_MID, ESTIMATED, "no sheet entry; mid-tier default")


def price_record(record: dict[str, Any], sheet: dict[str, Price]) -> dict[str, Any]:
    """Copy one probe record with `price_*` fields added. Never mutates the input."""
    p = lookup(str(record.get("model") or ""), sheet)
    out: dict[str, Any] = {
        **record,
        "price_in_per_mtok": p.usd_in,
        "price_out_per_mtok": p.usd_out,
        "price_source": p.source,
        "price_basis": p.basis,
    }
    if p.verified is not None:
        out["price_verified"] = p.verified
    if p.source_url:
        out["price_source_url"] = p.source_url
    return out


def attach_prices(
    records: list[dict[str, Any]],
    sheet: dict[str, Price] | None = None,
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Price every record; a probe output re-prices cleanly when the sheet changes."""
    prices = load_sheet(today=today) if sheet is None else sheet
    return [price_record(r, prices) for r in records]


def price_table(records: list[dict[str, Any]]) -> list[str]:
    """One aligned line per record: provider, model, USD in/out, provenance."""
    lines = []
    for r in records:
        provider = str(r.get("provider", "?"))[:14].ljust(14)
        model = str(r.get("model", "?"))[:34].ljust(34)
        usd_in = float(r.get("price_in_per_mtok", 0.0))
        usd_out = float(r.get("price_out_per_mtok", 0.0))
        lines.append(
            f"{provider} {model} {usd_in:>7.2f} {usd_out:>7.2f}  {r.get('price_source', '?')}"
        )
    return lines


def unverified_rows(sheet: dict[str, Price]) -> list[str]:
    """Sheet model names whose loaded status is not published."""
    return sorted(name for name, price in sheet.items() if price.source != PUBLISHED)
