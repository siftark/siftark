"""分层质量报告存取（R03-T02，契约 §1.3）——T06 检查器在此之上构建。

**事务契约（与 attach_note 同款）**：只写不 commit，调用方管事务。

状态封闭集（contracts.enums）：fetch/extract ∈ QualityOutcome
（ok|partial|failed|unknown）；index_status/summary_status ∈
QualityStageStatus（pending|ok|partial|failed|unknown）；confidence ∈
{scoped, unknown}。未知取值 ValueError（宁拒不猜）。

旧行为无 capture_quality 行 = 未评估（读端展示 unknown，不回写旧
capture 的 coverage_complete/captured_at——契约 §1.3）。
"""

from __future__ import annotations

import json
import sqlite3

from siftark.contracts import (
    QualityOutcome,
    QualityReport,
    QualityStageStatus,
)
from siftark.jobs.queue import utc_now_iso

__all__ = ["get_quality", "upsert_quality"]

_CONFIDENCE_VALUES = ("scoped", "unknown")


def upsert_quality(
    conn: sqlite3.Connection,
    capture_id: str,
    *,
    fetch: str,
    extract: str,
    index_status: str,
    summary_status: str,
    sections_found: list[dict] | None = None,
    missing_detail: list[dict] | None = None,
    method: str | None = None,
    confidence: str = "scoped",
    checked_at: str | None = None,
) -> QualityReport:
    """写入/整体覆盖该 capture 的质量报告（INSERT OR REPLACE，幂等重评估）。

    sections_found/missing_detail 为结构化列表（契约 §1.3 字段），JSON
    序列化落库；调用方 commit。返回写入后的只读形态。
    """
    fetch_v = QualityOutcome.value_of(fetch).value
    extract_v = QualityOutcome.value_of(extract).value
    index_v = QualityStageStatus.value_of(index_status).value
    summary_v = QualityStageStatus.value_of(summary_status).value
    if confidence not in _CONFIDENCE_VALUES:
        msg = f"confidence={confidence!r} 不在封闭集（{'|'.join(_CONFIDENCE_VALUES)}）"
        raise ValueError(msg)
    sections_json = (
        None if sections_found is None else json.dumps(sections_found, ensure_ascii=False)
    )
    missing_json = json.dumps(missing_detail or [], ensure_ascii=False)
    ts = checked_at if checked_at is not None else utc_now_iso()
    sql = "INSERT OR REPLACE INTO capture_quality (capture_id, fetch, extract, index_status, summary_status, sections_found, missing_detail, method, checked_at, confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"  # noqa: E501
    conn.execute(
        sql,
        (
            capture_id,
            fetch_v,
            extract_v,
            index_v,
            summary_v,
            sections_json,
            missing_json,
            method,
            ts,
            confidence,
        ),
    )
    report = get_quality(conn, capture_id)
    assert report is not None  # 刚写入必命中
    return report


def get_quality(conn: sqlite3.Connection, capture_id: str) -> QualityReport | None:
    """读该 capture 的质量报告；无行（未评估）→ None。"""
    sql = "SELECT capture_id, fetch, extract, index_status, summary_status, sections_found, missing_detail, method, checked_at, confidence FROM capture_quality WHERE capture_id=?"  # noqa: E501
    row = conn.execute(sql, (capture_id,)).fetchone()
    if row is None:
        return None
    return QualityReport(
        capture_id=row["capture_id"],
        fetch=row["fetch"],
        extract=row["extract"],
        index_status=row["index_status"],
        summary_status=row["summary_status"],
        sections_found=row["sections_found"],
        missing_detail=row["missing_detail"],
        method=row["method"],
        checked_at=row["checked_at"],
        confidence=row["confidence"],
    )
