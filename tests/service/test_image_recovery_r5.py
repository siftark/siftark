"""R14-T01r6 R5-01：真实在场图片导入保护（跨进程在场/接管判据）。

全部离线：tmp 合成库 + Pillow 合成图（零网络、零云模型、零真实库根、
零凭证）。审查反例（t01r5-active-import-probe.py）的三个实测终点：

1. 真实 ``import_image_file`` 在 finish 处仍在执行（真 finish 调用点事件
   暂停，非改 job 行/虚构 owner）→ 同进程阅读懒恢复不得抢先 completed，
   释放后原调用**正常 completed**（不再 IllegalTransition）；
2. 同上暂停窗 → **另一真实进程**（spawn 全新解释器）ClipService 启动
   恢复同样不抢先，子进程正常退出，释放后原调用正常 completed；
3. 真实子进程在发布后 finish 前 os._exit(73) 的已死现场 → 持有者进程
   已死，本地恢复**立即可接管**（不等租约），completed 后持有字段清空。

诚实边界：finish 真实失败仍 ImportFileError + retryable_failure，且失败
路径**释放在场登记**（恢复入口方可接管——既有离线矩阵语义不回退）；
正常导入全程实际持有 owner/lease（不是测试手工写入）。
"""

from __future__ import annotations

import contextlib
import io
import multiprocessing
import os
import socket
import sqlite3
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from siftark.application.experience import resource_experience
from siftark.catalog import connect as catalog_connect
from siftark.objects.writer import CaptureWriter
from siftark.service import ClipService, ImportFileError, LibraryConfig
from siftark.service.image_archive import ImageArchive


def _png(color=(41, 43, 47), size=(4, 3)) -> bytes:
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


def _job_row(cfg: LibraryConfig, rid: str) -> dict:
    conn = catalog_connect(cfg.catalog_path)
    try:
        row = conn.execute(
            "SELECT j.job_id, j.state, j.owner, j.lease_expires_at FROM jobs j JOIN resources r ON r.resource_id=j.resource_id WHERE j.kind='capture' AND r.resource_id=? ORDER BY j.created_at DESC, j.job_id DESC LIMIT 1",  # noqa: E501
            (rid,),
        ).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _rid_of_first_resource(cfg: LibraryConfig) -> str:
    conn = catalog_connect(cfg.catalog_path)
    try:
        return conn.execute("SELECT resource_id FROM resources").fetchone()["resource_id"]
    finally:
        conn.close()


def _delayed_finish_gate(ready: threading.Event, release: threading.Event):
    """真 finish 调用点暂停：原调用线程在场、finish 本体仍会执行。"""
    original = CaptureWriter.finish

    def delayed(writer):
        ready.set()
        if not release.wait(10):
            raise RuntimeError("synthetic finish timeout")
        return original(writer)

    return delayed


def _child_startup_recovery(library_root: str) -> None:
    """spawn 子进程入口：全新解释器进程里做真实启动恢复（R5-01 终点2）。"""
    from siftark.service import ClipService, LibraryConfig

    ClipService(LibraryConfig(library_root=Path(library_root)))


def _service_without_startup_repair(cfg: LibraryConfig) -> ClipService:
    """构造时压制启动遍历修复（隔离验证单个恢复入口）。"""
    with patch.object(ClipService, "_repair_image_manifests", lambda self: None):
        return ClipService(cfg)


