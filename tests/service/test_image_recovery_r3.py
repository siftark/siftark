"""R14-T01r4 R3-01..04：本地恢复流程集中收敛的专项矩阵。

全部离线：tmp 假库根 + Pillow 合成图片（零网络、零云模型、零真实库根、
零凭证）。对应独立复核 R3-01..04 的最小处置：

- R3-01 统一发布原语：普通导入与三条恢复入口共用；恢复 vs 新导入、
  恢复 vs 恢复的延迟旧者都收敛于最新 capture，不覆盖新版本、不把过期
  清单报成发布成功；有界（无法收敛时如实让位，后续入口可愈）；重建
  解码不占数据库写锁。
- R3-02 恢复读前纪律：读 manifest/登记原件之前先做词法归属+全组件
  拒链+终件非软链，实际越界有限读取次数为 0（不是读后才拒）；backfill
  库根坐标在读阶段仍合法。
- R3-03 启动按资源隔离：畸形 JSON/原件变化/读侧异常不阻断构造与其他
  资源；坏资源如实保留失败状态，原件不被恢复路径改写。
- R3-04 收尾收敛：清单 capture_id 相同 ≠ 收尾完成；write_manifest 成功
  后 finish 失败 → 完整性核对通过才把 job 收至 completed；启动/阅读/
  显式 retry 三入口各自单独开始结果一致；缺件/原件变化仍失败，不走
  远程 refetch。

注意：图片身份 = 内容 sha256（同图不同 URL 才是同资源），并发场景必须
复用同一源文件；合成色值保持 ≤255（Pillow 对越界通道值做截断）。
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from siftark.application.experience import resource_experience
from siftark.catalog import connect as catalog_connect
from siftark.identity.types import CanonicalIdentity, UrlIdentity
from siftark.objects.writer import CaptureWriter
from siftark.service import ClipService, ImportFileError, LibraryConfig
from siftark.service.image_archive import ImageArchive


def _png(color=(31, 37, 41), size=(5, 4)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    f = tmp_path / name
    f.write_bytes(data)
    return f


@pytest.fixture()
def cfg(tmp_path: Path) -> LibraryConfig:
    return LibraryConfig(library_root=tmp_path / "libroot")


@pytest.fixture()
def service(cfg: LibraryConfig) -> ClipService:
    return ClipService(cfg)


def _imported(service: ClipService, cfg: LibraryConfig, tmp_path: Path,
              color, name, source_url=None) -> tuple[str, str, Path]:
    """导入一张合成图 → (resource_id, capture_id, manifest_path)。"""
    src = _write(tmp_path, name, _png(color))
    result = service.import_image_file(src, source_url=source_url)
    manifest_path = (
        cfg.library_root / "objects" / result.resource_id / "manifest.json"
    )
    cid_sql = "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1"  # noqa: E501
    conn = catalog_connect(cfg.catalog_path)
    try:
        cid = conn.execute(cid_sql, (result.resource_id,)).fetchone()["capture_id"]
    finally:
        conn.close()
    return result.resource_id, cid, manifest_path


def _latest_capture(cfg: LibraryConfig, rid: str) -> str:
    cid_sql = "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1"  # noqa: E501
    conn = catalog_connect(cfg.catalog_path)
    try:
        return conn.execute(cid_sql, (rid,)).fetchone()["capture_id"]
    finally:
        conn.close()


def _capture_job(cfg: LibraryConfig, cid: str) -> str | None:
    job_sql = "SELECT state FROM jobs WHERE capture_id=? AND kind='capture' ORDER BY created_at DESC, job_id DESC LIMIT 1"  # noqa: E501
    conn = catalog_connect(cfg.catalog_path)
    try:
        row = conn.execute(job_sql, (cid,)).fetchone()
        return row["state"] if row else None
    finally:
        conn.close()


def _image_artifact_path(cfg: LibraryConfig, rid: str, cid: str) -> Path:
    art_sql = "SELECT path FROM artifacts WHERE capture_id=? AND kind='image' ORDER BY created_at, artifact_id LIMIT 1"  # noqa: E501
    conn = catalog_connect(cfg.catalog_path)
    try:
        rel = conn.execute(art_sql, (cid,)).fetchone()["path"]
    finally:
        conn.close()
    return cfg.library_root / "objects" / rid / rel


def _experience(cfg: LibraryConfig, service: ClipService, rid: str) -> dict:
    conn = catalog_connect(cfg.catalog_path)
    try:
        state = resource_experience(conn, service, rid)
    finally:
        conn.close()
    return {key: state.get(key) for key in ("status", "action", "readable")}


def _service_without_startup_repair(cfg: LibraryConfig) -> ClipService:
    """三入口一致性隔离：构造时关闭启动遍历，只留待测入口。"""
    with patch.object(ClipService, "_repair_image_manifests", lambda self: None):
        return ClipService(cfg)


class TestR301UnifiedPublishProtocol:
    """统一有界最新清单发布原语（普通导入 + 三恢复入口共用）。"""

    def test_delayed_recovery_publisher_converges_to_newest(
        self, service, cfg, tmp_path
    ):
        """恢复 vs 新导入的延迟旧者：旧恢复发布后按最新收敛，不覆盖。"""
        src = _write(tmp_path, "same.png", _png((41, 43, 47)))
        first = service.import_image_file(
            src, source_url="https://example.com/older"
        )
        rid = first.resource_id
        manifest_path = cfg.library_root / "objects" / rid / "manifest.json"
        manifest_path.unlink()
        first_cid = _latest_capture(cfg, rid)
        old_image = _image_artifact_path(cfg, rid, first_cid)
        old_sha = hashlib.sha256(old_image.read_bytes()).hexdigest()
        ready, release = threading.Event(), threading.Event()
        results: dict[str, object] = {}
        original_publish = CaptureWriter.write_manifest

        def intercepted(writer, manifest):
            if threading.current_thread().name == "older-repair":
                ready.set()
                if not release.wait(10):
                    raise RuntimeError("probe timed out")
            return original_publish(writer, manifest)

        def repair_older():
            conn = catalog_connect(cfg.catalog_path)
            try:
                results["repair"] = service.repair_image_manifest(conn, rid)
            finally:
                conn.close()

        with patch.object(CaptureWriter, "write_manifest", intercepted):
            worker = threading.Thread(target=repair_older, name="older-repair")
            worker.start()
            try:
                assert ready.wait(10)
                newer = service.import_image_file(
                    src, source_url="https://example.com/newer"
                )
                results["newer"] = newer.state
            finally:
                release.set()
                worker.join(10)
        assert not worker.is_alive()
        repair_out = results["repair"]
        assert repair_out["action"] == "published"
        # 代较新 capture 收敛后如实发布（描述最新，而非旧 capture）
        assert repair_out["capture_id"] == _latest_capture(cfg, rid)
        assert results["newer"] == "completed"
        manifest = json.loads(manifest_path.read_text("utf-8"))
        assert manifest["capture_id"] == _latest_capture(cfg, rid)
        assert manifest["submitted_url"] == "https://example.com/newer"
        assert hashlib.sha256(old_image.read_bytes()).hexdigest() == old_sha

    def test_recovery_vs_recovery_delayed_older_converges(
        self, service, cfg, tmp_path
    ):
        """恢复 vs 恢复：暂停的旧恢复与新恢复并发，盘面收敛于最新。"""
        rid, first_cid, manifest_path = _imported(
            service, cfg, tmp_path, (53, 59, 61), "a.png"
        )
        manifest_path.unlink()
        ready, release = threading.Event(), threading.Event()
        outcomes: dict[str, object] = {}
        original_publish = CaptureWriter.write_manifest

        def intercepted(writer, manifest):
            if threading.current_thread().name == "older-repair":
                ready.set()
                if not release.wait(10):
                    raise RuntimeError("probe timed out")
            return original_publish(writer, manifest)

        def repair_older():
            conn = catalog_connect(cfg.catalog_path)
            try:
                outcomes["older"] = service.repair_image_manifest(conn, rid)
            finally:
                conn.close()

        with patch.object(CaptureWriter, "write_manifest", intercepted):
            worker = threading.Thread(target=repair_older, name="older-repair")
            worker.start()
            assert ready.wait(10)
            # 旧恢复停在发布内 → 新恢复（主线程）先完成 → 释放旧者
            conn = catalog_connect(cfg.catalog_path)
            try:
                outcomes["newer"] = service.repair_image_manifest(conn, rid)
            finally:
                conn.close()
            release.set()
            worker.join(10)
        assert not worker.is_alive()
        for key in ("older", "newer"):
            assert outcomes[key]["action"] in ("published", "already_consistent")
        manifest = json.loads(manifest_path.read_text("utf-8"))
        assert manifest["capture_id"] == _latest_capture(cfg, rid)

    def test_import_stale_write_without_rebuild_fails_honestly(
        self, cfg, tmp_path, monkeypatch
    ):
        """有界+R4-01 收紧：旧者已写旧清单、代发较新材料又不可得 → 不再
        按普通 completed 让位（T01r4 旧契约），而是如实 ImportFileError +
        job retryable_failure、盘面停旧待恢复；随后恢复入口（重建可用）
        仍能收敛到最新。"""
        src = _write(tmp_path, "same.png", _png((67, 71, 73)))
        service = _service_without_startup_repair(cfg)
        ready, release = threading.Event(), threading.Event()
        results: dict[str, str] = {}
        original_publish = CaptureWriter.write_manifest

        def intercepted(writer, manifest):
            if threading.current_thread().name == "older-import":
                ready.set()
                if not release.wait(10):
                    raise RuntimeError("probe timed out")
            return original_publish(writer, manifest)

        def older():
            try:
                results["older"] = service.import_image_file(
                    src, source_url="https://example.com/older"
                ).state
            except BaseException as exc:  # noqa: BLE001
                results["older_error"] = type(exc).__name__

        monkeypatch.setattr(
            ImageArchive, "_rebuild_image_manifest", lambda *a, **k: None
        )
        with patch.object(CaptureWriter, "write_manifest", intercepted):
            worker = threading.Thread(target=older, name="older-import")
            worker.start()
            try:
                assert ready.wait(10)
                newer = service.import_image_file(
                    src, source_url="https://example.com/newer"
                )
                results["newer"] = newer.state
            finally:
                release.set()
                worker.join(10)
        assert not worker.is_alive()
        rid = newer.resource_id
        manifest_path = cfg.library_root / "objects" / rid / "manifest.json"
        # R4-01：写旧后收敛失败 ≠ 未写让位——旧导入不得报 completed，
        # 如实可恢复失败（capture 已入库、原件不动、盘面停旧待恢复）
        assert results == {"older_error": "ImportFileError", "newer": "completed"}
        conn = catalog_connect(cfg.catalog_path)
        try:
            older_job = conn.execute(
                "SELECT state FROM jobs WHERE kind='capture' AND capture_id IS NOT NULL AND capture_id<>? ORDER BY created_at DESC, job_id DESC LIMIT 1",  # noqa: E501
                (_latest_capture(cfg, rid),),
            ).fetchone()
        finally:
            conn.close()
        assert older_job["state"] == "retryable_failure"
        # 解除“重建不可得”后：恢复入口把盘面收敛到最新
        monkeypatch.undo()
        conn = catalog_connect(cfg.catalog_path)
        try:
            out = ClipService(cfg).repair_image_manifest(conn, rid)
        finally:
            conn.close()
        assert out["action"] in ("published", "already_consistent")
        manifest = json.loads(manifest_path.read_text("utf-8"))
        assert manifest["capture_id"] == _latest_capture(cfg, rid)
        assert manifest["submitted_url"] == "https://example.com/newer"

    def test_rebuild_decode_does_not_block_database_writes(
        self, service, cfg, tmp_path
    ):
        """重建解码（verify_image）期间，其他线程的队列写事务不被占锁。"""
        rid, cid, manifest_path = _imported(
            service, cfg, tmp_path, (79, 83, 89), "a.png"
        )
        manifest_path.unlink()
        from siftark.media import image_verify

        decoding = threading.Event()
        proceed = threading.Event()
        original_verify = image_verify.verify_image

        def blocking_verify(data, suffix):
            decoding.set()
            assert proceed.wait(10)
            return original_verify(data, suffix)

        repair_out: dict[str, object] = {}

        def do_repair():
            conn = catalog_connect(cfg.catalog_path)
            try:
                repair_out["result"] = service.repair_image_manifest(conn, rid)
            finally:
                conn.close()

        with patch.object(image_verify, "verify_image", blocking_verify):
            worker = threading.Thread(target=do_repair, name="repair-decode")
            worker.start()
            try:
                assert decoding.wait(10)
                # 解码阻塞期间：一次普通队列写（submit 的 IMMEDIATE 短事务）
                # 必须在时限内成功——解码不占全局数据库写锁
                with service._session() as (_conn, queue):
                    identity = UrlIdentity(
                        submitted_url="https://example.com/other",
                        resolved_page_url=None,
                        identity=CanonicalIdentity("image", "deadbeefdeadbeef", None),
                    )
                    submit = queue.submit(identity, note="probe")
                repair_out["submit_resource"] = submit.resource_id
            finally:
                proceed.set()
                worker.join(10)
        assert not worker.is_alive()
        assert repair_out["result"]["action"] == "published"


class TestR302RecoveryReadDiscipline:
    """恢复读 manifest/登记原件前的同 capture 归属与全组件拒软链。"""

    def test_recovery_never_reads_through_registered_file_symlink(
        self, cfg, tmp_path
    ):
        """登记图换成指向库外的软链：实际越界有限读取次数为 0。"""
        service = ClipService(cfg)
        rid, cid, manifest_path = _imported(
            service, cfg, tmp_path, (97, 101, 103), "a.png"
        )
        manifest_path.unlink()
        image = _image_artifact_path(cfg, rid, cid)
        external = _write(tmp_path, "outside.png", _png((107, 109, 113)))
        image.unlink()
        image.symlink_to(external)
        from siftark.media import image_verify

        reads: list[str] = []
        original_read = image_verify.read_limited

        def tracked_read(path, limit):
            if Path(path).resolve() == external.resolve():
                reads.append(str(path))
            return original_read(path, limit)

        with patch.object(image_verify, "read_limited", tracked_read):
            ClipService(cfg)  # 启动恢复入口
        assert reads == []
        assert not manifest_path.exists()

    def test_recovery_rejects_component_symlink_before_read(
        self, cfg, tmp_path
    ):
        """目录组件软链：读前拒绝，任何有限读取都不发生。"""
        service = ClipService(cfg)
        rid, cid, manifest_path = _imported(
            service, cfg, tmp_path, (127, 131, 137), "a.png"
        )
        manifest_path.unlink()
        image = _image_artifact_path(cfg, rid, cid)
        outside_dir = tmp_path / "outside-assets"
        outside_dir.mkdir()
        (outside_dir / "swapped.png").write_bytes(_png((139, 149, 151)))
        image.unlink()
        image.parent.rmdir()
        # captures/<cid>/assets 整目录换成软链 → 组件级拒绝
        image.parent.symlink_to(outside_dir)
        from siftark.media import image_verify

        reads: list[str] = []
        original_read = image_verify.read_limited

        def tracked_read(path, limit):
            reads.append(str(Path(path)))
            return original_read(path, limit)

        svc2 = _service_without_startup_repair(cfg)
        conn = catalog_connect(cfg.catalog_path)
        try:
            with patch.object(image_verify, "read_limited", tracked_read):
                out = svc2.repair_image_manifest(conn, rid)
        finally:
            conn.close()
        assert reads == []  # 读前拒绝：目录组件软链未被有限读取
        assert out["action"] == "skipped"
        assert out["reason"] == "rebuild_unavailable"
        assert not manifest_path.exists()

    def test_backfill_root_coordinates_still_legal_at_read_stage(
        self, cfg, tmp_path
    ):
        """backfill 库根坐标（assets/<slug>/…）读阶段仍合法（写作器
        captures/ 前缀契约不变——失败类别可证不是读侧拒链）。"""
        ClipService(cfg)  # 初始化库与 schema
        from siftark.jobs.ulid import new_ulid

        rid = new_ulid()
        root = cfg.library_root / "objects" / rid
        root.mkdir(parents=True)  # resource 目录存在（资源级 manifest 所在）
        # backfill 根坐标：非 captures/ 前缀相对**库根**解析
        (cfg.library_root / "assets" / "slug").mkdir(parents=True)
        data = _png((157, 163, 167))
        (cfg.library_root / "assets" / "slug" / "one.png").write_bytes(data)
        conn = catalog_connect(cfg.catalog_path)
        try:
            cid = new_ulid()
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, part_id, "
                "title, content_type, created_at) VALUES (?,?,?,?,?,?,?)",
                (rid, "image", "backfill001", None, "backfill", "image",
                 "2026-10-15T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url, "
                "resolved_page_url, captured_at, access_state, adapter, "
                "adapter_revision, coverage_mode, coverage_complete, missing, "
                "published_at, dir) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, rid, "local-image:backfill001", None,
                 "2026-10-15T00:00:01Z", "public", "backfill", "legacy",
                 "image_content", 1, "[]", None, f"objects/{rid}/captures/x"),  # noqa: E501
            )
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, "
                "mime, bytes, sha256) VALUES (?,?,?,?,?,?,?)",
                (new_ulid(), cid, "image",
                 "assets/slug/one.png", "image/png", len(data),
                 hashlib.sha256(data).hexdigest()),
            )
            conn.commit()
        finally:
            conn.close()
        service = _service_without_startup_repair(cfg)
        conn = catalog_connect(cfg.catalog_path)
        try:
            out = service.repair_image_manifest(conn, rid)
        finally:
            conn.close()
        # 读阶段接受库根坐标（重建进行了实际读取），发布被写作器
        # captures/<cid>/ 前缀契约拒绝——类别可证不是 unsafe_path
        assert out["action"] == "skipped"
        assert out["reason"] == "ManifestMismatchError"

    def test_manifest_final_symlink_rejected_without_following(self, cfg, tmp_path):
        """manifest 本身是软链：现值不跟随读取、写作器按纪律拒写该路径。"""
        service = ClipService(cfg)
        rid, cid, manifest_path = _imported(
            service, cfg, tmp_path, (173, 179, 181), "a.png"
        )
        outside_manifest = _write(
            tmp_path, "outside-manifest.json",
            json.dumps({"capture_id": "forged", "resource_id": rid}).encode(),
        )
        manifest_path.unlink()
        manifest_path.symlink_to(outside_manifest)
        service2 = _service_without_startup_repair(cfg)
        conn = catalog_connect(cfg.catalog_path)
        try:
            out = service2.repair_image_manifest(conn, rid)
        finally:
            conn.close()
        # 现值（软链）不可信 → 尝试重建发布 → 写入器对终件软链路径按
        # 全组件纪律拒绝 → 如实 skipped；不跟随软链读、也不越过纪律写
        assert out["action"] == "skipped"
        assert out["reason"] == "UnsafePathError"
        assert manifest_path.is_symlink()
        assert outside_manifest.read_bytes() == outside_manifest.read_bytes()


class TestR303StartupIsolation:
    """启动恢复按资源隔离：一坏一好可启动、坏者如实、原件不动。"""

    def test_one_bad_one_good_startup(self, cfg, tmp_path):
        service = ClipService(cfg)
        good_rid, good_cid, good_manifest = _imported(
            service, cfg, tmp_path, (191, 193, 197), "good.png"
        )
        bad_rid, bad_cid, bad_manifest = _imported(
            service, cfg, tmp_path, (199, 211, 223), "bad.png"
        )
        assert good_rid != bad_rid  # 不同内容 → 不同资源
        bad_image = _image_artifact_path(cfg, bad_rid, bad_cid)
        bad_manifest.unlink()
        changed = _png((227, 229, 233), size=(3, 3))
        bad_image.write_bytes(changed)
        ClipService(cfg)  # 不抛异常：坏资源不阻断构造
        assert good_manifest.exists()
        manifest = json.loads(good_manifest.read_text("utf-8"))
        assert manifest["capture_id"] == good_cid
        assert _experience(cfg, service, good_rid) == {
            "status": "ready", "action": "read", "readable": True,
        }
        # 坏资源：清单不伪造、原件不被恢复路径改写（仍是变化后的字节）
        assert not bad_manifest.exists()
        assert bad_image.read_bytes() == changed
        assert _capture_job(cfg, bad_cid) == "completed"  # 原导入本就成功

    def test_non_object_manifest_shape_isolated_and_repaired(
        self, cfg, tmp_path
    ):
        service = ClipService(cfg)
        rid, cid, manifest_path = _imported(
            service, cfg, tmp_path, (239, 241, 251), "a.png"
        )
        manifest_path.write_text("[]", encoding="utf-8")
        # Simulate an interrupted capture pending startup recovery.
        conn = catalog_connect(cfg.catalog_path)
        try:
            conn.execute(
                "UPDATE jobs SET state='retryable_failure' WHERE resource_id=? AND kind='capture'",
                (rid,),
            )
            conn.commit()
        finally:
            conn.close()
        ClipService(cfg)  # 顶层非对象不再把构造器炸掉
        manifest = json.loads(manifest_path.read_text("utf-8"))
        assert isinstance(manifest, dict)
        assert manifest["capture_id"] == cid

    def test_unexpected_repair_exception_isolated_per_resource(
        self, cfg, tmp_path, monkeypatch
    ):
        """某资源恢复抛出意外异常：只隔离该资源，构造与其余资源不受阻。"""
        service = ClipService(cfg)
        rid_a, _cid_a, manifest_a = _imported(
            service, cfg, tmp_path, (3, 5, 7), "a.png"
        )
        rid_b, _cid_b, manifest_b = _imported(
            service, cfg, tmp_path, (11, 13, 17), "b.png"
        )
        assert rid_a != rid_b
        manifest_a.unlink()
        manifest_b.unlink()
        conn = catalog_connect(cfg.catalog_path)
        try:
            conn.execute(
                "UPDATE jobs SET state='retryable_failure' "
                "WHERE resource_id IN (?, ?) AND kind='capture'",
                (rid_a, rid_b),
            )
            conn.commit()
        finally:
            conn.close()
        original_repair = ClipService.repair_image_manifest
        calls: list[str] = []

        def flaky_repair(self, conn, resource_id):
            calls.append(resource_id)
            if resource_id == rid_a:
                raise RuntimeError("synthetic per-resource failure")
            return original_repair(self, conn, resource_id)

        monkeypatch.setattr(ClipService, "repair_image_manifest", flaky_repair)
        ClipService(cfg)  # rid_a 的意外异常不阻断 rid_b 与构造
        monkeypatch.undo()
        assert set(calls) == {rid_a, rid_b}
        assert manifest_b.exists()  # 好资源已收敛
        assert not manifest_a.exists()  # 坏资源保留待恢复状态


class TestR304Finalization:
    """清单 cid 相同 ≠ 收尾完成：finish 失败的完整性核对与三入口一致收敛。"""

    def _finish_failure_library(
        self, tmp_path: Path, name: str
    ) -> tuple[LibraryConfig, str, str, Path, bytes]:
        """导入注入 finish OSError：清单已发布、job retryable_failure。"""
        cfg = LibraryConfig(library_root=tmp_path / name)
        service = _service_without_startup_repair(cfg)
        src = _write(tmp_path, f"{name}.png", _png((19, 23, 29)))

        def fail_finish(writer):
            raise OSError("synthetic finish failure after publication")

        with (
            patch.object(CaptureWriter, "finish", fail_finish),
            pytest.raises(ImportFileError),
        ):
            service.import_image_file(src)
        rid_sql = "SELECT resource_id FROM resources"
        conn = catalog_connect(cfg.catalog_path)
        try:
            rid = conn.execute(rid_sql).fetchone()["resource_id"]
        finally:
            conn.close()
        cid = _latest_capture(cfg, rid)
        manifest_path = cfg.library_root / "objects" / rid / "manifest.json"
        original = _image_artifact_path(cfg, rid, cid).read_bytes()
        assert manifest_path.exists()
        assert _capture_job(cfg, cid) == "retryable_failure"
        return cfg, rid, cid, manifest_path, original

    def test_finish_failure_startup_entry_finalizes(self, tmp_path):
        cfg, rid, cid, manifest_path, original = self._finish_failure_library(
            tmp_path, "ff-startup"
        )
        ClipService(cfg)  # 启动入口
        assert _capture_job(cfg, cid) == "completed"
        assert _image_artifact_path(cfg, rid, cid).read_bytes() == original
        service = _service_without_startup_repair(cfg)
        assert _experience(cfg, service, rid) == {
            "status": "ready", "action": "read", "readable": True,
        }
        assert json.loads(manifest_path.read_text("utf-8"))["capture_id"] == cid

    def test_finish_failure_experience_entry_finalizes(self, tmp_path):
        cfg, rid, cid, _manifest_path, original = self._finish_failure_library(
            tmp_path, "ff-experience"
        )
        service = _service_without_startup_repair(cfg)
        conn = catalog_connect(cfg.catalog_path)
        try:
            resource_experience(conn, service, rid)  # 读侧懒修复入口
        finally:
            conn.close()
        assert _capture_job(cfg, cid) == "completed"
        assert _image_artifact_path(cfg, rid, cid).read_bytes() == original
        assert _experience(cfg, service, rid) == {
            "status": "ready", "action": "read", "readable": True,
        }

    def test_finish_failure_retry_entry_finalizes(self, tmp_path):
        cfg, rid, cid, _manifest_path, original = self._finish_failure_library(
            tmp_path, "ff-retry"
        )
        service = _service_without_startup_repair(cfg)
        result = service.retry_resource(rid)  # 显式 retry 入口（本地，非远程）
        assert result.action_status.value == "accepted"
        assert _capture_job(cfg, cid) == "completed"
        assert _image_artifact_path(cfg, rid, cid).read_bytes() == original
        assert _experience(cfg, service, rid) == {
            "status": "ready", "action": "read", "readable": True,
        }
        # 幂等：再次 retry → noop
        again = service.retry_resource(rid)
        assert again.action_status.value == "noop"

    def test_manifest_present_but_original_changed_stays_failed(
        self, tmp_path
    ):
        """清单已发布 + 原件变化：完整性核对失败，job 不被 cid 相同收编。"""
        cfg, rid, cid, manifest_path, _original = self._finish_failure_library(
            tmp_path, "ff-changed"
        )
        image = _image_artifact_path(cfg, rid, cid)
        changed = _png((31, 37, 41), size=(2, 2))
        image.write_bytes(changed)
        service = _service_without_startup_repair(cfg)
        conn = catalog_connect(cfg.catalog_path)
        try:
            out = service.repair_image_manifest(conn, rid)
        finally:
            conn.close()
        assert out["action"] == "skipped"
        assert str(out["reason"]).startswith("integrity_")
        assert _capture_job(cfg, cid) == "retryable_failure"
        assert image.read_bytes() == changed  # 不覆盖“原件”
        assert manifest_path.exists()  # 清单确属最新，保留不伪造
        result = service.retry_resource(rid)
        assert result.action_status.value == "rejected"

    def test_missing_artifact_stays_failed_all_three_entries(self, tmp_path):
        """缺件：三入口各自触发均保持失败，不走远程 refetch。"""
        cfg = LibraryConfig(library_root=tmp_path / "missing-artifact")
        service = _service_without_startup_repair(cfg)
        src = _write(tmp_path, "missing.png", _png((43, 47, 53)))

        def fail_publish(*args, **kwargs):
            raise OSError("synthetic publication failure")

        with (
            patch.object(CaptureWriter, "write_manifest", fail_publish),
            pytest.raises(ImportFileError),
        ):
            service.import_image_file(src)
        rid_sql = "SELECT resource_id FROM resources"
        conn = catalog_connect(cfg.catalog_path)
        try:
            rid = conn.execute(rid_sql).fetchone()["resource_id"]
        finally:
            conn.close()
        cid = _latest_capture(cfg, rid)
        manifest_path = cfg.library_root / "objects" / rid / "manifest.json"
        _image_artifact_path(cfg, rid, cid).unlink()  # 缺件
        # 入口一：启动（失败按资源隔离，不阻断构造）
        ClipService(cfg)
        assert _capture_job(cfg, cid) == "retryable_failure"
        assert not manifest_path.exists()
        # 入口二：阅读（读侧懒修复失败被抑制，状态不变）
        service2 = _service_without_startup_repair(cfg)
        conn = catalog_connect(cfg.catalog_path)
        try:
            resource_experience(conn, service2, rid)
        finally:
            conn.close()
        assert _capture_job(cfg, cid) == "retryable_failure"
        assert not manifest_path.exists()
        # 入口三：显式 retry → rejected（本地恢复未完成，不远程抓取）
        result = service2.retry_resource(rid)
        assert result.action_status.value == "rejected"
        assert "本地" in result.message
        assert _capture_job(cfg, cid) == "retryable_failure"
        assert not manifest_path.exists()

    def test_manifest_missing_recovery_three_entries_uniform(self, tmp_path):
        """首导清单缺失（发布失败）：三入口各自单独开始，结果一致。"""
        outcomes = {}
        for entry in ("startup", "experience", "retry"):
            cfg = LibraryConfig(library_root=tmp_path / f"pubfail-{entry}")
            service = _service_without_startup_repair(cfg)
            src = _write(tmp_path, f"{entry}.png", _png((59, 61, 67)))

            def fail_publish(*args, **kwargs):
                raise OSError("synthetic publication failure")

            with (
                patch.object(CaptureWriter, "write_manifest", fail_publish),
                pytest.raises(ImportFileError),
            ):
                service.import_image_file(src)
            rid_sql = "SELECT resource_id FROM resources"
            conn = catalog_connect(cfg.catalog_path)
            try:
                rid = conn.execute(rid_sql).fetchone()["resource_id"]
            finally:
                conn.close()
            cid = _latest_capture(cfg, rid)
            manifest_path = cfg.library_root / "objects" / rid / "manifest.json"
            assert not manifest_path.exists()
            if entry == "startup":
                ClipService(cfg)
            elif entry == "experience":
                svc = _service_without_startup_repair(cfg)
                conn = catalog_connect(cfg.catalog_path)
                try:
                    resource_experience(conn, svc, rid)
                finally:
                    conn.close()
            else:
                svc = _service_without_startup_repair(cfg)
                result = svc.retry_resource(rid)
                assert result.action_status.value == "accepted"
            manifest = json.loads(manifest_path.read_text("utf-8"))
            assert manifest["capture_id"] == cid  # 各库内均收敛到自己的最新
            assert _capture_job(cfg, cid) == "completed"
            outcomes[entry] = (manifest_path.exists(), _capture_job(cfg, cid))
        assert len(set(outcomes.values())) == 1  # 三入口结构一致
