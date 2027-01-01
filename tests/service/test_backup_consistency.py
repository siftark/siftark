"""R02-T19 一致性备份恢复测试：并发正确性 + 内容白名单 + 恢复校验。

全部离线：tmp 假库根 + 直接 SQL 造数（复用 conftest 的 seed 夹具）；
并发用 threading.Event 精确编排「持未提交事务 → 备份等待 → 提交 → 快照
包含该写」的时序。零真实库根、零网络。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from siftark.catalog import connect as catalog_connect
from siftark.catalog import current_version, init_db, migrate
from siftark.service import ClipService, LibraryConfig
from siftark.service.backup import (
    FAILURE_MARKER_NAME,
    MANIFEST_NAME,
    create_backup,
    latest_backup_status,
    restore_backup,
    restore_check,
    snapshot_library,
)

# ---------------------------------------------------------------------------
# 造数工具
# ---------------------------------------------------------------------------

_INSERT_RESOURCE_SQL = (
    "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title) "
    "VALUES (?, 'web', ?, NULL, 'article', ?)"
)


def _insert_resource(conn: sqlite3.Connection, rid: str, title: str) -> None:
    conn.execute(_INSERT_RESOURCE_SQL, (rid, f"https://example.com/{rid}", title))


# ---------------------------------------------------------------------------
# 内容与白名单
# ---------------------------------------------------------------------------


def test_backup_content_whitelist_excludes_cache_jobs_policy_and_credentials(
    cfg: LibraryConfig, service: ClipService, seed
) -> None:
    """备份含 catalog/文章/资产/objects；cache、exports、jobs、policy 与
    假凭证值绝不进 manifest。"""
    seed(
        resource_id="res_seed",
        capture_id="cap_seed",
        title="种子文章",
        paragraphs=["正文第一段"],
    )
    root = cfg.library_root
    (root / "articles.md").write_text("# articles\n", encoding="utf-8")
    (root / "sites.md").write_text("# sites\n", encoding="utf-8")
    (root / "articles").mkdir(exist_ok=True)
    (root / "articles" / "old.md").write_text("旧文章", encoding="utf-8")
    (root / "assets").mkdir(exist_ok=True)
    (root / "assets" / "img.png").write_bytes(b"\x89PNG fake")
    (root / "objects" / "res_seed").mkdir(parents=True, exist_ok=True)
    (root / "objects" / "res_seed" / "capture.md").write_text("保留媒体包", encoding="utf-8")
    # 排除项：cache 临时区 / exports / jobs / policy（含假凭证值）
    (root / "cache" / "media").mkdir(parents=True, exist_ok=True)
    (root / "cache" / "media" / "tmp.bin").write_bytes(b"temp media")
    (root / "exports").mkdir(exist_ok=True)
    (root / "exports" / "status.html").write_text("report", encoding="utf-8")
    (root / "jobs").mkdir(exist_ok=True)
    (root / "jobs" / "log.txt").write_text("job log", encoding="utf-8")
    (root / "policy").mkdir(exist_ok=True)
    (root / "policy" / "policy.json").write_text(
        '{"secrets_refs": {"bilibili_sessdata": "SESSDATA=FAKE%2Csecret,"'
        ' "douyin_cookie": "fake_cookie_value_123"}}',
        encoding="utf-8",
    )

    dest = cfg.library_root.parent / "backup-1"
    result = create_backup(service, dest)
    assert result.ok, result.error
    manifest = json.loads((dest / MANIFEST_NAME).read_text(encoding="utf-8"))
    files = set(manifest["files"])
    # 白名单内容全在
    assert "catalog.sqlite" in files
    assert "articles.md" in files
    assert "sites.md" in files
    assert "articles/old.md" in files
    assert "assets/img.png" in files
    assert "objects/res_seed/capture.md" in files
    # 排除项一个不进
    assert not any(name.startswith("cache/") for name in files)
    assert not any(name.startswith("exports/") for name in files)
    assert not any(name.startswith("jobs/") for name in files)
    assert not any(name.startswith("policy/") for name in files)
    assert not (dest / "cache").exists()
    assert not (dest / "policy").exists()
    # 凭证零进入：manifest 全文（含嵌套 values）不含假凭证形态
    manifest_text = json.dumps(manifest, ensure_ascii=False)
    for marker in ("SESSDATA", "cookie", "FAKE%2C"):
        assert marker not in manifest_text
    # manifest 逐文件 sha 复核通过
    check = restore_check(dest)
    assert check.ok, check.errors
    assert check.counts["resources"] == 1
    assert check.counts["documents"] == 2  # 标题行 + 一段正文
    # 状态扫描：最近成功
    status = latest_backup_status(dest.parent)
    assert status["latest"] is not None
    assert status["latest"]["files_n"] == len(files)
    assert status["latest"]["files_present_ok"] is True


def test_backup_dest_must_not_exist(cfg: LibraryConfig, service: ClipService) -> None:
    """备份目标已存在 → ValueError（绝不覆盖既有目录）。"""
    dest = cfg.library_root.parent / "existing"
    dest.mkdir()
    (dest / "keep.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="不覆盖"):
        create_backup(service, dest)
    assert (dest / "keep.txt").read_text(encoding="utf-8") == "x"  # 原样未动


def _register_media(service: ClipService, seed, paths: list[tuple[str, str]]) -> None:
    seed(resource_id="media", capture_id="media-cap", title="导入件", paragraphs=["原文"])
    with service._session() as (conn, _queue):  # noqa: SLF001
        for index, (kind, path) in enumerate(paths):
            conn.execute(
                "INSERT INTO artifacts(artifact_id,capture_id,kind,path) VALUES(?,?,?,?)",
                (f"media-{index}", "media-cap", kind, path),
            )
        conn.commit()


def test_registered_legacy_media_restores_without_unregistered_cache(cfg, service, seed, tmp_path):
    paths = [("video_cache", "cache/media/media/input.mp3"),
             ("video_cache", "cache/media/media/input.mp3"),
             ("video", "cache/media/media/video.mp4")]
    _register_media(service, seed, paths)
    media = cfg.library_root / "cache/media/media"
    media.mkdir(parents=True)
    (media / "input.mp3").write_bytes(b"original audio")
    (media / "video.mp4").write_bytes(b"original video")
    (media / "unregistered.mp3").write_bytes(b"temporary file")
    dest, target = tmp_path / "backup", tmp_path / "restored"
    result = create_backup(service, dest)
    assert result.ok, result.error
    manifest = json.loads((dest / MANIFEST_NAME).read_text())
    assert {p for p in manifest["files"] if p.startswith("cache/")} == {p for _, p in paths}
    assert manifest["unavailable_cache_media"] == []
    assert restore_backup(dest, target).ok
    for _, path in paths:
        assert (target / path).read_bytes() == (cfg.library_root / path).read_bytes()
    assert not (target / "cache/media/media/unregistered.mp3").exists()
    restored = catalog_connect(target / "catalog.sqlite")
    assert restored.execute("SELECT COUNT(*) FROM artifacts WHERE artifact_id LIKE 'media-%'")\
        .fetchone()[0] == 3
    restored.close()


def test_ordinary_import_filename_with_colon_backups_and_restores(cfg, service, tmp_path):
    original = tmp_path / "recording:original.mp4"
    content = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
    original.write_bytes(content)
    imported = service.import_video_file(original, "https://channels.example.com/ordinary-import")
    assert imported.state == "awaiting_deep_read"
    with service._session() as (conn, _queue):  # noqa: SLF001
        rel = conn.execute(
            "SELECT path FROM artifacts WHERE capture_id IN "
            "(SELECT capture_id FROM captures WHERE resource_id=?) AND kind='video_cache'",
            (imported.resource_id,),
        ).fetchone()["path"]
    dest, target = tmp_path / "backup", tmp_path / "restored"
    assert create_backup(service, dest).ok
    assert restore_check(dest).ok
    assert restore_backup(dest, target).ok
    assert (target / rel).read_bytes() == content
    assert original.read_bytes() == content


@pytest.mark.parametrize("kind", ["audio", "video"])
def test_missing_registered_retained_media_fails_backup(cfg, service, seed, tmp_path, kind):
    _register_media(service, seed, [(kind, "cache/media/media/missing.mp4")])
    dest = tmp_path / "backup"
    result = create_backup(service, dest)
    assert not result.ok and (dest / FAILURE_MARKER_NAME).is_file()
    assert not (dest / MANIFEST_NAME).exists()


def test_cleared_temporary_media_is_explicit_in_backup_manifest(cfg, service, seed, tmp_path):
    path = "cache/media/media/cleared.mp4"
    _register_media(service, seed, [("video_cache", path)])
    dest = tmp_path / "backup"
    assert create_backup(service, dest).ok
    assert json.loads((dest / MANIFEST_NAME).read_text())["unavailable_cache_media"] == [path]


@pytest.mark.parametrize("path", [
    "cache/media/../../policy/secret.mp4", "cache/media/../outside.mp4",
    "cache/media/media/file.json", "cache/media//missing.mp4", "cache//media/media/file.mp4",
])
def test_invalid_media_path_cannot_be_skipped_as_missing_cache(cfg, service, seed, tmp_path, path):
    _register_media(service, seed, [("video_cache", path)])
    dest = tmp_path / "backup"
    result = create_backup(service, dest)
    assert not result.ok and not (dest / MANIFEST_NAME).exists()


def test_media_symlink_cannot_copy_a_secret_file(cfg, service, seed, tmp_path):
    path = "cache/media/media/alias.mp4"
    _register_media(service, seed, [("video_cache", path)])
    source = cfg.library_root / path
    source.parent.mkdir(parents=True)
    secret = tmp_path / "secret.mp4"
    secret.write_bytes(b"synthetic-secret-must-not-be-read")
    source.symlink_to(secret)
    dest = tmp_path / "backup"
    result = create_backup(service, dest)
    assert not result.ok and not (dest / path).exists()
    assert "synthetic-secret" not in (result.error or "")


@pytest.mark.parametrize("name", ["articles", "objects"])
def test_asset_tree_symlink_cannot_copy_a_secret_file(cfg, service, tmp_path, name):
    tree = cfg.library_root / name
    tree.mkdir(exist_ok=True)
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"synthetic-secret-must-not-be-read")
    (tree / "alias.txt").symlink_to(secret)
    dest = tmp_path / "backup"
    result = create_backup(service, dest)
    assert not result.ok and not (dest / name).exists()


@pytest.mark.parametrize("rel", [
    "../outside.txt", "/tmp/outside.txt", "objects/../outside.txt",
    "objects//outside.txt", "objects\\outside.txt", "", "C:/outside.txt", "C:outside.txt",
])
def test_manifest_paths_are_rejected_before_any_restore_write(cfg, service, tmp_path, rel):
    source_parent = tmp_path / "source"
    source_parent.mkdir()
    dest = source_parent / "backup"
    assert create_backup(service, dest).ok
    (source_parent / "outside.txt").write_bytes(b"overwrite")
    target_parent = tmp_path / "destination"
    target_parent.mkdir()
    outside = target_parent / "outside.txt"
    outside.write_bytes(b"keep unchanged")
    target = target_parent / "restored"
    manifest = json.loads((dest / MANIFEST_NAME).read_text())
    manifest["files"][rel] = {"bytes": 9, "sha256": "synthetic"}
    (dest / MANIFEST_NAME).write_text(json.dumps(manifest))
    assert not restore_check(dest).ok
    assert latest_backup_status(source_parent)["latest"]["files_present_ok"] is False
    with pytest.raises(ValueError):
        restore_backup(dest, target)
    assert outside.read_bytes() == b"keep unchanged"
    assert not target.exists()


def test_manifest_source_symlink_cannot_read_outside_backup(cfg, service, tmp_path):
    dest = tmp_path / "backup"
    assert create_backup(service, dest).ok
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"synthetic secret")
    (dest / "alias.txt").symlink_to(outside)
    manifest = json.loads((dest / MANIFEST_NAME).read_text())
    manifest["files"]["alias.txt"] = {"bytes": 16, "sha256": "synthetic"}
    (dest / MANIFEST_NAME).write_text(json.dumps(manifest))
    assert not restore_check(dest).ok
    with pytest.raises(ValueError):
        restore_backup(dest, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()


def test_catalog_symlink_is_rejected_before_backup(cfg, service, tmp_path):
    catalog = cfg.library_root / "catalog.sqlite"
    outside = tmp_path / "outside.sqlite"
    catalog.rename(outside)
    catalog.symlink_to(outside)
    dest = tmp_path / "backup"
    with pytest.raises(ValueError, match="许可范围"):
        snapshot_library(cfg.library_root, dest)
    assert not dest.exists()


def test_missing_catalog_check_does_not_create_a_file(cfg, service, tmp_path):
    dest = tmp_path / "backup"
    assert create_backup(service, dest).ok
    (dest / "catalog.sqlite").unlink()
    before = {str(p.relative_to(dest)): p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    check = restore_check(dest)
    assert not check.ok and "catalog_open_failed" in check.errors
    assert not (dest / "catalog.sqlite").exists()
    after = {str(p.relative_to(dest)): p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    assert before == after


def test_failure_marker_symlink_never_exposes_outside_content(tmp_path):
    base = tmp_path / "archives"
    failed = base / "failed-backup"
    failed.mkdir(parents=True)
    secret = tmp_path / "private.txt"
    secret.write_text("synthetic-private-marker-content")
    (failed / FAILURE_MARKER_NAME).symlink_to(secret)
    status = latest_backup_status(base)
    assert status["latest"] is None and status["last_failure"] is not None
    assert "synthetic-private-marker-content" not in json.dumps(status)


def test_empty_failure_marker_is_reported_without_crashing(tmp_path):
    base = tmp_path / "archives"
    failed = base / "failed-backup"
    failed.mkdir(parents=True)
    (failed / FAILURE_MARKER_NAME).touch()
    status = latest_backup_status(base)
    assert status["latest"] is None
    assert "失败记录为空" in status["last_failure"]["error"]


# ---------------------------------------------------------------------------
# 并发正确性（写入暂停窗）
# ---------------------------------------------------------------------------


def test_backup_waits_for_inflight_write_session_then_includes_it(
    cfg: LibraryConfig, service: ClipService
) -> None:
    """另一线程持 BEGIN 未提交 → 备份等待；其提交退出后快照包含该写。"""
    inserted = threading.Event()
    release = threading.Event()
    rid = "res_inflight"

    def holder() -> None:
        with service._session() as (conn, _queue):  # noqa: SLF001 — 同包测试语境
            conn.execute("BEGIN")
            _insert_resource(conn, rid, "在飞写")
            conn.commit()
            inserted.set()
            release.wait(10)  # 持住会话（已提交但未退出）→ 备份窗必须等

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert inserted.wait(5)

    result_box: dict[str, object] = {}

    def run_backup() -> None:
        result_box["result"] = create_backup(service, cfg.library_root.parent / "bk-wait")

    backup_thread = threading.Thread(target=run_backup, daemon=True)
    backup_thread.start()
    time.sleep(0.3)
    # 在飞会话未退：备份必须还在等（没有提前快照）
    assert backup_thread.is_alive(), "备份未等待在飞写会话"
    release.set()
    backup_thread.join(timeout=15)
    thread.join(timeout=5)
    assert not backup_thread.is_alive()

    result = result_box["result"]
    assert isinstance(result, object) and result.ok  # type: ignore[attr-defined]
    conn = sqlite3.connect(cfg.library_root.parent / "bk-wait" / "catalog.sqlite")
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM resources WHERE resource_id = ?", (rid,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 1, "快照未包含等待到的在飞写"


def test_backup_drain_timeout_fails_without_success_marker(
    cfg: LibraryConfig, service: ClipService
) -> None:
    """在飞会话超时不退 → 失败结果 + FAILURE 标记 + 无 manifest + 窗复位。"""
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with service._session() as (conn, _queue):  # noqa: SLF001
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)

    dest = cfg.library_root.parent / "bk-timeout"
    result = create_backup(service, dest, drain_timeout=0.3)
    assert not result.ok
    assert "超时" in (result.error or "")
    assert (dest / FAILURE_MARKER_NAME).is_file()
    assert not (dest / MANIFEST_NAME).exists(), "失败留下了成功标记"

    release.set()
    thread.join(timeout=5)
    # 窗已复位：新会话立即可用（否则协调器死锁）
    with service._session() as (conn, _queue):  # noqa: SLF001
        assert conn.execute("SELECT 1").fetchone() is not None


def test_new_sessions_pause_during_backup_window(
    cfg: LibraryConfig, service: ClipService
) -> None:
    """备份窗内新会话入口等待，窗结束后放行（写入暂停生效的直接证据）。"""
    service.begin_backup_window()
    try:
        entered = threading.Event()
        done = threading.Event()

        def writer() -> None:
            entered.set()
            with service._session() as (conn, _queue):  # noqa: SLF001
                conn.execute("SELECT 1")
            done.set()

        thread = threading.Thread(target=writer, daemon=True)
        thread.start()
        assert entered.wait(5)
        assert not done.wait(0.4), "备份窗内新会话未被暂停"
    finally:
        service.end_backup_window()
    assert done.wait(5)
    thread.join(timeout=5)


def test_window_close_on_snapshot_error_still_releases_writes(
    cfg: LibraryConfig, service: ClipService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照中途异常：窗在 finally 关闭（写放行）+ 失败标记落盘。"""
    import siftark.service.backup as backup_mod

    def boom(*args: object, **kwargs: object) -> None:
        msg = "disk full (simulated)"
        raise OSError(msg)

    monkeypatch.setattr(backup_mod.shutil, "copytree", boom)
    (cfg.library_root / "articles").mkdir(exist_ok=True)
    (cfg.library_root / "articles" / "a.md").write_text("x", encoding="utf-8")

    dest = cfg.library_root.parent / "bk-fail"
    result = create_backup(service, dest)
    assert not result.ok
    assert "disk full" in (result.error or "")
    assert (dest / FAILURE_MARKER_NAME).is_file()
    assert not (dest / MANIFEST_NAME).exists()
    # 窗已关：写路径恢复
    with service._session() as (conn, _queue):  # noqa: SLF001
        conn.execute("SELECT 1")