class TestR501LiveImportProtection:
    """R5-01 三实测终点：同进程阅读 / 跨进程启动不抢先；exit73 可接管。"""

    def test_same_process_read_does_not_preempt_live_import(self, cfg, tmp_path):
        src = _write(tmp_path, "live.png", _png((53, 59, 61)))
        service = ClipService(cfg)
        ready, release = threading.Event(), threading.Event()
        outcome: dict[str, str] = {}

        def do_import():
            try:
                outcome["state"] = service.import_image_file(src).state
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = type(exc).__name__

        with patch.object(CaptureWriter, "finish", _delayed_finish_gate(ready, release)):
            thread = threading.Thread(target=do_import, name="live-original-image-import")
            thread.start()
            try:
                assert ready.wait(10)
                rid = _rid_of_first_resource(cfg)
                before = _job_row(cfg, rid)
                # 原导入真实持有在场登记（非手工 owner）
                assert before["state"] == "probing"
                assert before["owner"] == ImageArchive.import_owner()
                assert before["lease_expires_at"]
                assert thread.is_alive()
                # 同进程阅读懒恢复：不得抢先 completed
                conn = catalog_connect(cfg.catalog_path)
                try:
                    exp = resource_experience(conn, service, rid)
                finally:
                    conn.close()
                assert exp["status"] == "working"  # 页面如实（导入进行中）
                during = _job_row(cfg, rid)
                assert during["state"] == "probing"  # 恢复未抢
                # 显式 retry 同样让路
                retry = service.retry_resource(rid)
                assert retry.action_status.value == "rejected"
                assert "owner_active" in retry.message
                assert _job_row(cfg, rid)["state"] == "probing"
            finally:
                release.set()
                thread.join(10)
        assert not thread.is_alive()
        # 释放后原调用正常收尾（此前是 IllegalTransition 失败）
        assert outcome == {"state": "completed"}
        final = _job_row(cfg, _rid_of_first_resource(cfg))
        assert final["state"] == "completed"
        assert final["owner"] is None  # 成功路径释放在场登记
        assert final["lease_expires_at"] is None

    def test_separate_process_startup_does_not_preempt_live_import(self, cfg, tmp_path):
        src = _write(tmp_path, "cross.png", _png((67, 71, 73)))
        service = ClipService(cfg)
        ready, release = threading.Event(), threading.Event()
        outcome: dict[str, str] = {}

        def do_import():
            try:
                outcome["state"] = service.import_image_file(src).state
            except BaseException as exc:  # noqa: BLE001
                outcome["error"] = type(exc).__name__

        with patch.object(CaptureWriter, "finish", _delayed_finish_gate(ready, release)):
            thread = threading.Thread(target=do_import, name="live-original-image-import")
            thread.start()
            try:
                assert ready.wait(10)
                rid = _rid_of_first_resource(cfg)
                before = _job_row(cfg, rid)
                assert before["state"] == "probing"
                assert before["owner"]  # 真实持有（另一进程可核验）
                # 另一真实进程（spawn 全新解释器）：正常启动恢复，不抢先
                ctx = multiprocessing.get_context("spawn")
                child = ctx.Process(target=_child_startup_recovery, args=(str(cfg.library_root),))
                child.start()
                child.join(30)
                assert not child.is_alive()
                assert child.exitcode == 0
                during = _job_row(cfg, rid)
                assert during["state"] == "probing"  # 启动恢复未抢
                assert during["owner"] == before["owner"]
                assert thread.is_alive()
            finally:
                release.set()
                thread.join(10)
        assert not thread.is_alive()
        assert outcome == {"state": "completed"}  # 原调用正常完成
        final = _job_row(cfg, _rid_of_first_resource(cfg))
        assert final["state"] == "completed"
        assert final["owner"] is None

    def test_exit73_dead_holder_is_taken_over_immediately(self, cfg, tmp_path):
        """真实 exit73 已死现场：持有者进程死亡 → 不等租约立即接管。"""
        src = _write(tmp_path, "dead.png", _png((79, 83, 89)))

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
        rid = _rid_of_first_resource(cfg)
        left = _job_row(cfg, rid)
        assert left["state"] == "probing"
        assert left["owner"]  # 死亡持有者的登记仍在
        assert left["lease_expires_at"]  # 租约未到期
        # 判据：同 owner 可核验为已死（不猜测、不等待租约过期）
        assert ImageArchive._holder_process_alive(left["owner"]) is False
        # 本地接管：启动恢复立即收尾并清持有字段
        ClipService(cfg)
        final = _job_row(cfg, rid)
        assert final["state"] == "completed"
        assert final["owner"] is None
        assert final["lease_expires_at"] is None

    def test_finish_real_failure_releases_hold_and_stays_honest(self, cfg, tmp_path):
        """finish 真实失败：诚实 ImportFileError + retryable_failure，且
        释放在场登记（恢复入口可接管——不因保护而永久卡死）。"""

        def fail_finish(writer):
            raise OSError("synthetic finish failure")

        service = ClipService(cfg)
        src = _write(tmp_path, "fail.png", _png((97, 101, 103)))
        with (
            patch.object(CaptureWriter, "finish", fail_finish),
            pytest.raises(ImportFileError),
        ):
            service.import_image_file(src)
        rid = _rid_of_first_resource(cfg)
        row = _job_row(cfg, rid)
        assert row["state"] == "retryable_failure"
        assert row["owner"] is None  # 失败释放——可被本地恢复接管
        assert row["lease_expires_at"] is None
        ClipService(cfg)
        assert _job_row(cfg, rid)["state"] == "completed"


