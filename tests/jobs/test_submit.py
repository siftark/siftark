"""G1-1 幂等提交：同一 URL ×3 → 1 资源、1 资料包（capture）、3 条 job（2 条 duplicate）。"""

from __future__ import annotations

import json
import sqlite3

from siftark.jobs import JobState, SubmitResult

_MAINLINE = (
    JobState.PROBING,
    JobState.METADATA_SAVED,
    JobState.CONTENT_SAVED,
    JobState.COMPLETED,
)


_COUNT_SQL: dict[str, str] = {
    "resources": "SELECT count(*) FROM resources",
    "captures": "SELECT count(*) FROM captures",
    "documents": "SELECT count(*) FROM documents",
    "jobs": "SELECT count(*) FROM jobs",
}


def count(conn, table: str) -> int:
    sql = _COUNT_SQL.get(table)
    if sql is None:
        raise ValueError(f"unknown table: {table!r}")
    return int(conn.execute(sql).fetchone()[0])


def walk_to_completed(queue, job_id: str) -> None:
    for state in _MAINLINE:
        queue.transition(job_id, state)


def insert_capture(
    conn: sqlite3.Connection, resource_id: str, submitted_url: str, capture_id: str = "cap0001"
) -> None:
    """模拟 P1-T6/T7 的资料包登记（captures 行）。"""
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            capture_id,
            resource_id,
            submitted_url,
            None,
            "2026-10-04T00:00:00.000Z",
            "public",
            "test-adapter",
            "r0",
            "metadata_only",
            0,
            "[]",
            None,
            f"objects/{resource_id}/captures/{capture_id}",
        ),
    )
    conn.commit()


class TestSubmitG1_1:
    def test_same_url_three_times(self, queue, conn, make_identity):
        ident = make_identity()

        first = queue.submit(ident)
        assert isinstance(first, SubmitResult)
        assert first.created_resource is True
        assert first.duplicate is False
        assert first.state == JobState.QUEUED

        # 手动把第一个 job 推到 completed，并模拟建 1 份资料包（capture 行）
        walk_to_completed(queue, first.job_id)
        insert_capture(conn, first.resource_id, ident.submitted_url)

        second = queue.submit(ident)
        third = queue.submit(ident)
        for again in (second, third):
            assert again.duplicate is True
            assert again.created_resource is False
            assert again.resource_id == first.resource_id
            assert again.state == JobState.COMPLETED

        # G1-1 验收：1 资源 / 1 资料包 / 3 job（2 条 duplicate）
        assert count(conn, "resources") == 1
        assert count(conn, "captures") == 1
        assert count(conn, "jobs") == 3
        dup_rows = conn.execute(
            "SELECT state FROM jobs WHERE last_error='duplicate'"
        ).fetchall()
        assert len(dup_rows) == 2
        assert all(row["state"] == "completed" for row in dup_rows)

    def test_duplicate_submits_never_create_capture(self, queue, conn, make_identity):
        ident = make_identity()
        queue.submit(ident)
        queue.submit(ident)
        queue.submit(ident)
        assert count(conn, "captures") == 0

    def test_first_job_row_defaults(self, queue, make_identity):
        result = queue.submit(make_identity())
        job = queue.get(result.job_id)
        assert job.state == JobState.QUEUED
        assert job.kind == "capture"
        assert job.attempts == 0
        assert job.max_attempts == 3  # 默认 policy.retry.max_attempts
        assert job.last_error is None
        assert job.resource_id == result.resource_id
        assert job.capture_id is None
        assert job.created_at and job.updated_at

    def test_first_job_permissions_default_snapshot(self, queue, make_identity):
        result = queue.submit(make_identity())
        stored = json.loads(queue.get(result.job_id).permissions)
        assert stored == {"asr": False, "vision": False, "cloud_processing": False}

    def test_part_id_null_semantics(self, queue, make_identity):
        first = queue.submit(make_identity(part_id=None))
        again = queue.submit(make_identity(part_id=None))
        assert again.resource_id == first.resource_id
        assert again.duplicate is True

    def test_part_id_distinguishes_resources(self, queue, make_identity):
        no_part = queue.submit(make_identity(part_id=None))
        p2 = queue.submit(make_identity(part_id="p2"))
        assert p2.resource_id != no_part.resource_id
        assert p2.created_resource is True
        assert p2.duplicate is False

    def test_platform_native_distinguish(self, queue, make_identity):
        a = queue.submit(make_identity(native_id="BV1aa"))
        b = queue.submit(make_identity(native_id="BV1bb"))
        assert a.resource_id != b.resource_id

    def test_pending_resource_still_dedupes(self, queue, make_identity):
        """第一个 job 还没跑完，资源已登记：再次提交同样是 duplicate（不重复下载）。"""
        first = queue.submit(make_identity())
        again = queue.submit(make_identity())
        assert again.duplicate is True
        assert again.resource_id == first.resource_id

    def test_note_passthrough_not_persisted(self, queue, conn, make_identity):
        result = queue.submit(make_identity(), note="看看这个")
        assert result.note == "看看这个"
        columns = [row[1] for row in conn.execute("PRAGMA table_info(jobs)")]
        assert "note" not in columns  # DDL 冻结，不造列

    def test_ids_are_ulids(self, queue, make_identity):
        first = queue.submit(make_identity(native_id="BV1u1"))
        second = queue.submit(make_identity(native_id="BV1u2"))
        for ident in (first, second):
            assert len(ident.resource_id) == 26
            assert len(ident.job_id) == 26

    def test_get_by_resource_lists_all_jobs(self, queue, make_identity):
        ident = make_identity()
        first = queue.submit(ident)
        second = queue.submit(ident)
        rows = queue.get_by_resource(first.resource_id)
        assert [r.job_id for r in rows] == [first.job_id, second.job_id]
        assert all(r.resource_id == first.resource_id for r in rows)

    def test_list_jobs_filter_by_state(self, queue, make_identity):
        queue.submit(make_identity(native_id="BV1q1"))
        dup = queue.submit(make_identity(native_id="BV1q1"))
        queued = queue.list_jobs(state=JobState.QUEUED)
        completed = queue.list_jobs(state="completed")
        assert [j.job_id for j in queued] != []
        assert [j.job_id for j in completed] == [dup.job_id]
