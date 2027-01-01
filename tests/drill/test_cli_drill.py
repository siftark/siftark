"""clipctl drill 子命令冒烟：成功退出码 0 + DRILL_REPORT JSON 行；失败退出码 1。"""

from __future__ import annotations

import json
import re

from siftark.cli import main


def test_cli_drill_success(library, capsys):
    base = library.root.parent / "drill-archives"
    assert main(["drill", "--root", str(library.root), "--backup-base", str(base)]) == 0
    out = capsys.readouterr().out
    assert "备份目录:" in out and "恢复目录:" in out
    assert "[OK  ] backup:" in out
    assert "[OK  ] restore:" in out
    assert "[OK  ] rebuild_index:" in out
    assert "[OK  ] verify_offline:" in out

    match = re.search(r"^DRILL_REPORT (\{.*\})$", out, flags=re.MULTILINE)
    assert match, out
    payload = json.loads(match.group(1))
    assert payload["all_ok"] is True
    assert payload["library_root"] == str(library.root)
    assert payload["backup_path"] and payload["backup_path"].startswith(str(base))
    assert [step["name"] for step in payload["steps"]] == [
        "backup",
        "restore",
        "rebuild_index",
        "verify_offline",
    ]

    backups = list(base.glob("web-clips-backup-*"))
    assert len(backups) == 1 and (backups[0] / "catalog.sqlite").is_file()


def test_cli_drill_failure_exit_code(tmp_path, capsys):
    not_a_library = tmp_path / "nolib"
    not_a_library.mkdir()
    base = tmp_path / "base"
    assert main(["drill", "--root", str(not_a_library), "--backup-base", str(base)]) == 1
    captured = capsys.readouterr()
    assert "[FAIL] backup:" in captured.out
    assert "演练失败" in captured.err

    match = re.search(r"^DRILL_REPORT (\{.*\})$", captured.out, flags=re.MULTILINE)
    assert match
    assert json.loads(match.group(1))["all_ok"] is False


def test_cli_drill_keep_restore_dir_flag(library, capsys):
    base = library.root.parent / "keep-archives"
    rc = main(
        [
            "drill",
            "--root",
            str(library.root),
            "--backup-base",
            str(base),
            "--keep-restore-dir",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "保留供人工查看" in out
    restores = list(base.glob("restore-drill-*"))
    assert len(restores) == 1 and (restores[0] / "catalog.sqlite").is_file()
