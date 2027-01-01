"""R14-T01r2 R1-03 专项：队列事务读写分流。

写方法（submit/transition 等）用 BEGIN IMMEDIATE 消除 DEFERRED 升级死锁
（R14-T01r1 根因修复保持）；纯读方法（get/get_by_resource/list_jobs/
find_by_idempotency）不再申请写意向锁——他人写事务持锁期间状态查询仍可
完成，不拖入写者排队/超时。全部离线 tmp 库。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from siftark.catalog import connect as catalog_connect
from siftark.jobs.queue import JobQueue, JobState


@pytest.fixture
def queue_path(tmp_path: Path) -> Path:
    return tmp_path / "catalog.sqlite"


@pytest.fixture
def queue(queue_path: Path, policy_engine) -> JobQueue:
    from siftark.catalog import init_db

    conn = init_db(queue_path)
    yield JobQueue(conn, policy_engine)
    conn.close()


def _holder(path: Path) -> sqlite3.Connection:
    """持有 BEGIN IMMEDIATE 写事务的第二连接（模拟并发写者/后台 index）。

    check_same_thread=False：持锁连接的主线程建立、释放线程 commit
    （释放定时由测试控制，见 TestWritesStillImmediateAndDedup）。
    """
    holder = sqlite3.connect(str(path), timeout=5, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("UPDATE jobs SET attempts=attempts WHERE job_id='none'")
    return holder


class TestReadsDoNotTakeWriteLock:
    def test_get_completes_while_writer_holds_lock(self, queue, queue_path):
        job = queue.submit(_identity("https://example.com/r1"))
        holder = _holder(queue_path)
        try:
            queue._conn.execute("PRAGMA busy_timeout=100")
            row = queue.get(job.job_id)  # 不抛 database is locked
            assert row is not None and row.job_id == job.job_id
        finally:
            holder.rollback()
            holder.close()

    def test_list_and_find_and_get_by_resource_while_writer_holds_lock(
        self, queue, queue_path
    ):
        job = queue.submit(_identity("https://example.com/r2"))
        holder = _holder(queue_path)
        try:
            queue._conn.execute("PRAGMA busy_timeout=100")
            assert len(queue.list_jobs()) == 1
            assert len(queue.get_by_resource(job.resource_id)) == 1
            assert queue.find_by_idempotency("missing-key") is None
        finally:
            holder.rollback()
            holder.close()


class TestWritesStillImmediateAndDedup:
    def test_write_waits_for_lock_then_succeeds(self, queue, queue_path):
        """写路径保持 IMMEDIATE：他人提交后经 busy handler 正常等到并完成
        （不再出现绕过 busy handler 的升级死锁 BUSY）。"""
        job = queue.submit(_identity("https://example.com/w1"))
        holder = _holder(queue_path)
        result: list[str] = []
        errors: list[BaseException] = []

        def _release_soon():
            import time

            time.sleep(0.2)
            holder.commit()

        threading.Thread(target=_release_soon).start()
        try:
            queue._conn.execute("PRAGMA busy_timeout=5000")
            row = queue.transition(job.job_id, JobState.PROBING)
            result.append(row.state.value)
        except BaseException as exc:  # noqa: BLE001 — 收集后统一断言
            errors.append(exc)
        assert errors == []
        assert result == ["probing"]

    def test_concurrent_same_identity_submit_dedups(self, queue_path, policy_engine):
        """写侧原子去重保持：双线程同身份提交 → 恰一资源、一 created 一
        duplicate（审查正向对照）。每线程独立连接（真实并发导入形态）。"""
        from siftark.catalog import init_db

        init_db(queue_path)
        outcomes: list[bool] = []  # created_resource
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def _worker():
            conn = None
            try:
                barrier.wait(timeout=10)
                conn = catalog_connect(queue_path)
                q = JobQueue(conn, policy_engine)
                outcomes.append(
                    q.submit(_identity("https://example.com/dup")).created_resource
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                if conn is not None:
                    conn.close()

        threads = [threading.Thread(target=_worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert errors == []
        assert sorted(outcomes) == [False, True]
        conn = catalog_connect(queue_path)
        try:
            count_sql = "SELECT COUNT(*) FROM resources"
            assert conn.execute(count_sql).fetchone()[0] == 1
        finally:
            conn.close()

    def test_write_rollback_leaves_no_partial_state(self, queue):
        """写事务回滚纪律保持：转移失败（非法边）后状态不变、无半写。"""
        job = queue.submit(_identity("https://example.com/rb"))
        queue.transition(job.job_id, JobState.PROBING)
        queue.transition(job.job_id, JobState.METADATA_SAVED)
        queue.transition(job.job_id, JobState.CONTENT_SAVED)
        queue.transition(job.job_id, JobState.COMPLETED)
        from siftark.jobs.states import IllegalTransition

        with pytest.raises(IllegalTransition):
            queue.transition(job.job_id, JobState.QUEUED)  # completed 无出口
        row = queue.get(job.job_id)
        assert row is not None and row.state is JobState.COMPLETED


def _identity(url: str):
    from siftark.identity.types import CanonicalIdentity, UrlIdentity

    host = url.split("//", 1)[1]
    return UrlIdentity(
        submitted_url=url,
        resolved_page_url=None,
        identity=CanonicalIdentity("web", host, None),
    )
