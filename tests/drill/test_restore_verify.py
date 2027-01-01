"""restore_library / rebuild_index / verify_offline 单元测试。

损坏检测两类：artifacts 文件缺失（files_present_ok=False，覆盖资料包型
与回填型两种 path 语义）与 manifest 篡改（schema 非法值 / sha256 不符）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from siftark.catalog import connect
from siftark.drill import DrillError, rebuild_index, restore_library, verify_offline


def test_restore_to_fresh_dir(backup_dir: Path, tmp_path: Path, counts):
    dest = tmp_path / "restored"
    restore_library(backup_dir, dest)
    assert (dest / "catalog.sqlite").is_file()
    assert counts(dest) == counts(backup_dir)


def test_restore_rejects_non_empty_or_non_dir_dest(backup_dir: Path, tmp_path: Path):
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "stray.txt").write_text("x", encoding="utf-8")
    with pytest.raises(FileExistsError):
        restore_library(backup_dir, occupied)

    as_file = tmp_path / "as-file"
    as_file.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        restore_library(backup_dir, as_file)

    with pytest.raises(FileNotFoundError):
        restore_library(tmp_path / "missing-backup", tmp_path / "dest")

    # 空目录可以作为恢复目标（全新空目录语义）
    empty = tmp_path / "empty"
    empty.mkdir()
    restore_library(backup_dir, empty)
    assert (empty / "catalog.sqlite").is_file()


def test_rebuild_index_repopulates_fts(backup_dir: Path, tmp_path: Path, counts):
    """删除派生索引后重建：行数恢复 + trigram 中文 ≥3 字命中。"""
    restored = tmp_path / "restored"
    restore_library(backup_dir, restored)

    report = rebuild_index(restored)
    assert report.integrity_ok
    documents_n = counts(restored)["documents"]
    assert report.fts_rows_after == documents_n
    assert report.fts_rows_before == documents_n  # 外部内容表 COUNT 读 content 行

    conn = connect(restored / "catalog.sqlite")
    try:
        # rebuild 前（无触发器阶段）索引为空 → MATCH 0 行；rebuild 后必须命中
        hit5 = conn.execute(
            "SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?", ('"独角兽卡片"',)
        ).fetchone()[0]
        assert hit5 >= 1
        hit3 = conn.execute(
            "SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?", ('"独角兽卡"',)
        ).fetchone()[0]
        assert hit3 >= 1
        # trigram 对 <3 字词静默 0 行（行为文档化，探针词必须 ≥3 字）
        hit2 = conn.execute(
            "SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?", ('"独角"',)
        ).fetchone()[0]
        assert hit2 == 0
    finally:
        conn.close()


def test_rebuild_index_rejects_library_without_catalog(tmp_path: Path):
    empty_root = tmp_path / "empty-root"
    empty_root.mkdir()
    with pytest.raises(DrillError):
        rebuild_index(empty_root)


def test_verify_offline_counts_match_source(backup_dir: Path, tmp_path: Path, counts):
    restored = tmp_path / "restored"
    restore_library(backup_dir, restored)

    report = verify_offline(restored)
    expected = counts(backup_dir)
    assert report.catalog_ok
    assert report.resources_n == expected["resources"] == 2
    assert report.captures_n == expected["captures"] == 2
    assert report.artifacts_n == expected["artifacts"] == 4
    assert report.documents_n == expected["documents"] >= 3
    assert report.search_probe_ok  # LIKE 探针（裸 SQL，G1-4 同源）
    assert report.files_present_ok
    assert not report.errors
    # 资料包型 manifest 恰好 1 份，抽检 2 个 artifact 全过
    assert len(report.manifest_checks) == 1
    check = report.manifest_checks[0]
    assert check.ok and check.artifacts_checked == 2 and not check.errors


def test_verify_offline_empty_library_is_not_failure(tmp_path: Path):
    from siftark.service import default_config, init_library

    fresh = tmp_path / "fresh-library"
    fresh.mkdir()
    init_library(default_config(fresh))

    report = verify_offline(fresh)
    assert report.catalog_ok
    assert (report.resources_n, report.captures_n, report.artifacts_n, report.documents_n) == (
        0,
        0,
        0,
        0,
    )
    assert report.search_probe_ok  # 空库无可探针，按通过
    assert report.files_present_ok  # 无 artifacts，空真
    assert report.manifest_checks == ()
    assert not report.errors


def test_verify_offline_missing_pack_artifact_file(backup_dir: Path, tmp_path: Path):
    """损坏检测：删恢复库的资料包型 artifact 文件 → files_present_ok=False。"""
    restored = tmp_path / "restored"
    restore_library(backup_dir, restored)
    next((restored / "objects").rglob("source.html")).unlink()

    report = verify_offline(restored)
    assert report.catalog_ok  # catalog 本身无恙
    assert not report.files_present_ok
    assert any(err.startswith("artifact_file_missing:") for err in report.errors)
    # manifest 抽检也发现该文件缺失
    assert not report.manifest_checks[0].ok


def test_verify_offline_missing_backfill_artifact_file(backup_dir: Path, tmp_path: Path):
    """损坏检测：删恢复库的回填型 artifact 文件（库根相对 path 语义）。"""
    restored = tmp_path / "restored"
    restore_library(backup_dir, restored)
    (restored / "articles" / "drill-backfill.md").unlink()

    report = verify_offline(restored)
    assert not report.files_present_ok
    assert any("drill-backfill.md" in err for err in report.errors)


def _tamper_manifest(restored: Path, mutate) -> None:
    objects_dir = restored / "objects"
    mpath = next(objects_dir.glob("*/manifest.json"))
    obj = json.loads(mpath.read_text(encoding="utf-8"))
    mutate(obj)
    mpath.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_verify_offline_manifest_tampered_mode(backup_dir: Path, tmp_path: Path):
    """损坏检测：coverage.mode 改非法值 → manifest_checks 记失败。"""
    restored = tmp_path / "restored"
    restore_library(backup_dir, restored)
    _tamper_manifest(restored, lambda obj: obj["coverage"].update(mode="bogus_mode"))

    report = verify_offline(restored)
    assert report.catalog_ok and report.files_present_ok  # 库与文件本身无恙
    assert len(report.manifest_checks) == 1
    check = report.manifest_checks[0]
    assert not check.ok
    assert any(err.startswith("manifest_invalid:") for err in check.errors)
    assert check.artifacts_checked == 0  # schema 不过，不进 sha256 抽检


def test_verify_offline_manifest_tampered_sha256(backup_dir: Path, tmp_path: Path):
    """损坏检测：合法形态的假 sha256 → schema 过、sha256 抽验抓出来。"""
    restored = tmp_path / "restored"
    restore_library(backup_dir, restored)

    def _fake_sha(obj):
        obj["artifacts"][0]["sha256"] = "0" * 64  # 形态合法、值不符

    _tamper_manifest(restored, _fake_sha)

    report = verify_offline(restored)
    check = report.manifest_checks[0]
    assert not check.ok
    assert any(err.startswith("sha256_mismatch:") for err in check.errors)
    assert check.artifacts_checked == 2  # 两个 artifact 都在盘上、都重算核过


def test_verify_offline_missing_catalog(tmp_path: Path):
    report = verify_offline(tmp_path / "no-such-root")
    assert not report.catalog_ok
    assert report.errors == ("catalog_missing",)
    assert not report.files_present_ok and not report.search_probe_ok


def test_search_probe_word_lives_in_documents(backup_dir: Path, tmp_path: Path):
    """探针取自 documents 真实行：恢复库的中文正文确实可 LIKE 命中。"""
    restored = tmp_path / "restored"
    restore_library(backup_dir, restored)
    conn = connect(restored / "catalog.sqlite")
    try:
        hit = conn.execute(
            "SELECT COUNT(*) FROM documents WHERE text LIKE ? ESCAPE '\\'",
            ("%资料包%",),
        ).fetchone()[0]
        assert hit >= 1
    finally:
        conn.close()
