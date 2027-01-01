"""Accept a manual request to summarize a specific saved capture."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from siftark.jobs.queue import FRESH_SUMMARY_PREFIX, active_summary_job
from siftark.jobs.ulid import new_ulid
from siftark.service.article_repair import repair_saved_mp
from siftark.service.capture_select import select_capture


@dataclass(frozen=True, slots=True)
class SummaryRequest:
    job_id: str | None
    message: str


def request_manual_summary(
    conn: sqlite3.Connection, library_root: Path, capture_id: str, *, fresh: bool
) -> SummaryRequest:
    """Repair the saved article first, then check and enqueue atomically on this connection."""
    try:
        repair_saved_mp(conn, library_root, capture_id)
    except (OSError, ValueError):
        return SummaryRequest(None, "保存的原文无法完整读取，请重新获取或导入原文。")

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT resource_id, coverage_mode FROM captures WHERE capture_id=?", (capture_id,)
        ).fetchone()
        if row is None:
            conn.rollback()
            return SummaryRequest(None, "这个版本不存在。")
        if row[1] == "image_content":
            conn.rollback()
            return SummaryRequest(None, "这张图片只保留了原图，尚无可用于文字摘要的正文。")
        selected = select_capture(conn, row[0], capture_id, library_root=library_root)
        if not selected.body_available:
            conn.rollback()
            return SummaryRequest(None, "尚未取得正文，请先获取内容或导入文件。")
        active = active_summary_job(conn, capture_id)
        if active is not None:
            conn.rollback()
            return SummaryRequest(active[0], "已经在整理，完成后会自动更新。")
        job_id = new_ulid()
        prefix = FRESH_SUMMARY_PREFIX if fresh else "manual-summary:"
        conn.execute(
            "INSERT INTO jobs "
            "(job_id,resource_id,capture_id,kind,state,permissions,idempotency_key) "
            "VALUES (?,?,?,'summarize','queued','{}',?)",
            (job_id, row[0], capture_id, prefix + job_id),
        )
    return SummaryRequest(job_id, "已安排重新整理。已有正文可以继续阅读。")