# ---------------------------------------------------------------------------
# 恢复与校验
# ---------------------------------------------------------------------------


def test_restore_to_empty_dir_green_and_searchable(
    cfg: LibraryConfig, service: ClipService, seed, tmp_path: Path
) -> None:
    """恢复到新空目录：校验全绿 + 新 service 可检索命中（离线可打开）。"""
    seed(
        resource_id="res_restore",
        capture_id="cap_restore",
        title="恢复验证文章",
        paragraphs=["一致性备份恢复的独特关键词羽林卫"],
    )
    dest = tmp_path / "bk"
    result = create_backup(service, dest)
    assert result.ok, result.error

    target = tmp_path / "restored-lib"
    check = restore_backup(dest, target)
    assert check.ok, check.errors
    assert check.integrity_ok and check.manifest_ok and check.counts_match
    from siftark.catalog.schema import MIGRATIONS

    assert check.user_version == max(MIGRATIONS)  # R03-T02 起 v5
    assert not check.needs_migration
    assert check.counts["resources"] == 1
    assert check.counts["documents"] == 2

    # 恢复副本即完整库根：新 service 构造（自动补默认 policy）+ 检索命中
    restored = ClipService(LibraryConfig(library_root=target))
    outcome = restored.search("羽林卫")
    assert outcome.total >= 1
    assert any("恢复验证文章" in (hit.title or "") for hit in outcome.hits)


