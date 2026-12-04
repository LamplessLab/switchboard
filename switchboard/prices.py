"""M0.2 — attach USD prices to probe records.

Prices live in a sheet (`switchboard/prices.yaml`, model names only) so the
numbers can be corrected without touching code. A model the sheet does not
name is *estimated* from its name (free / flash-tier / premium-tier), never
left unpriced: the router's spend guard must fail closed on an unknown model,
so an unknown price resolves to the mid-tier default rather than zero.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_SHEET = Path(__file__).with_name("prices.yaml")

FREE, ESTIMATED = "published", "estimated"

# Name tokens that imply a tier when the sheet has no entry for the model.
_CHEAP_TOKENS = frozenset({"flash", "mini", "lite", "light", "small", "nano", "air", "bolt", "e4b"})
_PREMIUM_TOKENS = frozenset({"pro", "max", "large", "opus", "ultra", "reason", "thinking"})

_CHEAP = (0.15, 0.45)
_MID = (1.00, 3.00)
_PREMIUM = (2.50, 10.00)

_DATE_SUFFIX = re.compile(r"-\d{6,8}$")
_SPLIT = re.compile(r"[^a-z0-9.]+")


@dataclass(frozen=True)
class Price:
    usd_in: float
    usd_out: float
    source: str  # "published" | "estimated"
    basis: str


def normalize(model: str) -> str:
    """Drop vendor prefix and dated suffix: `v/DeepSeek-V4-202605` -> `deepseek-v4`."""
    slug = model.strip().lower().rsplit("/", 1)[-1]
    return _DATE_SUFFIX.sub("", slug)


def load_sheet(path: Path = DEFAULT_SHEET) -> dict[str, Price]:
    """Read the price sheet; missing file means an empty sheet (all estimated)."""
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text()) or {}
    sheet: dict[str, Price] = {}
    for key, row in (raw.get("models") or {}).items():
        if not isinstance(row, dict) or "in" not in row or "out" not in row:
            continue
        sheet[str(key).lower()] = Price(
            float(row["in"]),
            float(row["out"]),
            FREE,
            str(row.get("source") or "price sheet"),
        )
    return sheet


def lookup(model: str, sheet: dict[str, Price]) -> Price:
    """Exact slug, longest prefix match, then a tier estimate from the name."""
    slug = model.strip().lower()
    if ":free" in slug:
        return Price(0.0, 0.0, FREE, "free tier (`:free` suffix)")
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
    return {
        **record,
        "price_in_per_mtok": p.usd_in,
        "price_out_per_mtok": p.usd_out,
        "price_source": p.source,
        "price_basis": p.basis,
    }


def attach_prices(
    records: list[dict[str, Any]], sheet: dict[str, Price] | None = None
) -> list[dict[str, Any]]:
    """Price every record; a probe output re-prices cleanly when the sheet changes."""
    prices = load_sheet() if sheet is None else sheet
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
