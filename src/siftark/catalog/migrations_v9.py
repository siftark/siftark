"""user_version v8 → v9 迁移：审批绑定回填、热点索引、NULL part_id 唯一约束。

- 回填 ``approval_requests.capture_id``：从旧版 ``note`` 中 ``[capture:<id>]``
  标记提取并写入（仅 ``capture_id IS NULL`` 的行，幂等）。
- 新增 6 个高频查询索引（消除 documents/captures/artifacts/user_notes/
  jobs/relations 的全表扫描）。
- 仅当不存在存量 ``part_id IS NULL`` 重复行时，建立部分唯一索引
  ``idx_resources_unique_null_part``（防止 ``NULL != NULL`` 导致的重复资源）。
"""

from __future__ import annotations

import logging
import re
import sqlite3

__all__ = ["apply_v9"]

log = logging.getLogger(__name__)

_CAPTURE_TAG_RE = re.compile(r"\[capture:([^\]]+)\]")


def _backfill_approval_capture_ids(conn: sqlite3.Connection) -> None:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(approval_requests)").fetchall()}
    if "capture_id" not in cols or "note" not in cols:
        return
    rows = conn.execute(
        "SELECT request_id, note FROM approval_requests "
        "WHERE capture_id IS NULL AND note IS NOT NULL"
    ).fetchall()
    for row in rows:
        request_id = row[0]
        note = row[1]
        if not isinstance(note, str):
            continue
        match = _CAPTURE_TAG_RE.search(note)
        if not match:
            continue
        tag = match.group(1).strip()
        if not tag:
            continue
        conn.execute(
            "UPDATE approval_requests SET capture_id = ? "
            "WHERE request_id = ? AND capture_id IS NULL",
            (tag, request_id),
        )


def apply_v9(conn: sqlite3.Connection) -> None:
    """应用 v9：幂等回填审批 capture_id、补热点索引、按需建 NULL part_id 唯一索引。"""
    _backfill_approval_capture_ids(conn)

    # 6 个高频热路径索引（CORE-BUG-21）
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_capture_ord ON documents(capture_id, ord)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_captures_resource_captured "
        "ON captures(resource_id, captured_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_artifacts_capture_kind ON artifacts(capture_id, kind)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_notes_resource_kind "
        "ON user_notes(resource_id, kind, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_jobs_resource_kind ON jobs(resource_id, kind, state)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_relations_dst ON relations(dst_resource_id)"
    )

    # 部分唯一索引：存在存量重复 NULL part_id 时跳过建索引并告警，不阻断既有库升级
    dup = conn.execute(
        "SELECT 1 FROM resources WHERE part_id IS NULL "
        "GROUP BY platform, native_id HAVING COUNT(*) > 1 LIMIT 1"
    ).fetchone()
    if dup is None:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_resources_unique_null_part "
            "ON resources(platform, native_id) WHERE part_id IS NULL"
        )
    else:
        log.warning(
            "Skipping idx_resources_unique_null_part: existing duplicate NULL part_id rows found"
        )