class TestR501LivenessCriterion:
    """在场判据单元语义（进程存活优先、租约兜底、不猜测未知形态）。"""

    def test_owner_token_format_and_self_liveness(self):
        token = ImageArchive.import_owner()
        assert token.startswith(ImageArchive._IMPORT_OWNER_PREFIX)
        assert token.endswith(f":{os.getpid()}")
        assert ImageArchive._holder_process_alive(token) is True

    def test_unverifiable_owner_falls_back_to_lease(self):
        # 手工/异机 owner：不猜测生死——有租约按租约，无租约保守在场
        assert ImageArchive._holder_process_alive("live-worker-1") is None
        assert ImageArchive._holder_process_alive(None) is None
        assert ImageArchive._job_execution_live("live-worker-1", "2999-01-01T00:00:00Z")
        assert ImageArchive._job_execution_live("live-worker-1", None)
        assert not ImageArchive._job_execution_live("live-worker-1", "2000-01-01T00:00:00Z")
        assert not ImageArchive._job_execution_live(None, None)

    def test_dead_pid_holder_is_not_live_despite_fresh_lease(self):
        """已死 pid + 未过期租约（真实 exit73 现场）→ 判不在场。"""
        ctx = multiprocessing.get_context("fork")
        child = ctx.Process(target=lambda: None)
        child.start()
        child.join(10)
        assert not child.is_alive()
        token = f"{ImageArchive._IMPORT_OWNER_PREFIX}{socket.gethostname()}:{child.pid}"
        assert ImageArchive._holder_process_alive(token) is False
        assert not ImageArchive._job_execution_live(token, "2999-01-01T00:00:00Z")

    def test_live_import_job_row_shows_real_hold(self, cfg, tmp_path):
        """正常导入进行中（真 finish 暂停）：job 行的 owner/lease 是导入
        自己写的跨进程可见持有，不是测试手工注入；队列原语语义核对。"""
        src = _write(tmp_path, "hold.png", _png((107, 109, 113)))
        service = ClipService(cfg)
        ready, release = threading.Event(), threading.Event()
        seen: dict[str, str] = {}

        def do_import():
            with contextlib.suppress(BaseException):  # noqa: BLE001 — 结果经 DB 断言
                service.import_image_file(src)

        with patch.object(CaptureWriter, "finish", _delayed_finish_gate(ready, release)):
            thread = threading.Thread(target=do_import)
            thread.start()
            try:
                assert ready.wait(10)
                row = _job_row(cfg, _rid_of_first_resource(cfg))
                seen["owner"] = row["owner"] or ""
                seen["lease"] = row["lease_expires_at"] or ""
            finally:
                release.set()
                thread.join(10)
        assert seen["owner"] == ImageArchive.import_owner()
        assert seen["lease"] > ""
        assert _job_row(cfg, _rid_of_first_resource(cfg))["state"] == "completed"
        # 队列原语：hold 幂等续租；release owner 守卫；clear_holder 终态守卫
        from siftark.jobs.queue import JobQueue

        conn = catalog_connect(cfg.catalog_path)
        try:
            queue = JobQueue(conn, service.engine)
            job_id_sql = "SELECT job_id FROM jobs WHERE kind='capture' LIMIT 1"
            job_id = conn.execute(job_id_sql).fetchone()["job_id"]
            assert queue.hold(job_id, "probe-holder", lease_seconds=60)
            assert queue.release(job_id, "not-the-holder") is False
            assert queue.clear_holder(job_id) is True  # completed 行可清
        finally:
            conn.close()


