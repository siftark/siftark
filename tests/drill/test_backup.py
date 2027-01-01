"""backup_library 单元测试：cache/ 排除、全量复制、目标不复用、WAL checkpoint。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from siftark.drill import BackupReport, backup_library


def _walk_files(path: Path) -> list[Path]:
    return sorted(p for p in path.rglob("*") if p.is_file())


def test_backup_copies_everything_except_cache(library, tmp_path):
    dest = tmp_path / "backup"
    report = backup_library(library.root, dest)

    # cache/ 被排除
    assert not (dest / "cache").exists()
    # 内容资产全保：catalog、policy、objects（含 manifest）、articles、assets
    assert (dest / "catalog.sqlite").is_file()
    assert (dest / "policy" / "policy.json").is_file()
    assert (
        dest / "objects" / library.pack_resource_id / "manifest.json"
    ).is_file()
    assert (dest / "articles" / "drill-backfill.md").is_file()
    assert (dest / "assets" / "drill-slug" / "2026-10-04-顶部.webp").is_file()
    assert (dest / "objects").is_dir() and (dest / "jobs").is_dir() and (dest / "exports").is_dir()

    # 统计与实测一致（files_copied 排除了 cache 里的 junk.bin）
    files = _walk_files(dest)
    assert report.files_copied == len(files) > 0
    assert report.bytes_copied == sum(p.stat().st_size for p in files)
    assert isinstance(report, BackupReport)
    assert report.duration_ms >= 0
    assert not any("junk.bin" in str(p) for p in files)


def test_backup_dest_must_not_exist(library, tmp_path):
    dest = tmp_path / "backup"
    backup_library(library.root, dest)
    with pytest.raises(FileExistsError):
        backup_library(library.root, dest)


def test_backup_rejects_non_library(tmp_path):
    empty = tmp_path / "not-a-library"
    empty.mkdir()
    with pytest.raises(FileNotFoundError):
        backup_library(empty, tmp_path / "dest")
    with pytest.raises(FileNotFoundError):
        backup_library(tmp_path / "missing", tmp_path / "dest2")


def test_backup_after_wal_checkpoint_is_self_contained(library, tmp_path):
    """预置 -wal 场景：提交一笔留在 WAL，备份后主库文件即含该数据。"""
    wal = library.root / "catalog.sqlite-wal"
    conn = sqlite3.connect(library.root / "catalog.sqlite")
    try:
        assert conn.execute("PRAGMA journal_mode=wal").fetchone()[0] == "wal"
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body) "
            "VALUES ('note-drill-1', ?, 'note', 'WAL 里的用户笔记必须进备份')",
            (library.pack_resource_id,),
        )
        conn.commit()
        assert wal.is_file() and wal.stat().st_size > 0

        dest = tmp_path / "backup"
        backup_library(library.root, dest)  # 内部 checkpoint(TRUNCATE)
        assert wal.stat().st_size == 0  # 已截断，主库自含

        restored = sqlite3.connect(dest / "catalog.sqlite")
        try:
            notes = restored.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0]
            assert notes == 1  # 主库文件完整可开，WAL 数据不丢
        finally:
            restored.close()
    finally:
        conn.close()


def test_backup_report_counts_match_source_minus_cache(library, tmp_path, counts):
    dest = tmp_path / "backup"
    report = backup_library(library.root, dest)
    source_files = [
        p for p in _walk_files(library.root)
        if p.relative_to(library.root).parts[0] != "cache"
    ]
    assert report.files_copied == len(source_files)
    assert counts(dest) == library.expected_counts
