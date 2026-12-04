"""PLAN 3.1 — golden-set runner.

A deterministic, offline validator for the prompt files in ``evals/``.

Given a directory of prompt files (one file per capability class, named
``<class>.txt``), it checks two things and fails closed on either:

1. **Coverage.** Every class in :data:`switchboard.providers.CAPABILITY_CLASSES`
   has a prompt file. A missing class is a failure — the golden set must cover
   the whole routing vocabulary, not just the classes someone remembered.
2. **Count.** Each class has at least :data:`MIN_PROMPTS` prompts (and no more
   than :data:`MAX_PROMPTS`, the PLAN's 20-30 band).
3. **Content.** Every prompt is non-empty text after stripping whitespace.

No LLM calls, no network, no clock, no randomness, no secrets: the same
directory always produces the same verdict. The runner is a plain script so it
can run from cron or CI without importing the server; it only imports the
capability-class vocabulary from :mod:`switchboard.providers`.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

from switchboard.providers import CAPABILITY_CLASSES

MIN_PROMPTS = 20
MAX_PROMPTS = 30

PROMPT_SUFFIX = ".txt"


class GoldenSetError(ValueError):
    """The golden set is missing a class, short a class, or has empty prompts."""


@dataclass(frozen=True)
class ClassReport:
    """The verdict for one capability class."""

    capability: str
    count: int
    empty: tuple[int, ...] = ()
    present: bool = True

    @property
    def ok(self) -> bool:
        return self.present and MIN_PROMPTS <= self.count <= MAX_PROMPTS and not self.empty


@dataclass(frozen=True)
class Report:
    """The whole-directory verdict: one entry per capability class."""

    classes: tuple[ClassReport, ...]
    root: Path
    problems: tuple[str, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return not self.problems


def _read_prompts(path: Path) -> tuple[list[str], tuple[int, ...]]:
    """Return (non-empty prompts, 1-based line numbers that were empty)."""
    prompts: list[str] = []
    empty: list[int] = []
    for index, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = raw.strip()
        if text:
            prompts.append(text)
        else:
            empty.append(index)
    return prompts, tuple(empty)


def validate(directory: Path | str) -> Report:
    """Validate every class's prompt file under ``directory``.

    Fail closed: a class with no file, fewer than ``MIN_PROMPTS`` prompts, more
    than ``MAX_PROMPTS``, or any empty prompt line makes the report not ok.
    """
    root = Path(directory)
    classes: list[ClassReport] = []
    problems: list[str] = []

    if not root.is_dir():
        raise GoldenSetError(f"golden-set directory not found: {root}")

    for capability in sorted(CAPABILITY_CLASSES):
        path = root / f"{capability}{PROMPT_SUFFIX}"
        if not path.is_file():
            classes.append(ClassReport(capability, 0, present=False))
            problems.append(f"{capability}: missing prompt file {path.name}")
            continue
        prompts, empty = _read_prompts(path)
        report = ClassReport(capability, len(prompts), empty)
        classes.append(report)
        if len(prompts) < MIN_PROMPTS:
            problems.append(f"{capability}: {len(prompts)} prompts, need at least {MIN_PROMPTS}")
        if len(prompts) > MAX_PROMPTS:
            problems.append(f"{capability}: {len(prompts)} prompts, at most {MAX_PROMPTS} allowed")
        if empty:
            problems.append(f"{capability}: empty prompt line(s) {list(empty)}")

    return Report(tuple(classes), root, tuple(problems))


def format_report(report: Report) -> str:
    """A human-readable, deterministic summary of a report."""
    lines = [f"golden set: {report.root}"]
    for entry in report.classes:
        state = "ok" if entry.ok else "FAIL"
        lines.append(f"  {entry.capability:<8} {entry.count:>2} prompts  {state}")
    if report.problems:
        lines.append("problems:")
        lines.extend(f"  - {problem}" for problem in report.problems)
    else:
        lines.append("all classes covered")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate the switchboard golden set.")
    parser.add_argument(
        "directory",
        nargs="?",
        default=str(Path(__file__).resolve().parent),
        help="directory of <class>.txt prompt files (default: this script's directory)",
    )
    args = parser.parse_args(argv)

    try:
        report = validate(args.directory)
    except GoldenSetError as error:
        print(f"golden set: FAIL\n  - {error}", file=sys.stderr)
        return 1

    print(format_report(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
