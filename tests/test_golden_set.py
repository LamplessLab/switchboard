"""PLAN 3.1 — golden-set runner tests.

Table-driven and deterministic: every case builds a throwaway directory of
prompt files in a tmp_path, no network, no clock, no randomness. The shipped
``evals/`` directory is also validated as a real fixture, so a class that loses
its prompt file fails the suite rather than silently passing.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from switchboard.providers import CAPABILITY_CLASSES


def _load_runner() -> ModuleType:
    path = Path(__file__).resolve().parent.parent / "evals" / "run_golden_set.py"
    spec = importlib.util.spec_from_file_location("golden_set_runner", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["golden_set_runner"] = module
    spec.loader.exec_module(module)
    return module


runner = _load_runner()


def _write(directory: Path, capability: str, count: int, *, empty_lines: int = 0) -> None:
    lines = [f"{capability} prompt number {index}" for index in range(1, count + 1)]
    lines.extend([""] * empty_lines)
    (directory / f"{capability}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _fill(directory: Path, count: int = 24) -> None:
    for capability in CAPABILITY_CLASSES:
        _write(directory, capability, count)


def test_shipped_eval_directory_is_green():
    evals = Path(__file__).resolve().parent.parent / "evals"
    report = runner.validate(evals)
    assert report.ok, runner.format_report(report)
    assert {entry.capability for entry in report.classes} == set(CAPABILITY_CLASSES)


def test_all_classes_present_and_counted(tmp_path: Path):
    _fill(tmp_path, count=25)
    report = runner.validate(tmp_path)
    assert report.ok
    assert all(entry.count == 25 for entry in report.classes)


def test_missing_class_fails_closed(tmp_path: Path):
    _fill(tmp_path)
    (tmp_path / "vision.txt").unlink()
    report = runner.validate(tmp_path)
    assert not report.ok
    assert any("vision" in problem and "missing" in problem for problem in report.problems)
    vision = next(entry for entry in report.classes if entry.capability == "vision")
    assert not vision.present
    assert not vision.ok


def test_short_class_fails_closed(tmp_path: Path):
    _fill(tmp_path)
    _write(tmp_path, "text", count=runner.MIN_PROMPTS - 1)
    report = runner.validate(tmp_path)
    assert not report.ok
    assert any("text" in problem and "need at least" in problem for problem in report.problems)


def test_over_max_class_fails_closed(tmp_path: Path):
    _fill(tmp_path)
    _write(tmp_path, "fast", count=runner.MAX_PROMPTS + 1)
    report = runner.validate(tmp_path)
    assert not report.ok
    assert any("fast" in problem and "at most" in problem for problem in report.problems)


def test_empty_prompt_line_fails_closed(tmp_path: Path):
    _fill(tmp_path)
    _write(tmp_path, "long", count=24, empty_lines=2)
    report = runner.validate(tmp_path)
    assert not report.ok
    long_report = next(entry for entry in report.classes if entry.capability == "long")
    assert long_report.empty == (25, 26)
    assert not long_report.ok


def test_boundary_counts_are_ok(tmp_path: Path):
    _write(tmp_path, "text", count=runner.MIN_PROMPTS)
    for capability in CAPABILITY_CLASSES - {"text"}:
        _write(tmp_path, capability, count=runner.MAX_PROMPTS)
    report = runner.validate(tmp_path)
    assert report.ok, runner.format_report(report)


def test_missing_directory_raises(tmp_path: Path):
    with pytest.raises(runner.GoldenSetError):
        runner.validate(tmp_path / "nope")


def test_main_returns_zero_on_green(tmp_path: Path):
    _fill(tmp_path)
    assert runner.main([str(tmp_path)]) == 0


def test_main_returns_one_on_failure(tmp_path: Path):
    _fill(tmp_path)
    (tmp_path / "default.txt").unlink()
    assert runner.main([str(tmp_path)]) == 1
