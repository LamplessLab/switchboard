"""PLAN 7.3 — eval job tests.

Table-driven and deterministic: sample JSONL logs in a tmp_path, an
injected report date, no network, no wall clock, no module state.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from switchboard.eval import (
    DEFAULT_BASELINE,
    Baseline,
    EvalError,
    EvalLogError,
    LogEntry,
    aggregate,
    baseline_from_config,
    format_report,
    load_baseline,
    load_entries,
    load_golden_counts,
    main,
    parse_entry,
    run,
)
from switchboard.providers import CAPABILITY_CLASSES

FIXED_DATE = date(2026, 12, 5)
CONFIG_TEXT = "direct_baseline:\n  text:\n    latency_ms: 150.0\n    cost_usd: 0.0015\n"
FALLBACK = ["a", "b"]

BASE_RECORD: dict[str, Any] = {
    "id": 1,
    "klass": "text",
    "chosen_provider": "prov-a",
    "latency_ms": 100.0,
    "cost_usd": 0.001,
    "outcome": "ok",
    "fallback_chain": ["prov-a"],
}


def _raw(**overrides: Any) -> dict[str, Any]:
    record = dict(BASE_RECORD)
    record.update(overrides)
    return record


def _line(**overrides: Any) -> str:
    return json.dumps(_raw(**overrides))


def _write_log(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "routing_log.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _sample_records() -> list[dict[str, Any]]:
    return [
        _raw(),
        _raw(id=2, latency_ms=300.0, cost_usd=0.003, outcome="error", fallback_chain=FALLBACK),
        _raw(id=3, klass="vision", latency_ms=50.0, cost_usd=0.01),
        _raw(
            id=4,
            klass="vision",
            latency_ms=60.0,
            cost_usd=0.02,
            outcome="denied",
            fallback_chain=FALLBACK,
        ),
    ]


SAMPLE = [json.dumps(record) for record in _sample_records()]

BAD_LINES = [
    "this is not json",
    json.dumps(["a", "b"]),
    json.dumps(_raw(klass="nope")),
    json.dumps(_raw(latency_ms="fast")),
    json.dumps(_raw(outcome="maybe")),
]


def test_aggregation_on_sample_log(tmp_path: Path) -> None:
    log = _write_log(tmp_path, SAMPLE)
    entries, skipped = load_entries(log)
    assert skipped == 0
    assert len(entries) == 4
    stats = aggregate(entries)
    assert set(stats) == {"text", "vision"}
    text = stats["text"]
    assert text.count == 2
    assert text.success_rate == pytest.approx(0.5)
    assert text.avg_latency_ms == pytest.approx(200.0)
    assert text.avg_cost_usd == pytest.approx(0.002)
    assert text.fallback_rate == pytest.approx(0.5)
    vision = stats["vision"]
    assert vision.count == 2
    assert vision.success_rate == pytest.approx(0.5)
    assert vision.avg_latency_ms == pytest.approx(55.0)
    assert vision.avg_cost_usd == pytest.approx(0.015)
    assert vision.fallback_rate == pytest.approx(0.5)


def test_default_baseline_is_used_when_config_has_none() -> None:
    baseline = load_baseline(None)
    assert set(baseline) == set(CAPABILITY_CLASSES)
    assert baseline["text"] == Baseline(latency_ms=2.0, cost_usd=0.001)
    assert baseline_from_config({}) == baseline


def test_baseline_comparison_math(tmp_path: Path) -> None:
    config = tmp_path / "switchboard.yaml"
    config.write_text(CONFIG_TEXT, encoding="utf-8")
    log = _write_log(tmp_path, SAMPLE)
    baseline = load_baseline(config)
    assert baseline["text"] == Baseline(latency_ms=150.0, cost_usd=0.0015)
    entries, _ = load_entries(log)
    stats = aggregate(entries)
    text = stats["text"]
    base = baseline["text"]
    assert text.avg_latency_ms - base.latency_ms == pytest.approx(50.0)
    assert text.avg_cost_usd - base.cost_usd == pytest.approx(0.0005)
    report = format_report(
        run_date=FIXED_DATE,
        log_path=log,
        config_path=config,
        skipped=0,
        stats=stats,
        golden={},
        baseline=baseline,
    )
    assert "| text | 200 | 150 | 50 | 0.002 | 0.0015 | 0.0005 |" in report


def test_baseline_from_config_override_keeps_other_classes() -> None:
    raw: dict[str, object] = {
        "direct_baseline": {"text": {"latency_ms": 1.5, "cost_usd": 0.002, "quality": 0.9}}
    }
    baseline = baseline_from_config(raw)
    assert baseline["text"] == Baseline(latency_ms=1.5, cost_usd=0.002, quality=0.9)
    assert baseline["vision"] == DEFAULT_BASELINE["vision"]


def test_baseline_from_config_rejects_bad_input() -> None:
    bad = {"direct_baseline": {"text": {"latency_ms": 1.0, "cost_usd": 0.0, "extra": 1}}}
    with pytest.raises(EvalError):
        baseline_from_config(bad)
    with pytest.raises(EvalError):
        baseline_from_config({"direct_baseline": {"text": {"latency_ms": 1.0}}})
    with pytest.raises(EvalError):
        baseline_from_config({"direct_baseline": {"text": {"latency_ms": -1.0, "cost_usd": 0.0}}})
    with pytest.raises(EvalError):
        baseline_from_config({"direct_baseline": {"nope": {"latency_ms": 1.0, "cost_usd": 0.0}}})


def test_report_file_written(tmp_path: Path) -> None:
    log = _write_log(tmp_path, SAMPLE)
    golden_dir = tmp_path / "golden"
    golden_dir.mkdir()
    (golden_dir / "text.txt").write_text("p1\np2\np3\n", encoding="utf-8")
    report_path = run(
        log,
        report_dir=tmp_path / "reports",
        golden_dir=golden_dir,
        today=lambda: FIXED_DATE,
    )
    assert report_path == tmp_path / "reports" / "eval-2026-12-05.md"
    content = report_path.read_text(encoding="utf-8")
    assert "# switchboard nightly eval" in content
    assert "Run date: 2026-12-05" in content
    assert "| text | 2 | 0.5 | 200 | 0.002 | 0.5 |" in content
    assert "| text | 3 |" in content
    assert "| default | n/a |" in content


def test_malformed_lines_are_skipped_not_fatal(tmp_path: Path) -> None:
    log = _write_log(tmp_path, [*BAD_LINES, _line()])
    entries, skipped = load_entries(log)
    assert skipped == len(BAD_LINES)
    assert len(entries) == 1
    report_path = run(log, report_dir=tmp_path / "reports")
    assert report_path.is_file()
    content = report_path.read_text(encoding="utf-8")
    assert "malformed log lines skipped: 5" in content


def test_blank_lines_are_ignored(tmp_path: Path) -> None:
    log = _write_log(tmp_path, ["", _line(), "   "])
    entries, skipped = load_entries(log)
    assert len(entries) == 1
    assert skipped == 0


def test_parse_entry_rejects_malformed() -> None:
    with pytest.raises(EvalLogError):
        parse_entry("not a mapping")
    with pytest.raises(EvalLogError):
        parse_entry(_raw(klass="nope"))
    with pytest.raises(EvalLogError):
        parse_entry(_raw(chosen_provider=""))
    with pytest.raises(EvalLogError):
        parse_entry(_raw(latency_ms=-1.0))
    with pytest.raises(EvalLogError):
        parse_entry(_raw(outcome="weird"))
    with pytest.raises(EvalLogError):
        parse_entry(_raw(id="x"))
    with pytest.raises(EvalLogError):
        parse_entry(_raw(quality=1.5))
    with pytest.raises(EvalLogError):
        parse_entry(_raw(fallback_chain="prov-a"))


def test_parse_entry_accepts_full_entry() -> None:
    entry = parse_entry(
        {
            "id": 7,
            "ts": 1_700_000_000.0,
            "klass": "text",
            "chosen_provider": "a",
            "latency_ms": 1.5,
            "cost_usd": 0.001,
            "outcome": "ok",
            "request_id": "r1",
            "fallback_chain": ["a", "b"],
            "quality": 0.9,
        }
    )
    assert entry == LogEntry(
        klass="text",
        chosen_provider="a",
        latency_ms=1.5,
        cost_usd=0.001,
        outcome="ok",
        id=7,
        ts=1_700_000_000.0,
        request_id="r1",
        fallback_chain=("a", "b"),
        quality=0.9,
    )


def test_quality_is_averaged_per_class() -> None:
    entries = [
        parse_entry(_raw(latency_ms=1.0, cost_usd=0.0, quality=0.5)),
        parse_entry(_raw(latency_ms=2.0, cost_usd=0.0, quality=1.0)),
    ]
    stats = aggregate(entries)
    assert stats["text"].avg_quality == pytest.approx(0.75)


def test_load_golden_counts(tmp_path: Path) -> None:
    golden = tmp_path / "golden"
    golden.mkdir()
    (golden / "text.txt").write_text("a\nb\n\nc\n", encoding="utf-8")
    counts = load_golden_counts(golden)
    assert counts == {"text": 3}


def test_run_missing_log_raises(tmp_path: Path) -> None:
    with pytest.raises(EvalError):
        run(tmp_path / "missing.jsonl")


def test_main_returns_zero_with_malformed_lines(tmp_path: Path) -> None:
    log = _write_log(tmp_path, [*BAD_LINES, _line()])
    assert main([str(log), "--report-dir", str(tmp_path / "reports")]) == 0


def test_main_returns_nonzero_on_missing_log(tmp_path: Path) -> None:
    assert main([str(tmp_path / "missing.jsonl")]) == 1


def test_nightly_eval_script_runs_the_eval_job() -> None:
    script = Path(__file__).resolve().parent.parent / "scripts" / "nightly_eval.sh"
    assert script.is_file()
    assert script.stat().st_mode & 0o111
    text = script.read_text(encoding="utf-8")
    assert "-m switchboard.eval" in text
