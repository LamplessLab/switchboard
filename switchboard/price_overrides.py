"""User-set price overrides (PLAN 9.3).

The shipped price sheet carries verified list prices, but the hub fronts
free-tier and self-plugged APIs whose actual costs the operator knows
better than any sheet. The operator can set per-model USD-in / USD-out
prices (per million tokens) from the dashboard; those override the sheet
at pricing time and become the reference the router's spend accounting
uses.

Path resolution matches the request log: ``SWITCHBOARD_PRICE_OVERRIDES``
when set, else ``price_overrides.json`` in the cwd (the hub serves from
its data directory). Writes are atomic (tmp file + rename). A corrupt
overrides file loads as empty, never fatal — pricing falls back to the
sheet exactly as before.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from switchboard.prices import Price, normalize

OVERRIDES_ENV = "SWITCHBOARD_PRICE_OVERRIDES"
DEFAULT_OVERRIDES_PATH = Path("price_overrides.json")

# Effective-sheet cache: (mtime_ns, size, cached_at_monotonic, sheet).
# A 1s TTL keeps per-request pricing cheap while making a dashboard save
# visible on the very next request.
_CACHE_TTL_S = 1.0
_cache: tuple[int, int, float, dict[str, Price]] | None = None


def resolve_overrides_path() -> Path:
    """The overrides file: env override, else ``price_overrides.json`` in the cwd."""
    override = os.environ.get(OVERRIDES_ENV)
    if override:
        return Path(override)
    return DEFAULT_OVERRIDES_PATH


def _as_price(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if number < 0.0:
        raise ValueError(f"{label} must be >= 0")
    return number


def load_overrides(path: Path | str | None = None) -> dict[str, dict[str, float]]:
    """Read the overrides file as ``{model: {"in": x, "out": y}}``.

    Missing file, unreadable file, or malformed JSON all yield ``{}``.
    Individual rows with bad shapes are skipped, never fatal.
    """
    target = Path(path) if path is not None else resolve_overrides_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for model, row in raw.items():
        if not isinstance(model, str) or not model.strip():
            continue
        if not isinstance(row, dict):
            continue
        try:
            out[model.strip()] = {
                "in": _as_price(row.get("in"), f"overrides[{model}].in"),
                "out": _as_price(row.get("out"), f"overrides[{model}].out"),
            }
        except ValueError:
            continue
    return out


def _write_atomic(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, target)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def save_overrides(
    path: Path | str | None,
    model: str,
    usd_in: float,
    usd_out: float,
) -> dict[str, dict[str, float]]:
    """Set one model's override, atomically, and return the full set."""
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model must be a non-empty string")
    target = Path(path) if path is not None else resolve_overrides_path()
    current = load_overrides(target)
    current[model.strip()] = {
        "in": _as_price(usd_in, "in"),
        "out": _as_price(usd_out, "out"),
    }
    _write_atomic(target, current)
    _invalidate(target)
    return current


def clear_overrides(path: Path | str | None, model: str) -> dict[str, dict[str, float]]:
    """Remove one model's override; unknown models are a no-op."""
    target = Path(path) if path is not None else resolve_overrides_path()
    current = load_overrides(target)
    current.pop(model, None)
    if not current:
        with suppress(OSError):
            target.unlink()
        _invalidate(target)
        return {}
    _write_atomic(target, current)
    _invalidate(target)
    return current


def _invalidate(target: Path) -> None:
    global _cache
    _cache = None


def effective_sheet(
    base: Mapping[str, Price],
    path: Path | str | None = None,
    *,
    now: float | None = None,
) -> dict[str, Price]:
    """The sheet plus live user overrides, merged.

    Override rows are keyed by the raw name and by ``prices.normalize`` so
    lookups work whether the caller passes ``vendor/Model`` or ``model``.
    Base entries are never removed; a save invalidates the cache so the
    next pricing call sees fresh numbers.
    """
    target = Path(path) if path is not None else resolve_overrides_path()
    global _cache
    stamp = None
    with suppress(OSError):
        stat = target.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _cache
    if (
        cached is not None
        and stamp is not None
        and cached[:2] == stamp
        and (now is None or (time.monotonic() - cached[2]) < _CACHE_TTL_S)
    ):
        return cached[3]
    sheet: dict[str, Price] = dict(base)
    try:
        overrides = load_overrides(target)
    except Exception:  # defensive: overrides never break pricing
        overrides = {}
    for model, row in overrides.items():
        price = Price(row["in"], row["out"], "user", "user-set price (dashboard)")
        sheet[model.lower()] = price
        slug = normalize(model)
        if slug:
            sheet[slug] = price
    if stamp is not None:
        _cache = (stamp[0], stamp[1], time.monotonic(), sheet)
    return sheet


__all__ = [
    "DEFAULT_OVERRIDES_PATH",
    "OVERRIDES_ENV",
    "clear_overrides",
    "effective_sheet",
    "load_overrides",
    "resolve_overrides_path",
    "save_overrides",
]