def test_restore_refuses_non_empty_target(
    cfg: LibraryConfig, service: ClipService, seed, tmp_path: Path
) -> None:
    """恢复目标非空 → ValueError（绝不原地/合并恢复）。"""
    seed(resource_id="res_guard", capture_id="cap_guard", title="守卫", paragraphs=["段"])
    dest = tmp_path / "bk"
    assert create_backup(service, dest).ok
    target = tmp_path / "nonempty"
    target.mkdir()
    (target / "existing.txt").write_text("data", encoding="utf-8")
    with pytest.raises(ValueError, match="非空"):
        restore_backup(dest, target)
    assert (target / "existing.txt").exists()  # 目标原样未动


def test_corrupted_backup_detected_by_restore_check(
    cfg: LibraryConfig, service: ClipService, seed, tmp_path: Path
) -> None:
    """改 manifest 一个 sha → restore_check 如实失败（不包装成功）。"""
    seed(resource_id="res_corrupt", capture_id="cap_corrupt", title="损坏", paragraphs=["段"])
    (cfg.library_root / "articles.md").write_text("# 好文章\n", encoding="utf-8")
    dest = tmp_path / "bk"
    assert create_backup(service, dest).ok
    manifest_path = dest / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    target_file = next(name for name in manifest["files"] if name != "catalog.sqlite")
    manifest["files"][target_file]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    # 同步篡改文件本体也能抓到（sha 不符）
    check = restore_check(dest)
    assert not check.ok
    assert not check.manifest_ok
    assert any(err.startswith("sha256_mismatch:") for err in check.errors)


