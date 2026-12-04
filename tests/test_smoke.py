from __future__ import annotations

import switchboard
from switchboard.cli import build_parser, main


def test_version_is_set():
    assert switchboard.__version__


def test_cli_parses_probe():
    args = build_parser().parse_args(["probe", "--out", "x.json"])
    assert args.cmd == "probe"
    assert args.out == "x.json"


def test_cli_stub_exits_nonzero():
    assert main(["probe"]) != 0
    assert main(["serve"]) != 0


def test_cli_no_command_prints_help(capsys):
    assert main([]) == 0
    assert "adaptive LLM switchboard" in capsys.readouterr().out
