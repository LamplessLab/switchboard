"""CLI: ``switchboard keys issue|list|revoke`` against a config with ``auth.keys_file``."""

from __future__ import annotations

import json
from pathlib import Path

from switchboard.cli import main


def _config(tmp_path: Path) -> Path:
    cfg = tmp_path / "sb.yaml"
    cfg.write_text(
        "providers:\n"
        "  - name: p\n"
        "    base_url: http://127.0.0.1:1/v1\n"
        "    api_key: k\n"
        "    cost_tier: free\n"
        "    kind: openai\n"
        "    models:\n"
        "      - name: m\n"
        "        capabilities: [text]\n"
        "auth:\n"
        "  mode: keys\n"
        f"  keys_file: {tmp_path / 'keys.db'}\n"
    )
    return cfg


def test_keys_issue_list_revoke(tmp_path: Path, capsys) -> None:
    cfg = _config(tmp_path)

    assert main(["keys", "issue", "alice", "--config", str(cfg), "--key-id", "alice-1"]) == 0
    issued = json.loads(capsys.readouterr().out)
    assert issued["ok"] is True
    assert issued["key_id"] == "alice-1"
    assert issued["user_id"] == "alice"
    assert issued["plaintext"]

    assert main(["keys", "list", "--config", str(cfg)]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["key_id"] for row in rows] == ["alice-1"]
    assert rows[0]["revoked"] is False

    assert main(["keys", "revoke", "alice-1", "--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"ok": True, "action": "revoke", "key_id": "alice-1"}

    assert main(["keys", "list", "--config", str(cfg)]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["revoked"] is True


def test_keys_issue_without_keys_file_fails(tmp_path: Path, capsys) -> None:
    cfg = tmp_path / "sb.yaml"
    cfg.write_text("providers: []\n")
    assert main(["keys", "issue", "alice", "--config", str(cfg)]) == 2
    assert "auth.keys_file" in capsys.readouterr().err


def test_keys_issue_duplicate_id_errors(tmp_path: Path, capsys) -> None:
    cfg = _config(tmp_path)
    assert main(["keys", "issue", "alice", "--config", str(cfg), "--key-id", "dup"]) == 0
    capsys.readouterr()
    assert main(["keys", "issue", "bob", "--config", str(cfg), "--key-id", "dup"]) == 2
    capsys.readouterr()


def test_keys_issue_human_output(tmp_path: Path, capsys) -> None:
    cfg = _config(tmp_path)
    assert main(["keys", "issue", "alice", "--config", str(cfg), "--human"]) == 0
    out = capsys.readouterr().out
    assert "plaintext:" in out
    assert "shown once" in out
