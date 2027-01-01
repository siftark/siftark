"""R14-T01r5 R4-01..03：发布结果准确消费与本地收尾终态的专项矩阵。

全部离线：tmp 假库根 + Pillow 合成图片（零网络、零云模型、零真实库根、
零凭证）。对应独立复核 R4-01..03 的有限处置（R4-04 为检查点契约，无
业务断言）：

- R4-01 区分「未写清单便让位」与「写旧后收敛失败」：后者任何调用者不
  得报 completed；受控交错下先核对**再次恢复前**的盘面/任务/返回值/
  用户状态，再验下一次本地恢复。
- R4-02 本地收尾闭包：retryable_failure、无活动执行的 probing（真子
  进程 exit73）、半推进 content_saved 三状态 × 完整/缺件 × 三入口
  （启动/阅读/显式 retry 各自隔离）；完整性通过且 DB 真实到达终态才
  finalized；推进失败不吞；活 owner/租约受保护；不重导、不远程抓取。
- R4-03 当前缺图准确显示：好图绿色 ready；坏图（本体缺失/恢复未完成）
  琥珀色局部提示且阅读入口保留；历史成功 job 与元数据阅读不动。

注意：图片身份 = 内容 sha256（并发场景复用同一源文件）；合成色值 ≤255。
"""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import shutil
import sqlite3
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from siftark.application.experience import resource_experience
from siftark.catalog import connect as catalog_connect
from siftark.jobs.queue import JobQueue
from siftark.jobs.states import JobState
from siftark.objects.writer import CaptureWriter
from siftark.service import ClipService, ImportFileError, LibraryConfig
from siftark.service.image_archive import ImageArchive