def test_missing_manifest_rejected_and_reported(tmp_path: Path) -> None:
    """缺 manifest 的目录（旧版 drill 备份形态）：check 如实失败、恢复拒绝。"""
    empty_dir = tmp_path / "old-drill-backup"
    empty_dir.mkdir()
    check = restore_check(empty_dir)
    assert not check.ok
    assert check.errors == (f"{MANIFEST_NAME}_missing_or_unreadable",)
    with pytest.raises(ValueError, match=MANIFEST_NAME):
        restore_backup(empty_dir, tmp_path / "target")


def test_v3_backup_restores_and_upgrades_in_place(tmp_path: Path) -> None:
    """旧版本（v3，缺 v4 三表）备份：恢复兼容 + init_db 升级后旧行不变。"""
    root = tmp_path / "v3lib"
    root.mkdir()
    conn = catalog_connect(root / "catalog.sqlite")
    try:
        migrate(conn, 3)  # 从 0 建 v1→v3（无 v4 表）
        conn.execute("BEGIN")
        _insert_resource(conn, "res_v3", "v3 旧文章")
        conn.commit()
    finally:
        conn.close()
    (root / "articles.md").write_text("# v3 articles\n", encoding="utf-8")

    dest = tmp_path / "bk-v3"
    result = snapshot_library(root, dest)  # 无并发写的离线库直取快照
    assert result.ok, result.error

    check = restore_check(dest)
    assert check.ok, check.errors
    assert check.user_version == 3
    assert check.needs_migration, "旧版本库应标注需启动时迁移"
    assert check.counts["resource_user_state"] is None  # v4 表缺 → None 非损坏
    assert check.counts_match  # None 与 manifest 侧 None 一致

    target = tmp_path / "restored-v3"
    restored_check = restore_backup(dest, target)
    assert restored_check.ok, restored_check.errors
    # 启动迁移链升级到 v4：旧数据行数不变
    upgraded = init_db(target / "catalog.sqlite")
    try:
        from siftark.catalog.schema import MIGRATIONS

        assert current_version(upgraded) == max(MIGRATIONS)
        n = upgraded.execute(
            "SELECT COUNT(*) AS n FROM resources WHERE resource_id = 'res_v3'"
        ).fetchone()["n"]
        assert n == 1
        state_n = upgraded.execute(
            "SELECT COUNT(*) AS n FROM resource_user_state"
        ).fetchone()["n"]
        assert state_n == 0  # 新表就位且为空
    finally:
        upgraded.close()
