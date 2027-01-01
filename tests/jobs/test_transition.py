"""transition 语义：白名单校验、error_category 必填/脱敏、attempts、重试上限、时间戳刷新。"""

from __future__ import annotations

import sqlite3
import time

import pytest

from siftark.jobs import IllegalTransition, JobNotFound, JobState


class TestTransitionBasics:
    def test_walk_mainline_to_completed(self, queue, make_identity):
        result = queue.submit(make_identity())
        for state in (
            JobState.PROBING,
            JobState.METADATA_SAVED,
            JobState.CONTENT_SAVED,
            JobState.PROCESSING,
            JobState.COMPLETED,
        ):
            job = queue.transition(result.job_id, state)
            assert job.state == state

    def test_accepts_str_state(self, queue, make_identity):
        result = queue.submit(make_identity())
        job = queue.transition(result.job_id, "probing")
        assert job.state == JobState.PROBING

    def test_unknown_job_raises(self, queue):
        with pytest.raises(JobNotFound):
            queue.transition("no-such-job", JobState.PROBING)

    def test_get_missing_returns_none(self, queue):
        assert queue.get("no-such-job") is None

    def test_updated_at_refreshed(self, queue, make_identity):
        result = queue.submit(make_identity())
        before = queue.get(result.job_id)
        time.sleep(0.01)  # 时间戳精度毫秒级，确保可分辨
        job = queue.transition(result.job_id, JobState.PROBING)
        assert job.updated_at > before.updated_at


class TestErrorCategoryRules:
    def test_failure_state_requires_category(self, queue, make_identity):
        result = queue.submit(make_identity())
        with pytest.raises(ValueError, match="error_category"):
            queue.transition(result.job_id, JobState.NEEDS_LOGIN)
        assert queue.get(result.job_id).state == JobState.QUEUED

    @pytest.mark.parametrize("state", sorted({JobState.UNAVAILABLE, JobState.RETRYABLE_FAILURE}))
    def test_more_failure_states_require_category(self, queue, make_identity, state):
        result = queue.submit(make_identity())
        with pytest.raises(ValueError):
            queue.transition(result.job_id, state)
        assert queue.get(result.job_id).state == JobState.QUEUED

    def test_valid_category_written_to_last_error(self, queue, make_identity):
        result = queue.submit(make_identity())
        job = queue.transition(
            result.job_id, JobState.NEEDS_LOGIN, error_category="auth_expired"
        )
        assert job.last_error == "auth_expired"
        assert job.state == JobState.NEEDS_LOGIN

    def test_unknown_category_rejected(self, queue, make_identity):
        result = queue.submit(make_identity())
        with pytest.raises(ValueError, match="unknown error category"):
            queue.transition(result.job_id, JobState.NEEDS_LOGIN, error_category="500 错误")
        assert queue.get(result.job_id).last_error is None

    def test_raw_response_text_rejected(self, queue, conn, make_identity):
        """错误脱敏：原始响应文本没有任何写入 last_error 的路径。"""
        result = queue.submit(make_identity())
        raw = "HTTP/1.1 403 Forbidden\r\nServer: cdn\r\n\r\n" + "Z" * 4000
        with pytest.raises(ValueError):
            queue.transition(result.job_id, JobState.NEEDS_LOGIN, error_category=raw)
        row = conn.execute(
            "SELECT last_error FROM jobs WHERE job_id=?", (result.job_id,)
        ).fetchone()
        assert row["last_error"] is None

    def test_category_validated_even_for_non_failure_target(self, queue, make_identity):
        result = queue.submit(make_identity())
        with pytest.raises(ValueError):
            queue.transition(result.job_id, JobState.PROBING, error_category="arbitrary text")
        assert queue.get(result.job_id).state == JobState.QUEUED

    def test_last_error_preserved_on_progress_transition(self, queue, make_identity):
        result = queue.submit(make_identity())
        queue.transition(result.job_id, JobState.RETRYABLE_FAILURE, error_category="rate_limited")
        queue.retry(result.job_id)  # → queued，保留上次错误类别
        job = queue.transition(result.job_id, JobState.PROBING)
        assert job.last_error == "rate_limited"


class TestAttemptsAndRetryLimit:
    def test_attempts_increment_on_retryable_failure(self, queue, make_identity):
        result = queue.submit(make_identity())
        job = queue.transition(
            result.job_id, JobState.RETRYABLE_FAILURE, error_category="rate_limited"
        )
        assert job.attempts == 1
        assert job.state == JobState.RETRYABLE_FAILURE

    def test_retry_limit_auto_lands_unavailable(self, queue, make_identity):
        """自动重试 ≤ max_attempts（默认 3）：第三次失败不再回 retryable_failure。"""
        result = queue.submit(make_identity())
        for expected_attempts in (1, 2):
            job = queue.transition(
                result.job_id, JobState.RETRYABLE_FAILURE, error_category="rate_limited"
            )
            assert job.state == JobState.RETRYABLE_FAILURE
            assert job.attempts == expected_attempts
            queue.retry(result.job_id)
        final = queue.transition(
            result.job_id, JobState.RETRYABLE_FAILURE, error_category="rate_limited"
        )
        assert final.state == JobState.UNAVAILABLE
        assert final.attempts == 3
        assert final.last_error == "rate_limited"
        with pytest.raises(IllegalTransition):  # 终态不可转出
            queue.transition(result.job_id, JobState.QUEUED)

    def test_queue_isolation_single_failure(self, queue, make_identity):
        """单条失败不影响其他任务（每方法一个事务）。"""
        broken = queue.submit(make_identity(native_id="BV1bad"))
        healthy = queue.submit(make_identity(native_id="BV1good"))
        with pytest.raises(IllegalTransition):
            queue.transition(broken.job_id, JobState.COMPLETED)
        job = queue.transition(healthy.job_id, JobState.PROBING)
        assert job.state == JobState.PROBING


class TestTransactionIntegrity:
    def test_illegal_transition_rolls_back(self, queue, conn, make_identity):
        result = queue.submit(make_identity())
        with pytest.raises(IllegalTransition):
            queue.transition(result.job_id, JobState.COMPLETED)
        row: sqlite3.Row = conn.execute(
            "SELECT state, attempts, last_error, updated_at FROM jobs WHERE job_id=?",
            (result.job_id,),
        ).fetchone()
        assert row["state"] == "queued"
        assert row["attempts"] == 0
        assert row["last_error"] is None

    def test_connection_usable_after_failure(self, queue, make_identity):
        result = queue.submit(make_identity())
        with pytest.raises(ValueError):
            queue.transition(result.job_id, JobState.NEEDS_LOGIN, error_category="boom")
        assert queue.get(result.job_id).state == JobState.QUEUED  # 事务已回滚
        job = queue.transition(result.job_id, JobState.PROBING)
        assert job.state == JobState.PROBING

    def test_pending_external_transaction_rejected(self, queue, conn, make_identity):
        result = queue.submit(make_identity())
        conn.execute("UPDATE jobs SET attempts=99 WHERE job_id=?", (result.job_id,))
        try:
            with pytest.raises(RuntimeError, match="未决事务"):
                queue.get(result.job_id)
        finally:
            conn.rollback()
        assert queue.get(result.job_id).attempts == 0