def _png(color=(51, 59, 67), size=(5, 4)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def cfg(tmp_path: Path) -> LibraryConfig:
    return LibraryConfig(library_root=tmp_path / "libroot")


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    f = tmp_path / name
    f.write_bytes(data)
    return f


def _service_without_startup_repair(cfg: LibraryConfig) -> ClipService:
    with patch.object(ClipService, "_repair_image_manifests", lambda self: None):
        return ClipService(cfg)


def _rid_cid(cfg: LibraryConfig) -> tuple[str, str]:
    conn = catalog_connect(cfg.catalog_path)
    try:
        rid_sql = "SELECT resource_id FROM resources"
        rid = conn.execute(rid_sql).fetchone()["resource_id"]
        cid_sql = "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1"  # noqa: E501
        cid = conn.execute(cid_sql, (rid,)).fetchone()["capture_id"]
    finally:
        conn.close()
    return rid, cid


def _capture_job_state(cfg: LibraryConfig, cid: str) -> str | None:
    job_sql = "SELECT state FROM jobs WHERE capture_id=? AND kind='capture' ORDER BY created_at DESC, job_id DESC LIMIT 1"  # noqa: E501
    conn = catalog_connect(cfg.catalog_path)
    try:
        row = conn.execute(job_sql, (cid,)).fetchone()
        return row["state"] if row else None
    finally:
        conn.close()


def _image_path(cfg: LibraryConfig, rid: str, cid: str) -> Path:
    art_sql = "SELECT path FROM artifacts WHERE capture_id=? AND kind='image' ORDER BY created_at, artifact_id LIMIT 1"  # noqa: E501
    conn = catalog_connect(cfg.catalog_path)
    try:
        rel = conn.execute(art_sql, (cid,)).fetchone()["path"]
    finally:
        conn.close()
    return cfg.library_root / "objects" / rid / rel


def _manifest_path(cfg: LibraryConfig, rid: str) -> Path:
    return cfg.library_root / "objects" / rid / "manifest.json"


def _experience(cfg: LibraryConfig, service: ClipService, rid: str) -> dict:
    conn = catalog_connect(cfg.catalog_path)
    try:
        state = resource_experience(conn, service, rid)
    finally:
        conn.close()
    return {
        key: state.get(key)
        for key in ("status", "label", "action", "readable", "tone")
    }


def _manifest_is_latest(cfg: LibraryConfig, rid: str) -> bool:
    path = _manifest_path(cfg, rid)
    if not path.exists():
        return False
    conn = catalog_connect(cfg.catalog_path)
    try:
        cid_sql = "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1"  # noqa: E501
        latest = conn.execute(cid_sql, (rid,)).fetchone()["capture_id"]
    finally:
        conn.close()
    return json.loads(path.read_text("utf-8"))["capture_id"] == latest


# --------------------------------------------------------------- 状态工厂

def _make_retryable_failure(base: Path, name: str) -> LibraryConfig:
    """清单已发布 + finish 失败 → job retryable_failure。"""
    cfg = LibraryConfig(library_root=base / name)
    service = _service_without_startup_repair(cfg)
    src = _write(base, f"{name}.png", _png())

    def fail_finish(writer):
        raise OSError("synthetic finish failure after publication")

    with (
        patch.object(CaptureWriter, "finish", fail_finish),
        pytest.raises(ImportFileError),
    ):
        service.import_image_file(src)
    return cfg


def _make_probing_exit73(base: Path, name: str) -> LibraryConfig:
    """真子进程在 write_manifest 后 exit(73) → job probing、owner null。"""
    cfg = LibraryConfig(library_root=base / name)
    src = _write(base, f"{name}.png", _png())

    def abrupt_import():
        service = ClipService(cfg)

        def exit_after_publish(writer):
            os._exit(73)

        with patch.object(CaptureWriter, "finish", exit_after_publish):
            service.import_image_file(src)

    ctx = multiprocessing.get_context("fork")
    process = ctx.Process(target=abrupt_import)
    process.start()
    process.join(10)
    assert not process.is_alive()
    assert process.exitcode == 73
    rid, cid = _rid_cid(cfg)
    assert _capture_job_state(cfg, cid) == "probing"
    return cfg


def _make_content_saved(base: Path, name: str) -> LibraryConfig:
    """最终 completed 写入失败的半推进形态 → job content_saved。"""
    cfg = _make_retryable_failure(base, name)
    service = _service_without_startup_repair(cfg)
    rid, cid = _rid_cid(cfg)
    job_id_sql = "SELECT job_id FROM jobs WHERE capture_id=? AND kind='capture' ORDER BY created_at DESC, job_id DESC LIMIT 1"  # noqa: E501
    with service._session() as (conn, queue):
        job_id = conn.execute(job_id_sql, (cid,)).fetchone()["job_id"]
        queue.transition(job_id, JobState.QUEUED)
        queue.transition(job_id, JobState.PROBING)
        queue.transition(job_id, JobState.METADATA_SAVED)
        queue.transition(job_id, JobState.CONTENT_SAVED)
    assert _capture_job_state(cfg, cid) == "content_saved"
    return cfg


STATE_FACTORIES = {
    "retryable_failure": _make_retryable_failure,
    "probing": _make_probing_exit73,
    "content_saved": _make_content_saved,
}


def _copy_library(cfg: LibraryConfig, base: Path, name: str) -> LibraryConfig:
    shutil.copytree(cfg.library_root, base / name)
    return LibraryConfig(library_root=base / name)


class TestR401PublishOutcomeHonesty:
    """R4-01：写旧后收敛失败 ≠ 未写让位；任何调用者不得报 completed。"""

    def test_stale_write_unrecovered_is_failure_not_completed(
        self, cfg, tmp_path
    ):
        """受控旧者写回+重建不可得：旧导入如实失败、任务待恢复、盘面停旧；
        随后的本地恢复（材料恢复）才收敛——两次事实分开断言。"""
        src = _write(tmp_path, "same.png", _png((71, 73, 79)))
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

        with (
            patch.object(ImageArchive, "_rebuild_image_manifest", return_value=None),
            patch.object(CaptureWriter, "write_manifest", intercepted),
        ):
            worker = threading.Thread(target=older, name="older-import")
            worker.start()
            try:
                assert ready.wait(10)
                newer = service.import_image_file(
                    src, source_url="https://example.com/newer"
                )
            finally:
                release.set()
                worker.join(10)
            # ---- 再次恢复之前的事实（不得靠重开修好来掩盖）----
            # 重建仍被置 None：连读侧懒修复也无法收敛，展示必须停旧
            assert not worker.is_alive()
            assert results == {"older_error": "ImportFileError"}
            assert newer.state == "completed"
            conn = catalog_connect(cfg.catalog_path)
            try:
                cid_sql = "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1"  # noqa: E501
                latest_cid = conn.execute(cid_sql, (newer.resource_id,)).fetchone()["capture_id"]
                older_rows = conn.execute(
                    "SELECT state FROM jobs WHERE kind='capture' AND capture_id IS NOT NULL AND capture_id<>?",  # noqa: E501
                    (latest_cid,),
                ).fetchall()
            finally:
                conn.close()
            assert [r["state"] for r in older_rows] == ["retryable_failure"]
            assert not _manifest_is_latest(cfg, newer.resource_id)
            exp = _experience(cfg, service, newer.resource_id)
            assert exp["status"] == "needs_content"  # 非绿色「图片已保存」
            assert exp["label"] == "图片清单未恢复"
            assert exp["action"] == "read"  # 阅读入口保留
        assert not worker.is_alive()
        # ---- 下一次本地恢复（材料恢复）收敛 ----
        ClipService(cfg)
        assert _manifest_is_latest(cfg, newer.resource_id)
        assert _capture_job_state(cfg, _rid_cid(cfg)[1]) == "completed"
        # 旧者 job 如实保留 retryable_failure（其导入确实未收敛，不被
        # 静默改写 completed；清单按资源收敛到最新 capture）
        conn = catalog_connect(cfg.catalog_path)
        try:
            latest_cid = conn.execute(
                "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1",  # noqa: E501
                (newer.resource_id,),
            ).fetchone()["capture_id"]
            older_rows = conn.execute(
                "SELECT state FROM jobs WHERE kind='capture' AND capture_id IS NOT NULL AND capture_id<>?",  # noqa: E501
                (latest_cid,),
            ).fetchall()
        finally:
            conn.close()
        assert [r["state"] for r in older_rows] == ["retryable_failure"]

    def test_clean_yield_not_latest_still_completes(self, cfg, tmp_path):
        """较新者先完成、旧者未写任何清单 → 干净让位，导入照常完成。"""
        src = _write(tmp_path, "same.png", _png((83, 89, 97)))
        service = ClipService(cfg)
        newer = service.import_image_file(
            src, source_url="https://example.com/newer"
        )
        older = service.import_image_file(
            src, source_url="https://example.com/older"
        )
        assert older.state == "completed"
        assert newer.state == "completed"
        assert _manifest_is_latest(cfg, newer.resource_id)
        assert _experience(cfg, service, newer.resource_id)["status"] == "ready"


class TestR402LocalFinalizationMatrix:
    """R4-02：三状态 × 完整/缺件 × 三入口；推进失败不吞；活 owner 保护。"""

    @pytest.mark.parametrize("state_name", sorted(STATE_FACTORIES))
    def test_complete_assets_each_entry_finalizes(self, tmp_path, state_name):
        """完整资产：启动/阅读/显式 retry 各自单独开始 → DB 真实 completed。"""
        base = tmp_path / f"full-{state_name}"
        base.mkdir()
        source_cfg = STATE_FACTORIES[state_name](base, "source")
        for entry in ("startup", "experience", "retry"):
            cfg = _copy_library(source_cfg, base, f"{entry}")
            rid, cid = _rid_cid(cfg)
            manifest = _manifest_path(cfg, rid)
            assert manifest.exists()  # 三种状态的清单都已发布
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
            assert _capture_job_state(cfg, cid) == "completed"
            assert _manifest_is_latest(cfg, rid)

    @pytest.mark.parametrize("state_name", sorted(STATE_FACTORIES))
    def test_missing_assets_stay_failed_all_entries(self, tmp_path, state_name):
        """缺件（图本体删除）：三入口各自触发均不完成、不异常、不远程。"""
        base = tmp_path / f"missing-{state_name}"
        base.mkdir()
        cfg = STATE_FACTORIES[state_name](base, "source")
        rid, cid = _rid_cid(cfg)
        _image_path(cfg, rid, cid).unlink()
        before = _capture_job_state(cfg, cid)
        # 入口一：启动（按资源隔离，不阻断构造）
        ClipService(cfg)
        assert _capture_job_state(cfg, cid) == before
        # 入口二：阅读（读侧懒修复失败被抑制，状态不变）
        svc = _service_without_startup_repair(cfg)
        conn = catalog_connect(cfg.catalog_path)
        try:
            resource_experience(conn, svc, rid)
        finally:
            conn.close()
        assert _capture_job_state(cfg, cid) == before
        # 入口三：显式 retry → rejected（完整性失败，不伪装成功）
        result = svc.retry_resource(rid)
        assert result.action_status.value == "rejected"
        assert "integrity_" in result.message
        assert _capture_job_state(cfg, cid) == before

    def test_transition_failure_not_swallowed(self, tmp_path):
        """最终 completed 写失败：retry 如实 rejected、job 半推进 content_saved；
        故障解除后重开收敛（两个事实分开断言）。"""
        base = tmp_path / "transition-failure"
        base.mkdir()
        cfg = _make_retryable_failure(base, "source")
        rid, cid = _rid_cid(cfg)
        service = _service_without_startup_repair(cfg)
        transition = JobQueue.transition

        def fail_final(queue, job_id, to_state, **kwargs):
            if JobState(to_state) is JobState.COMPLETED:
                raise sqlite3.OperationalError("synthetic final write failure")
            return transition(queue, job_id, to_state, **kwargs)

        with patch.object(JobQueue, "transition", fail_final):
            result = service.retry_resource(rid)
        assert result.action_status.value == "rejected"
        assert "未完成" in result.message  # 不宣称「已收至完成」
        assert "finalize_failed:OperationalError" in result.message  # 原因不吞
        assert _capture_job_state(cfg, cid) == "content_saved"  # 半推进保留
        # 故障解除：重开（启动入口）从 content_saved 收敛
        ClipService(cfg)
        assert _capture_job_state(cfg, cid) == "completed"
        assert _experience(cfg, service, rid)["status"] == "ready"

    def test_live_owner_and_lease_protected(self, tmp_path):
        """活 owner/未过期租约的 probing：三入口都不抢占；释放后才收敛。"""
        base = tmp_path / "live-owner"
        base.mkdir()
        cfg = _make_probing_exit73(base, "source")
        rid, cid = _rid_cid(cfg)
        # 注入在场执行：活 owner + 未过期租约
        conn = catalog_connect(cfg.catalog_path)
        try:
            conn.execute(
                "UPDATE jobs SET owner=?, lease_expires_at=? WHERE capture_id=? AND kind='capture'",
                ("live-worker-1", "2999-01-01T00:00:00Z", cid),
            )
            conn.commit()
        finally:
            conn.close()
        # 启动/阅读不改动
        ClipService(cfg)
        assert _capture_job_state(cfg, cid) == "probing"
        svc = _service_without_startup_repair(cfg)
        conn = catalog_connect(cfg.catalog_path)
        try:
            resource_experience(conn, svc, rid)
        finally:
            conn.close()
        assert _capture_job_state(cfg, cid) == "probing"
        # 显式 retry：如实 rejected（在场执行保护），DB 不动
        result = svc.retry_resource(rid)
        assert result.action_status.value == "rejected"
        assert "owner_active" in result.message
        assert _capture_job_state(cfg, cid) == "probing"
        # 在场执行释放（模拟 worker 退出后租约清理）→ retry 收敛
        conn = catalog_connect(cfg.catalog_path)
        try:
            conn.execute(
                "UPDATE jobs SET owner=NULL, lease_expires_at=NULL WHERE capture_id=? AND kind='capture'",  # noqa: E501
                (cid,),
            )
            conn.commit()
        finally:
            conn.close()
        result = svc.retry_resource(rid)
        assert result.action_status.value == "accepted"
        assert _capture_job_state(cfg, cid) == "completed"


class TestR403MissingImageDisplay:
    """R4-03：坏图准确局部提示；好图绿色不混淆；历史 job 与原件不动。"""

    def test_one_bad_one_good_display(self, cfg, tmp_path):
        service = ClipService(cfg)
        src_good = _write(tmp_path, "good.png", _png((101, 103, 107)))
        src_bad = _write(tmp_path, "bad.png", _png((109, 113, 127)))
        good = service.import_image_file(src_good)
        bad = service.import_image_file(src_bad)
        assert good.resource_id != bad.resource_id
        conn = catalog_connect(cfg.catalog_path)
        try:
            bad_cid_sql = "SELECT capture_id FROM captures WHERE resource_id=?"
            bad_cid = conn.execute(bad_cid_sql, (bad.resource_id,)).fetchone()["capture_id"]
        finally:
            conn.close()
        _image_path(cfg, bad.resource_id, bad_cid).unlink()
        _manifest_path(cfg, bad.resource_id).unlink()
        ClipService(cfg)  # 启动恢复尝试（坏者无法补）
        retry = service.retry_resource(bad.resource_id)
        assert retry.action_status.value == "rejected"
        good_exp = _experience(cfg, service, good.resource_id)
        assert good_exp["status"] == "ready"
        assert good_exp["label"] == "图片已保存"
        assert good_exp["tone"] == "green"
        bad_exp = _experience(cfg, service, bad.resource_id)
        assert bad_exp["status"] == "needs_content"
        assert bad_exp["label"] == "图片本体缺失"
        assert bad_exp["tone"] == "amber"
        assert bad_exp["action"] == "read"  # 阅读入口保留
        assert bad_exp["readable"] is True  # 元数据/历史仍可读
        # 历史 job 不改写（原导入成功的 completed 保留）
        assert _capture_job_state(cfg, bad_cid) == "completed"

    def test_missing_original_with_manifest_display(self, cfg, tmp_path):
        """图本体缺失、清单仍在 → missing_original 提示（启动后依旧准确）。"""
        service = ClipService(cfg)
        src = _write(tmp_path, "one.png", _png((131, 137, 139)))
        first = service.import_image_file(src)
        rid, cid = _rid_cid(cfg)
        _image_path(cfg, rid, cid).unlink()
        ClipService(cfg)  # 清单在且最新、job completed → 无恢复动作
        exp = _experience(cfg, service, first.resource_id)
        assert exp["label"] == "图片本体缺失"
        assert exp["status"] == "needs_content"
        assert exp["tone"] == "amber"

    def test_recovery_incomplete_display_when_repair_unavailable(self, cfg, tmp_path):
        """清单缺失且本轮重建不可得 → recovery_incomplete 提示（琥珀非绿）。"""
        service = ClipService(cfg)
        src = _write(tmp_path, "two.png", _png((149, 151, 157)))
        first = service.import_image_file(src)
        _manifest_path(cfg, first.resource_id).unlink()
        svc = _service_without_startup_repair(cfg)
        # 本轮恢复不可得（重建 None → 读侧懒修复失败被抑制）：
        # 展示必须如实停「清单未恢复」，不得回退成绿色已保存
        conn = catalog_connect(cfg.catalog_path)
        try:
            with patch.object(
                ImageArchive, "_rebuild_image_manifest", return_value=None
            ):
                state = resource_experience(conn, svc, first.resource_id)
        finally:
            conn.close()
        assert state["label"] == "图片清单未恢复"
        assert state["status"] == "needs_content"
        assert state["tone"] == "amber"
        assert state["action"] == "read"
        # 重建材料恢复可用后，下一次入口即收敛（与 R4-01 收敛路径一致）
        conn = catalog_connect(cfg.catalog_path)
        try:
            state = resource_experience(conn, svc, first.resource_id)
        finally:
            conn.close()
        assert state["label"] == "图片已保存"
        assert state["status"] == "ready"
