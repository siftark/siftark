"""跨进程认领与计费（R03-T02，契约 §1.5）：原子 claim、lease 夺回、
owner 守卫、幂等键、计费计数——R03-T13 执行器的存储地基。"""

from __future__ import annotations

import pytest

from siftark.jobs.queue import utc_now_iso


@pytest.fixture
def resource(conn) -> str:
    rid = "RID-CLM-1"
    conn.execute(
        "INSERT OR IGNORE INTO resources (resource_id, platform, native_id, part_id, content_type) VALUES (?, 'web', ?, NULL, 'article')",  # noqa: E501
        (rid, f"web://{rid}"),
    )
    conn.commit()
    return rid


class TestClaim:
    def test_two_workers_only_one_wins(self, queue, resource):
        job_id = queue.new_job(resource, kind="summarize")  # new_job 即 queued
        first = queue.claim("summarize", "worker-A")
        assert first is not None and first.job_id == job_id
        assert first.owner == "worker-A" and first.lease_expires_at is not None

        # 同一连接上第二个 worker 认领：任务已被 A 持有（lease 未过期）→ None
        second = queue.claim("summarize", "worker-B")
        assert second is None

    def test_claim_other_kind_independent(self, queue, resource):
        queue.new_job(resource, kind="index")
        got = queue.claim("summarize", "worker-A")
        assert got is None  # kind 过滤
        got = queue.claim("index", "worker-A")
        assert got is not None

    def test_owner_reclaim_and_release(self, queue, resource):
        job_id = queue.new_job(resource, kind="summarize")
        queue.claim("summarize", "worker-A")
        # 同 owner 可重入（worker 重启恢复）
        again = queue.claim("summarize", "worker-A")
        assert again is not None and again.job_id == job_id
        assert queue.release(job_id, "worker-B") is False  # owner 守卫
        assert queue.release(job_id, "worker-A") is True
        taken = queue.claim("summarize", "worker-B")
        assert taken is not None  # 释放后他人可取

    def test_expired_lease_takeover(self, queue, resource):
        job_id = queue.new_job(resource, kind="summarize")
        t0 = "2026-10-06T12:00:00.000Z"
        got = queue.claim("summarize", "worker-A", lease_seconds=300, now=t0)
        assert got is not None
        # lease 过期后他人可夺（owner 死亡恢复）
        t_late = "2026-10-06T12:10:00.000Z"
        takeover = queue.claim("summarize", "worker-B", lease_seconds=300, now=t_late)
        assert takeover is not None and takeover.job_id == job_id
        assert takeover.owner == "worker-B"
        # 旧 owner 续约失败（已被夺走）
        assert queue.renew_lease(job_id, "worker-A", now=t_late) is False
        assert queue.renew_lease(job_id, "worker-B", now=t_late) is True

    def test_claim_fifo_order(self, queue, conn, resource):
        first_id = queue.new_job(resource, kind="summarize")
        second_id = queue.new_job(resource, kind="summarize")
        # 同毫秒 ULID 无序：把首个 job 的 created_at 钉到远早于「现在」的
        # 固定时刻（不能用「未来固定时刻」钉第二个——晚间运行时会反序）
        conn.execute(
            "UPDATE jobs SET created_at='2020-01-01T00:00:00.000Z' WHERE job_id=?",
            (first_id,),
        )
        conn.commit()
        got = queue.claim("summarize", "worker-A")
        assert got is not None and got.job_id == first_id  # created_at FIFO
        # 取消离开 queued（release 只清 owner；不转移状态——见 claim docstring）
        queue.transition(first_id, "cancelled")
        queue.release(first_id, "worker-A")
        got2 = queue.claim("summarize", "worker-A")
        assert got2 is not None and got2.job_id == second_id


class TestIdempotencyAndCost:
    def test_new_job_with_key_and_budget(self, queue, resource):
        job_id = queue.new_job(
            resource,
            kind="summarize",
            idempotency_key="RID-CLM-1:summarize:v1",
            cost_budget=3,
        )
        found = queue.find_by_idempotency("RID-CLM-1:summarize:v1")
        assert found is not None and found.job_id == job_id
        assert found.cost_budget == 3 and found.cost_calls == 0
        assert queue.find_by_idempotency("absent") is None

    def test_record_cost_accumulates(self, queue, resource):
        job_id = queue.new_job(resource, kind="summarize", cost_budget=3)
        assert queue.record_cost(job_id) == 1
        assert queue.record_cost(job_id, 2) == 3  # 跨过预算由执行方检查（契约 §1.5）
        row = queue.get(job_id)
        assert row is not None and row.cost_calls == 3

    def test_record_cost_unknown_job(self, queue):
        from siftark.jobs import JobNotFound

        with pytest.raises(JobNotFound):
            queue.record_cost("0" * 26)


class TestJobRowCompat:
    def test_new_columns_surface_on_old_rows(self, queue, resource):
        """v4 存量行（owner/lease NULL）经新 JobRow 读取不报错。"""
        job_id = queue.new_job(resource)  # 默认 kind=capture
        row = queue.get(job_id)
        assert row is not None
        assert row.kind == "capture"
        assert row.owner is None and row.lease_expires_at is None
        assert row.idempotency_key is None
        assert row.cost_calls == 0 and row.cost_budget is None
        assert row.created_at and row.updated_at
        # utc_now_iso 与 DDL 默认同构（毫秒 3 位 Z 结尾）
        assert utc_now_iso().endswith("Z")
        assert len(utc_now_iso().split(".")[-1]) == 4  # .mmmZ
