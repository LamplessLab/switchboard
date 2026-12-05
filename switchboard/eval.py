"""PLAN 7.3 — the nightly eval job.

The eval job reads the routing log (a JSONL file of routing facts),
aggregates the per-class routing statistics, compares them against the
static direct baseline, and writes a Markdown report under ``reports/``
(``reports/eval-<date>.md``).

Design rules:

* **Malformed log lines are skipped, not fatal.** A line that is not JSON,
  not a JSON object, or missing/invalid required fields is skipped and
  counted; the eval still writes a report from the valid entries.
* **The baseline is static and configurable.** Per-class baseline
  ``latency_ms``/``cost_usd`` come from the config's optional
  ``direct_baseline`` field, or from :data:`DEFAULT_BASELINE`.
* **Aggregation is pure.** ``aggregate`` is a pure function over parsed
  entries; the report is rendered from the aggregated stats.
* **Fail closed on config.** A config that exists but cannot be read or
  does not carry a valid ``direct_baseline`` is a hard error.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import yaml

from switchboard.providers import CAPABILITY_CLASSES
from switchboard.routing_log import OUTCOMES

DEFAULT_LOG = Path("data/routing_log.jsonl")
DEFAULT_REPORT_DIR = Path("reports")
DEFAULT_GOLDEN_DIR = Path("evals")
BASELINE_FIELD = "direct_baseline"


class EvalError(ValueError):
    """A hard eval failure: missing log, unreadable or invalid config."""


class EvalLogError(ValueError):
    """One routing-log line is malformed; it is skipped, never fatal."""


@dataclass(frozen=True)
class LogEntry:
    """One parsed routing-log line.

    ``id``, ``ts`` and ``request_id`` are optional; the fields the
    aggregation needs (``klass``, ``chosen_provider``, ``latency_ms``,
    ``cost_usd``, ``outcome``) are required. ``fallback_chain`` is the
    list of providers tried, in order; an entry used a fallback when
    more than one provider was tried.
    """

    klass: str
    chosen_provider: str
    latency_ms: float
    cost_usd: float
    outcome: str
    id: int | None = None
    ts: float | None = None
    request_id: str | None = None
    fallback_chain: tuple[str, ...] = ()
    quality: float | None = None


@dataclass(frozen=True)
class Baseline:
    """Static direct-baseline numbers for one capability class."""

    latency_ms: float
    cost_usd: float
    quality: float | None = None


@dataclass(frozen=True)
class ClassStats:
    """Aggregated routing statistics for one capability class."""

    klass: str
    count: int
    success_rate: float
    avg_latency_ms: float
    avg_cost_usd: float
    fallback_rate: float
    avg_quality: float | None


# Sane direct-call defaults (latency_ms, cost_usd) per capability class.
# Override any class via the config's optional ``direct_baseline`` field.
DEFAULT_BASELINE: dict[str, Baseline] = {
    "default": Baseline(latency_ms=1.5, cost_usd=0.0005),
    "fast": Baseline(latency_ms=0.5, cost_usd=0.0001),
    "long": Baseline(latency_ms=10.0, cost_usd=0.02),
    "text": Baseline(latency_ms=2.0, cost_usd=0.001),
    "vision": Baseline(latency_ms=4.0, cost_usd=0.004),
}


def _as_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvalLogError(f"{label} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise EvalLogError(f"{label} must be finite, got {value!r}")
    return number


def parse_entry(raw: object) -> LogEntry:
    """Parse one routing-log mapping, or raise :class:`EvalLogError`.

    A line is valid when it is a mapping whose ``klass`` is a capability
    class, ``chosen_provider`` is a non-empty string, ``latency_ms`` and
    ``cost_usd`` are finite non-negative numbers, and ``outcome`` is one
    of :data:`switchboard.routing_log.OUTCOMES`. ``id``, ``ts``,
    ``request_id``, ``fallback_chain`` and ``quality`` are optional.
    """
    if not isinstance(raw, Mapping):
        raise EvalLogError(f"log entry must be a JSON object, got {type(raw).__name__}")
    data: Mapping[str, object] = raw

    klass = data.get("klass")
    if not isinstance(klass, str) or klass not in CAPABILITY_CLASSES:
        raise EvalLogError(
            f"klass: unknown capability class {klass!r}; allowed: {sorted(CAPABILITY_CLASSES)}"
        )

    chosen_provider = data.get("chosen_provider")
    if not isinstance(chosen_provider, str) or not chosen_provider.strip():
        raise EvalLogError(f"chosen_provider must be a non-empty string, got {chosen_provider!r}")

    latency_ms = _as_number(data.get("latency_ms"), "latency_ms")
    if latency_ms < 0.0:
        raise EvalLogError(f"latency_ms must not be negative, got {latency_ms!r}")
    cost_usd = _as_number(data.get("cost_usd"), "cost_usd")
    if cost_usd < 0.0:
        raise EvalLogError(f"cost_usd must not be negative, got {cost_usd!r}")

    outcome = data.get("outcome")
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise EvalLogError(f"outcome: unknown outcome {outcome!r}; allowed: {sorted(OUTCOMES)}")

    raw_id = data.get("id")
    if raw_id is not None and (isinstance(raw_id, bool) or not isinstance(raw_id, int)):
        raise EvalLogError(f"id must be an integer, got {raw_id!r}")

    raw_ts = data.get("ts")
    ts = None if raw_ts is None else _as_number(raw_ts, "ts")

    request_id = data.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
        raise EvalLogError(f"request_id must be a non-empty string, got {request_id!r}")

    raw_chain = data.get("fallback_chain")
    fallback_chain: tuple[str, ...] = ()
    if raw_chain is not None:
        if not isinstance(raw_chain, list):
            raise EvalLogError(f"fallback_chain must be a list, got {type(raw_chain).__name__}")
        chain_items: list[str] = []
        for index, item in enumerate(raw_chain):
            if not isinstance(item, str) or not item.strip():
                raise EvalLogError(
                    f"fallback_chain[{index}] must be a non-empty string, got {item!r}"
                )
            chain_items.append(item)
        fallback_chain = tuple(chain_items)

    raw_quality = data.get("quality")
    quality = None if raw_quality is None else _as_number(raw_quality, "quality")
    if quality is not None and not 0.0 <= quality <= 1.0:
        raise EvalLogError(f"quality must be between 0 and 1, got {quality!r}")

    return LogEntry(
        klass=klass,
        chosen_provider=chosen_provider,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        outcome=outcome,
        id=raw_id,
        ts=ts,
        request_id=request_id,
        fallback_chain=fallback_chain,
        quality=quality,
    )


def load_entries(path: Path | str) -> tuple[list[LogEntry], int]:
    """Read a JSONL routing log; return ``(entries, skipped_count)``.

    A line is skipped (and counted) when it is not JSON, not a JSON
    object, or fails :func:`parse_entry`. Blank lines are ignored.
    """
    log_path = Path(path)
    try:
        text = log_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EvalError(f"cannot read routing log {log_path}: {exc}") from exc
    entries: list[LogEntry] = []
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        try:
            entry = parse_entry(raw)
        except EvalLogError:
            skipped += 1
            continue
        entries.append(entry)
    return entries, skipped


def _class_stats(klass: str, bucket: list[LogEntry]) -> ClassStats:
    count = len(bucket)
    ok_count = sum(1 for entry in bucket if entry.outcome == "ok")
    latency_sum = sum(entry.latency_ms for entry in bucket)
    cost_sum = sum(entry.cost_usd for entry in bucket)
    fallback_count = sum(1 for entry in bucket if len(entry.fallback_chain) > 1)
    quality_values = [entry.quality for entry in bucket if entry.quality is not None]
    return ClassStats(
        klass=klass,
        count=count,
        success_rate=ok_count / count,
        avg_latency_ms=latency_sum / count,
        avg_cost_usd=cost_sum / count,
        fallback_rate=fallback_count / count,
        avg_quality=(sum(quality_values) / len(quality_values)) if quality_values else None,
    )


def aggregate(entries: Iterable[LogEntry]) -> dict[str, ClassStats]:
    """Aggregate parsed entries per capability class.

    Only classes with at least one valid entry appear in the result.
    """
    buckets: dict[str, list[LogEntry]] = {}
    for entry in entries:
        buckets.setdefault(entry.klass, []).append(entry)
    return {klass: _class_stats(klass, buckets[klass]) for klass in sorted(buckets)}


def _baseline_number(spec: Mapping[str, object], key: str, where: str) -> float:
    value = spec.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvalError(f"{where}.{key} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number < 0.0:
        raise EvalError(f"{where}.{key} must be a finite non-negative number, got {value!r}")
    return number


def _baseline_quality(spec: Mapping[str, object], where: str) -> float | None:
    value = spec.get("quality")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvalError(f"{where}.quality must be a number, got {value!r}")
    quality = float(value)
    if not math.isfinite(quality) or not 0.0 <= quality <= 1.0:
        raise EvalError(f"{where}.quality must be between 0 and 1, got {value!r}")
    return quality


def baseline_from_config(raw: Mapping[str, object]) -> dict[str, Baseline]:
    """Extract the optional top-level ``direct_baseline`` mapping.

    Every capability class keeps its :data:`DEFAULT_BASELINE` value unless
    the config overrides it.
    """
    overrides = raw.get(BASELINE_FIELD)
    if overrides is None:
        return dict(DEFAULT_BASELINE)
    if not isinstance(overrides, Mapping):
        raise EvalError(f"{BASELINE_FIELD} must be a mapping of capability class -> baseline")
    result = dict(DEFAULT_BASELINE)
    for klass, spec in overrides.items():
        if not isinstance(klass, str) or klass not in CAPABILITY_CLASSES:
            raise EvalError(f"{BASELINE_FIELD}: unknown capability class {klass!r}")
        if not isinstance(spec, Mapping):
            raise EvalError(f"{BASELINE_FIELD}.{klass} must be a mapping")
        unknown = set(spec) - {"latency_ms", "cost_usd", "quality"}
        if unknown:
            raise EvalError(f"{BASELINE_FIELD}.{klass}: unknown field(s) {sorted(unknown)}")
        if "latency_ms" not in spec or "cost_usd" not in spec:
            raise EvalError(f"{BASELINE_FIELD}.{klass}: latency_ms and cost_usd are required")
        where = f"{BASELINE_FIELD}.{klass}"
        result[klass] = Baseline(
            latency_ms=_baseline_number(spec, "latency_ms", where),
            cost_usd=_baseline_number(spec, "cost_usd", where),
            quality=_baseline_quality(spec, where),
        )
    return result


def load_baseline(path: Path | str | None) -> dict[str, Baseline]:
    """Load the baseline from a config file, or return the defaults."""
    if path is None:
        return dict(DEFAULT_BASELINE)
    config_path = Path(path)
    if not config_path.is_file():
        raise EvalError(f"config not found: {config_path}")
    try:
        raw: object = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise EvalError(f"cannot read config {config_path}: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise EvalError(f"config must be a mapping, got {type(raw).__name__}")
    return baseline_from_config(raw)


def load_golden_counts(golden_dir: Path | str | None) -> dict[str, int]:
    """Count non-empty prompt lines per capability class.

    A class whose ``<golden_dir>/<class>.txt`` is missing (or unreadable)
    is simply absent from the result.
    """
    if golden_dir is None:
        return {}
    root = Path(golden_dir)
    counts: dict[str, int] = {}
    for klass in sorted(CAPABILITY_CLASSES):
        path = root / f"{klass}.txt"
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        counts[klass] = sum(1 for line in text.splitlines() if line.strip())
    return counts


def _fmt(value: float) -> str:
    return f"{value:g}"


def format_report(
    *,
    run_date: date,
    log_path: Path,
    config_path: Path | None,
    skipped: int,
    stats: Mapping[str, ClassStats],
    golden: Mapping[str, int],
    baseline: Mapping[str, Baseline],
) -> str:
    """Render the Markdown report."""
    lines: list[str] = []
    lines.append("# switchboard nightly eval")
    lines.append("")
    lines.append(f"Run date: {run_date.isoformat()}")
    lines.append("")
    lines.append("## Inputs")
    lines.append("")
    lines.append(f"- log: {log_path}")
    if config_path is None:
        lines.append("- config: none (defaults)")
    else:
        lines.append(f"- config: {config_path}")
    lines.append(f"- malformed log lines skipped: {skipped}")
    lines.append("")
    lines.append("## Per-class stats (routing log)")
    lines.append("")
    lines.append(
        "| class | requests | success rate | avg latency (ms) | avg cost (USD) | fallback rate |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
    for klass in sorted(stats):
        entry = stats[klass]
        lines.append(
            f"| {klass} | {entry.count} | {_fmt(entry.success_rate)} | "
            f"{_fmt(entry.avg_latency_ms)} | {_fmt(entry.avg_cost_usd)} | "
            f"{_fmt(entry.fallback_rate)} |"
        )
    lines.append("")
    lines.append("## Delta vs direct baseline")
    lines.append("")
    lines.append(
        "| class | avg latency (ms) | baseline (ms) | delta (ms) | "
        "avg cost (USD) | baseline (USD) | delta (USD) |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for klass in sorted(stats):
        entry = stats[klass]
        base = baseline[klass]
        latency_delta = entry.avg_latency_ms - base.latency_ms
        cost_delta = entry.avg_cost_usd - base.cost_usd
        lines.append(
            f"| {klass} | {_fmt(entry.avg_latency_ms)} | {_fmt(base.latency_ms)} | "
            f"{_fmt(latency_delta)} | {_fmt(entry.avg_cost_usd)} | {_fmt(base.cost_usd)} | "
            f"{_fmt(cost_delta)} |"
        )
    lines.append("")
    lines.append("## Golden set")
    lines.append("")
    lines.append("| class | prompts |")
    lines.append("| --- | ---: |")
    for klass in sorted(CAPABILITY_CLASSES):
        count = golden.get(klass)
        lines.append(f"| {klass} | {count if count is not None else 'n/a'} |")
    lines.append("")
    return "\n".join(lines)


def run(
    log_path: Path | str,
    *,
    config_path: Path | str | None = None,
    report_dir: Path | str | None = None,
    golden_dir: Path | str | None = None,
    today: Callable[[], date] | None = None,
) -> Path:
    """Run the eval job; return the report path.

    Hard failures (missing log, unusable config) raise :class:`EvalError`.
    Malformed log lines are skipped, never fatal.
    """
    log = Path(log_path)
    if not log.is_file():
        raise EvalError(f"routing log not found: {log}")
    baseline = load_baseline(config_path)
    entries, skipped = load_entries(log)
    stats = aggregate(entries)
    golden = load_golden_counts(golden_dir)
    run_date = today() if today is not None else date.today()
    target_dir = Path(report_dir) if report_dir is not None else DEFAULT_REPORT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    report_path = target_dir / f"eval-{run_date.isoformat()}.md"
    report_path.write_text(
        format_report(
            run_date=run_date,
            log_path=log,
            config_path=Path(config_path) if config_path is not None else None,
            skipped=skipped,
            stats=stats,
            golden=golden,
            baseline=baseline,
        ),
        encoding="utf-8",
    )
    return report_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="switchboard.eval",
        description="PLAN 7.3 nightly eval job: routing-log aggregation vs direct baseline",
    )
    parser.add_argument(
        "log",
        nargs="?",
        default=str(DEFAULT_LOG),
        help="routing log JSONL (default: %(default)s)",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="switchboard config; an optional top-level direct_baseline overrides defaults",
    )
    parser.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR))
    parser.add_argument("--golden-dir", default=str(DEFAULT_GOLDEN_DIR))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report_path = run(
            args.log,
            config_path=args.config,
            report_dir=args.report_dir,
            golden_dir=args.golden_dir,
        )
    except (EvalError, OSError) as error:
        print(f"eval: FAIL: {error}", file=sys.stderr)
        return 1
    print(f"eval: report written to {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BASELINE_FIELD",
    "DEFAULT_BASELINE",
    "DEFAULT_GOLDEN_DIR",
    "DEFAULT_LOG",
    "DEFAULT_REPORT_DIR",
    "Baseline",
    "ClassStats",
    "EvalError",
    "EvalLogError",
    "LogEntry",
    "aggregate",
    "baseline_from_config",
    "format_report",
    "load_baseline",
    "load_entries",
    "load_golden_counts",
    "main",
    "parse_entry",
    "run",
]
