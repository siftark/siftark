"""cancel 与 retry 的状态门禁。"""

from __future__ import annotations

import pytest

from siftark.jobs import IllegalTransition, JobNotFound, JobState


def to_state(queue, job_id: str, *states: JobState) -> None:
    for state in states:
        if state in {JobState.NEEDS_LOGIN, JobState.PARTIAL}:
            queue.transition(job_id, state, error_category="auth_expired")
        else:
            queue.transition(job_id, state)


class TestCancel:
    def test_cancel_queued(self, queue, make_identity):
        result = queue.submit(make_identity())
        job = queue.cancel(result.job_id)
        assert job.state == JobState.CANCELLED

    def test_cancel_awaiting_deep_read(self, queue, make_identity):
        result = queue.submit(make_identity())
        to_state(
            queue,
            result.job_id,
            JobState.PROBING,
            JobState.METADATA_SAVED,
            JobState.CONTENT_SAVED,
            JobState.AWAITING_DEEP_READ,
        )
        job = queue.cancel(result.job_id)
        assert job.state == JobState.CANCELLED

    def test_cancel_completed_rejected(self, queue, make_identity):
        result = queue.submit(make_identity())
        to_state(
            queue,
            result.job_id,
            JobState.PROBING,
            JobState.METADATA_SAVED,
            JobState.CONTENT_SAVED,
            JobState.COMPLETED,
        )
        with pytest.raises(IllegalTransition):
            queue.cancel(result.job_id)
        assert queue.get(result.job_id).state == JobState.COMPLETED

    def test_cancel_unavailable_rejected(self, queue, make_identity):
        result = queue.submit(make_identity())
        to_state(queue, result.job_id, JobState.NEEDS_LOGIN)
        queue.transition(result.job_id, JobState.UNAVAILABLE, error_category="upstream_gone")
        with pytest.raises(IllegalTransition):
            queue.cancel(result.job_id)

    def test_cancel_cancelled_rejected(self, queue, make_identity):
        result = queue.submit(make_identity())
        queue.cancel(result.job_id)
        with pytest.raises(IllegalTransition):
            queue.cancel(result.job_id)

    def test_cancel_missing_job(self, queue):
        with pytest.raises(JobNotFound):
            queue.cancel("no-such-job")


class TestRetry:
    def test_retry_returns_to_queued(self, queue, make_identity):
        result = queue.submit(make_identity())
        queue.transition(result.job_id, JobState.RETRYABLE_FAILURE, error_category="rate_limited")
        job = queue.retry(result.job_id)
        assert job.state == JobState.QUEUED
        assert job.attempts == 1

    def test_retry_from_queued_rejected(self, queue, make_identity):
        result = queue.submit(make_identity())
        with pytest.raises(IllegalTransition, match="retry"):
            queue.retry(result.job_id)

    def test_retry_from_needs_login_rejected(self, queue, make_identity):
        result = queue.submit(make_identity())
        queue.transition(result.job_id, JobState.NEEDS_LOGIN, error_category="auth_expired")
        with pytest.raises(IllegalTransition):
            queue.retry(result.job_id)

    def test_retry_exhausted_blocked(self, queue, conn, make_identity):
        """存量防御：attempts 已达上限的 retryable_failure 行禁止再重试。"""
        result = queue.submit(make_identity())
        queue.transition(result.job_id, JobState.RETRYABLE_FAILURE, error_category="rate_limited")
        conn.execute(
            "UPDATE jobs SET attempts = max_attempts WHERE job_id=?", (result.job_id,)
        )
        conn.commit()
        with pytest.raises(ValueError, match="max_attempts"):
            queue.retry(result.job_id)
        assert queue.get(result.job_id).state == JobState.RETRYABLE_FAILURE
