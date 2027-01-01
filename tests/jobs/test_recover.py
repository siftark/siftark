"""recover 断点恢复（G1-3 的单测形态：构造中间态库 → recover() 模拟 kill 重启）。"""

from __future__ import annotations

from siftark.jobs import JobState

PATHS: dict[str, list[JobState]] = {
    "N-probing": [JobState.PROBING],
    "N-processing": [
        JobState.PROBING,
        JobState.METADATA_SAVED,
        JobState.CONTENT_SAVED,
        JobState.PROCESSING,
    ],
    "N-metadata": [JobState.PROBING, JobState.METADATA_SAVED],
    "N-content": [JobState.PROBING, JobState.METADATA_SAVED, JobState.CONTENT_SAVED],
    "N-awaiting": [
        JobState.PROBING,
        JobState.METADATA_SAVED,
        JobState.CONTENT_SAVED,
        JobState.AWAITING_DEEP_READ,
    ],
    "N-done": [
        JobState.PROBING,
        JobState.METADATA_SAVED,
        JobState.CONTENT_SAVED,
        JobState.PROCESSING,
        JobState.COMPLETED,
    ],
    "N-login": [JobState.NEEDS_LOGIN],  # error_category: auth_expired
    "N-partial": [JobState.PROBING, JobState.METADATA_SAVED, JobState.PARTIAL],
    "N-cancelled": [JobState.CANCELLED],
}


def seed(queue, make_identity) -> dict[str, str]:
    """按 PATHS 造出一批不同阶段的 job，返回 标签 → job_id。"""
    job_ids: dict[str, str] = {}
    for label, path in PATHS.items():
        native_id = label.replace("-", "")
        result = queue.submit(make_identity(native_id=f"BV{native_id}"))
        for state in path:
            category = "auth_expired" if state is JobState.NEEDS_LOGIN else "decode_error"
            if state in {JobState.NEEDS_LOGIN, JobState.PARTIAL}:
                queue.transition(result.job_id, state, error_category=category)
            else:
                queue.transition(result.job_id, state)
        job_ids[label] = result.job_id
    return job_ids


class TestRecover:
    def test_probing_rolls_back_to_queued(self, queue, make_identity):
        ids = seed(queue, make_identity)
        recovered = queue.recover()
        by_id = {row.job_id: row for row in recovered}
        assert by_id[ids["N-probing"]].state == JobState.QUEUED

    def test_processing_rolls_back_to_content_saved(self, queue, make_identity):
        ids = seed(queue, make_identity)
        recovered = queue.recover()
        by_id = {row.job_id: row for row in recovered}
        assert by_id[ids["N-processing"]].state == JobState.CONTENT_SAVED

    def test_only_inflight_stages_rollback(self, queue, make_identity):
        ids = seed(queue, make_identity)
        recovered = queue.recover()
        assert {row.job_id for row in recovered} == {
            ids["N-probing"],
            ids["N-processing"],
        }
        # 其余非终态原样保留
        assert queue.get(ids["N-metadata"]).state == JobState.METADATA_SAVED
        assert queue.get(ids["N-content"]).state == JobState.CONTENT_SAVED
        assert queue.get(ids["N-awaiting"]).state == JobState.AWAITING_DEEP_READ
        assert queue.get(ids["N-login"]).state == JobState.NEEDS_LOGIN
        assert queue.get(ids["N-partial"]).state == JobState.PARTIAL
        # 终态不动
        assert queue.get(ids["N-done"]).state == JobState.COMPLETED
        assert queue.get(ids["N-cancelled"]).state == JobState.CANCELLED

    def test_recover_idempotent(self, queue, make_identity):
        ids = seed(queue, make_identity)
        first = queue.recover()
        assert len(first) == 2
        second = queue.recover()
        assert second == []
        assert queue.get(ids["N-probing"]).state == JobState.QUEUED
        assert queue.get(ids["N-processing"]).state == JobState.CONTENT_SAVED

    def test_recover_then_resume_to_completed(self, queue, make_identity):
        """G1-3 缩影：processing 中断 → recover 回退 → 续跑至 completed。"""
        result = queue.submit(make_identity(native_id="BV1resume"))
        for state in (
            JobState.PROBING,
            JobState.METADATA_SAVED,
            JobState.CONTENT_SAVED,
            JobState.PROCESSING,
        ):
            queue.transition(result.job_id, state)

        queue.recover()  # 模拟 kill 后重启

        assert queue.get(result.job_id).state == JobState.CONTENT_SAVED
        for state in (JobState.PROCESSING, JobState.COMPLETED):
            job = queue.transition(result.job_id, state)
        assert job.state == JobState.COMPLETED

    def test_recover_empty_queue(self, queue):
        assert queue.recover() == []
