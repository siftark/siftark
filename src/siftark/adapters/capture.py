"""Shared results and state transitions for URL capture adapters."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from siftark.jobs import JobQueue, JobRow, JobState


@dataclass(frozen=True, slots=True)
class CaptureOutcome:
    """一次 capture 编排的结果（成功与失败路径都如实返回）。

    - ``capture_id``/``capture_dir``：失败路径一般为 None；**半成品例外**——
      目录已写部分文件时 capture_dir 如实暴露（目录保留未删除）；
    - ``error_category``：失败路径的脱敏类别（与 jobs.last_error 一致）；
    - ``state``：job 最终状态（attempts 耗尽时 retryable_failure 会自动
      落 unavailable，这里反映真实落点）。
    """

    job_id: str
    resource_id: str
    capture_id: str | None
    state: JobState
    coverage_mode: str | None
    capture_dir: Path | None
    error_category: str | None
    next_action: str | None = None


def completed_capture(
    conn: sqlite3.Connection, job: JobRow, library_root: str | Path
) -> CaptureOutcome:
    """Read the recorded result of an already completed job without fetching again."""
    coverage: str | None = None
    capture_dir: Path | None = None
    if job.capture_id:
        row = conn.execute(
            "SELECT coverage_mode, dir FROM captures WHERE capture_id=?", (job.capture_id,)
        ).fetchone()
        if row is not None:
            coverage = row["coverage_mode"]
            if row["dir"]:
                capture_dir = Path(library_root) / row["dir"]
    return CaptureOutcome(
        job_id=job.job_id,
        resource_id=job.resource_id,
        capture_id=job.capture_id,
        state=JobState.COMPLETED,
        coverage_mode=coverage,
        capture_dir=capture_dir,
        error_category=None,
    )


def record_capture_failure(
    queue: JobQueue,
    job_id: str,
    target: JobState,
    category: str,
    *,
    resource_id: str,
    capture_dir: Path | None,
    via_metadata_saved: bool = False,
    expected_owner: str | None = None,
) -> CaptureOutcome:
    if via_metadata_saved:
        queue.transition(job_id, JobState.METADATA_SAVED, expected_owner=expected_owner)
    row = queue.transition(
        job_id, target, error_category=category, expected_owner=expected_owner
    )
    return CaptureOutcome(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=None,
        state=row.state,
        coverage_mode=None,
        capture_dir=capture_dir,
        error_category=category,
    )


def capture_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