class TestR601UniformHoldRelease:
    """R6-01：成功 hold 后整个真实调用生命周期的统一释放（finally，
    不手工枚举分支）；原异常诚实；故障解除后同进程 retry 可完成。"""

    def test_final_completed_write_failure_releases_and_retry_completes(
        self, cfg, tmp_path
    ):
        """审查反例逐点复现：正常导入仅在最终 transition(COMPLETED) 单次
        DB 失败 → 原调用如实 OperationalError 后结束、job 保留 content_saved、
        持有字段**已释放**；同进程重建服务 retry 即完成（不再被
        finalize_failed:owner_active 永久拒绝）。"""
        from siftark.jobs.queue import JobQueue
        from siftark.jobs.states import JobState

        service = ClipService(cfg)
        src = _write(tmp_path, "finalwrite.png", _png((113, 127, 131)))
        original_transition = JobQueue.transition
        failed_once: list[str] = []

        def fail_completed_once(queue, job_id, to_state, **kwargs):
            if JobState(to_state) is JobState.COMPLETED and not failed_once:
                failed_once.append(job_id)
                raise sqlite3.OperationalError(
                    "synthetic final capture write failure"
                )
            return original_transition(queue, job_id, to_state, **kwargs)

        with (
            patch.object(JobQueue, "transition", fail_completed_once),
            pytest.raises(sqlite3.OperationalError),
        ):
            service.import_image_file(src)
        assert failed_once  # 注入点确实命中
        rid = _rid_of_first_resource(cfg)
        row = _job_row(cfg, rid)
        # 原调用已结束（异常如实上抛）；job 保留 content_saved 本地收尾状态
        assert row["state"] == "content_saved"
        # R6-01 终点：持有字段已随调用退出统一释放（finally）
        assert row["owner"] is None
        assert row["lease_expires_at"] is None
        # 同进程（持有进程仍存活）+ **显式 retry 入口本身**完成（压制启动
        # 遍历，直接证明 retry 不再被 owner_active 拒绝；普通重开走启动
        # 入口同样完成——见 wild-finish 例）
        reopened = _service_without_startup_repair(cfg)
        retry = reopened.retry_resource(rid)
        assert retry.action_status.value == "accepted"
        final = _job_row(cfg, rid)
        assert final["state"] == "completed"
        assert final["owner"] is None

    def test_unexpected_exception_after_hold_also_releases(self, cfg, tmp_path):
        """非 OSError 的意外异常（finish 抛 RuntimeError）逃逸已知分支 →
        异常如实上抛（不包装成成功）、job 停 probing、持有字段仍统一释放
        → 本地恢复可接管完成。"""
        service = ClipService(cfg)
        src = _write(tmp_path, "wild.png", _png((137, 139, 149)))

        def wild_finish(writer):
            raise RuntimeError("synthetic unexpected failure at finish")

        with (
            patch.object(CaptureWriter, "finish", wild_finish),
            pytest.raises(RuntimeError),
        ):
            service.import_image_file(src)
        rid = _rid_of_first_resource(cfg)
        row = _job_row(cfg, rid)
        assert row["state"] == "probing"  # 已复现本地状态（非终态）
        assert row["owner"] is None  # 统一 finally 释放
        assert row["lease_expires_at"] is None
        ClipService(cfg)
        assert _job_row(cfg, rid)["state"] == "completed"
