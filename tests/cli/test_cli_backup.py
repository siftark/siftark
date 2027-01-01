"""R02-T19 CLI 备份三命令测试：backup / restore-check / restore-backup。

全部离线：tmp 假库根 + 显式 --dest（默认路径场景 monkeypatch
DEFAULT_BACKUP_BASE 到 tmp，绝不触碰真实 ~/Workspace/archives）。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from siftark.cli.app import main
from siftark.service.backup import MANIFEST_NAME

_INSERT_RESOURCE_SQL = (
    "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title) "
    "VALUES ('res_cli', 'web', 'https://example.com/cli', NULL, 'article', 'CLI 备份文章')"
)


@pytest.fixture
def seeded_root(root: Path) -> Path:
    """init 过的假库根 + 一行 resource + articles.md/articles 树。"""
    assert main(["init", "--root", str(root)]) == 0
    conn = sqlite3.connect(root / "catalog.sqlite")
    try:
        conn.execute("BEGIN")
        conn.execute(_INSERT_RESOURCE_SQL)
        conn.commit()
    finally:
        conn.close()
    (root / "articles.md").write_text("# cli articles\n", encoding="utf-8")
    (root / "articles").mkdir(exist_ok=True)
    (root / "articles" / "a.md").write_text("CLI 旧文章", encoding="utf-8")
    return root


def test_cli_backup_to_explicit_dest(seeded_root: Path, tmp_path: Path) -> None:
    dest = tmp_path / "cli-backup"
    rc = main(["backup", "--dest", str(dest), "--root", str(seeded_root)])
    assert rc == 0
    manifest = json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))
    files = set(manifest["files"])
    assert {"catalog.sqlite", "articles.md", "articles/a.md"} <= files
    assert manifest["counts"]["resources"] == 1


def test_cli_backup_default_dest_under_archives_base(
    seeded_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """缺省 --dest：落 DEFAULT_BACKUP_BASE 之下（测试注入 tmp 基目录）。"""
    from siftark.service import backup as backup_mod

    base = tmp_path / "archives"
    monkeypatch.setattr(backup_mod, "DEFAULT_BACKUP_BASE", base)
    assert main(["backup", "--root", str(seeded_root)]) == 0
    out = capsys.readouterr().out
    assert "备份完成" in out
    made = [d for d in base.iterdir() if d.is_dir()]
    assert len(made) == 1
    assert made[0].name.startswith("siftark-backup-")
    assert (made[0] / MANIFEST_NAME).is_file()


def test_cli_backup_refuses_nonexistent_source_without_creating_vault(
    tmp_path: Path, capsys
) -> None:
    ghost = tmp_path / "ghost-vault"
    dest = tmp_path / "backup-dest"
    rc = main(["backup", "--root", str(ghost), "--dest", str(dest)])
    assert rc == 1
    assert not ghost.exists()
    assert not (ghost / "catalog.sqlite").exists()
    assert not dest.exists()
    assert "catalog.sqlite" in capsys.readouterr().err


def test_cli_restore_check_ok_then_detects_corruption(
    seeded_root: Path, tmp_path: Path, capsys
) -> None:
    dest = tmp_path / "bk"
    assert main(["backup", "--dest", str(dest), "--root", str(seeded_root)]) == 0
    assert main(["restore-check", str(dest)]) == 0
    out = capsys.readouterr().out
    assert "manifest复核: ok" in out

    manifest_path = dest / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"]["articles.md"]["sha256"] = "1" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert main(["restore-check", str(dest)]) == 1
    out = capsys.readouterr().out
    assert "sha256_mismatch:articles.md" in out


def test_cli_restore_backup_requires_yes_then_restores(
    seeded_root: Path, tmp_path: Path, capsys
) -> None:
    dest = tmp_path / "bk"
    assert main(["backup", "--dest", str(dest), "--root", str(seeded_root)]) == 0

    # 无 --yes：只打印清单，退出码 1，不产生恢复目录
    target = tmp_path / "restored"
    assert main(["restore-backup", str(dest), "--into", str(target)]) == 1
    out = capsys.readouterr().out
    assert "--yes" in out
    assert not target.exists()

    # --yes：恢复 + 校验
    assert main(["restore-backup", str(dest), "--into", str(target), "--yes"]) == 0
    out = capsys.readouterr().out
    assert "已恢复到" in out
    conn = sqlite3.connect(target / "catalog.sqlite")
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM resources WHERE resource_id = 'res_cli'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 1
    assert (target / "articles" / "a.md").read_text(encoding="utf-8") == "CLI 旧文章"


def test_cli_restore_backup_refuses_non_empty_target(
    seeded_root: Path, tmp_path: Path, capsys
) -> None:
    dest = tmp_path / "bk"
    assert main(["backup", "--dest", str(dest), "--root", str(seeded_root)]) == 0
    target = tmp_path / "nonempty"
    target.mkdir()
    (target / "keep.txt").write_text("x", encoding="utf-8")
    rc = main(["restore-backup", str(dest), "--into", str(target), "--yes"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "非空" in err
    assert (target / "keep.txt").exists()
