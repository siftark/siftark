"""人类授权审批请求存取（R03-T02，契约 §1.5/§4.1）——T15 批准流的地基。

**事务契约（与 attach_note 同款）**：只写不 commit，调用方管事务。

安全语义（执行包 §2.3 / 契约 §4.1）：

- 本模块只持久化审批事实；**授权判定属于 policy/jobs 权限快照层**。
  「approved」记录 = 该 (resource, scopes) 存在可信人类批准；MCP 侧
  approve_deep_read 据此决定合并快照或停留 awaiting_human_confirmation。
- create 幂等：同 (resource, scopes 集合, requested_by) 已有 pending 请求
  时返回既有行，不重复建。
- decide 只允许 pending → approved|denied；revoke 只允许 approved|pending
  → revoked（scope 撤销）；expire 用于超时收口。非法流转 ValueError。
- scopes ⊆ {asr, vision, cloud_processing}；requested_by ∈ {mcp, cli, ui}。
凭证值与审批无关，本模块不接触任何秘密。
"""

from __future__ import annotations

import json
import re
import sqlite3

from siftark.contracts import ApprovalRecord, ApprovalStatus, RequestedBy
from siftark.jobs.authorization import legacy_approval_matches_capture
from siftark.jobs.queue import utc_now_iso
from siftark.jobs.ulid import new_ulid

_CAPTURE_TAG_RE = re.compile(r"\[capture:([^\]]+)\]")


def _extract_capture_tag(note: str | None) -> str | None:
    if not note:
        return None
    m = _CAPTURE_TAG_RE.search(note)
    return m.group(1) if m else None


extract_capture_id = _extract_capture_tag


def _attach_capture_tag(note: str | None, capture_id: str | None) -> str | None:
    if not capture_id:
        return note
    if _extract_capture_tag(note) == capture_id:
        return note
    base = (note or "").strip()
    return f"{base} [capture:{capture_id}]".strip()


__all__ = [
    "create_request",
    "decide",
    "effective_approval",
    "expire",
    "extract_capture_id",
    "list_requests",
    "revoke",
]

_ALLOWED_SCOPES = frozenset({"asr", "vision", "cloud_processing"})
_NON_HUMAN_DECIDERS = frozenset({"mcp", "agent", "llm", "assistant", "bot", "system", "auto"})


def _has_capture_id_col(conn: sqlite3.Connection) -> bool:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(approval_requests)").fetchall()}
    return "capture_id" in cols


def _select_cols(conn: sqlite3.Connection) -> str:
    base = (
        "request_id, resource_id, scopes, requested_by, status, "
        "created_at, decided_at, decided_by, note"
    )
    return f"{base}, capture_id" if _has_capture_id_col(conn) else base


def _row_to_record(row: sqlite3.Row) -> ApprovalRecord:
    has_col = "capture_id" in row.keys()  # noqa: SIM118 — sqlite3.Row checks values on `in row`
    cid = row["capture_id"] if has_col else _extract_capture_tag(row["note"])
    return ApprovalRecord(
        request_id=row["request_id"],
        resource_id=row["resource_id"],
        scopes=row["scopes"],
        requested_by=row["requested_by"],
        status=row["status"],
        created_at=row["created_at"],
        decided_at=row["decided_at"],
        decided_by=row["decided_by"],
        note=row["note"],
        capture_id=cid,
    )


def create_request(
    conn: sqlite3.Connection,
    resource_id: str,
    scopes: list[str],
    requested_by: str,
    *,
    note: str | None = None,
    capture_id: str | None = None,
) -> ApprovalRecord:
    """登记审批请求（幂等：同 (resource, scopes 集, requested_by, capture_id) 的
    pending 请求直接返回既有行）。返回只读记录；调用方 commit。"""
    actor = RequestedBy.value_of(requested_by).value
    unique_scopes = sorted(set(scopes))
    unknown = [s for s in unique_scopes if s not in _ALLOWED_SCOPES]
    if unknown:
        msg = f"scopes 含未知值 {unknown}（允许：{sorted(_ALLOWED_SCOPES)}）"
        raise ValueError(msg)
    if not unique_scopes:
        raise ValueError("scopes 不能为空")
    scopes_json = json.dumps(unique_scopes)
    has_col = _has_capture_id_col(conn)
    select_cols = _select_cols(conn)
    sql_pending = (
        f"SELECT {select_cols} FROM approval_requests "
        "WHERE resource_id=? AND requested_by=? AND status='pending' "
        "ORDER BY created_at DESC, request_id DESC"
    )
    for row in conn.execute(sql_pending, (resource_id, actor)).fetchall():
        try:
            same_scopes = sorted(json.loads(row["scopes"])) == unique_scopes
        except (TypeError, ValueError):
            continue
        bound = row["capture_id"] if has_col else _extract_capture_tag(row["note"])
        if same_scopes and bound == capture_id:
            return _row_to_record(row)
    request_id = new_ulid()
    if has_col:
        conn.execute(
            "INSERT INTO approval_requests "
            "(request_id, resource_id, capture_id, scopes, requested_by, status, note) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (request_id, resource_id, capture_id, scopes_json, actor, note),
        )
    else:
        tagged_note = _attach_capture_tag(note, capture_id)
        conn.execute(
            "INSERT INTO approval_requests "
            "(request_id, resource_id, scopes, requested_by, status, note) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (request_id, resource_id, scopes_json, actor, tagged_note),
        )
    row = conn.execute(
        f"SELECT {select_cols} FROM approval_requests WHERE request_id=?", (request_id,)
    ).fetchone()
    assert row is not None  # 刚插入必命中
    return _row_to_record(row)


def decide(
    conn: sqlite3.Connection,
    request_id: str,
    status: str,
    *,
    decided_by: str,
    note: str | None = None,
) -> ApprovalRecord:
    """人类裁决：pending → approved|denied（写 decided_at/decided_by）。"""
    actor = (decided_by or "").strip()
    if not actor or actor.lower() in _NON_HUMAN_DECIDERS:
        msg = f"decide 仅接受人类裁决者，拒绝 decided_by={decided_by!r}"
        raise ValueError(msg)
    target = ApprovalStatus.value_of(status)
    if target not in (ApprovalStatus.APPROVED, ApprovalStatus.DENIED):
        msg = f"decide 只接受 approved|denied，收到 {status!r}"
        raise ValueError(msg)
    return _transition(conn, request_id, target, decided_by=actor, note=note)


def revoke(conn: sqlite3.Connection, request_id: str, *, decided_by: str) -> ApprovalRecord:
    """撤销（scope 撤销，V23）：approved|pending → revoked。"""
    return _transition(
        conn, request_id, ApprovalStatus.REVOKED, decided_by=decided_by, note="revoked"
    )


def expire(conn: sqlite3.Connection, request_id: str) -> ApprovalRecord:
    """过期收口：pending|approved → expired（系统侧触发，decided_by='system'）。"""
    return _transition(
        conn, request_id, ApprovalStatus.EXPIRED, decided_by="system", note="expired"
    )


def _transition(
    conn: sqlite3.Connection,
    request_id: str,
    target: ApprovalStatus,
    *,
    decided_by: str,
    note: str | None,
) -> ApprovalRecord:
    """状态流转（白名单见各公开函数 docstring；非法流转 ValueError）。"""
    has_col = _has_capture_id_col(conn)
    sql_fetch = f"SELECT {_select_cols(conn)} FROM approval_requests WHERE request_id=?"
    row = conn.execute(sql_fetch, (request_id,)).fetchone()
    if row is None:
        raise LookupError(f"审批请求不存在: {request_id}")
    current = ApprovalStatus.value_of(row["status"])
    allowed: dict[ApprovalStatus, frozenset[ApprovalStatus]] = {
        ApprovalStatus.PENDING: frozenset(
            {
                ApprovalStatus.APPROVED,
                ApprovalStatus.DENIED,
                ApprovalStatus.REVOKED,
                ApprovalStatus.EXPIRED,
            }
        ),
        ApprovalStatus.APPROVED: frozenset({ApprovalStatus.REVOKED, ApprovalStatus.EXPIRED}),
        ApprovalStatus.DENIED: frozenset(),
        ApprovalStatus.REVOKED: frozenset(),
        ApprovalStatus.EXPIRED: frozenset(),
    }
    if target not in allowed[current]:
        msg = f"审批请求 {request_id} 状态 {current.value} 不允许流转到 {target.value}"
        raise ValueError(msg)
    sql_update = "UPDATE approval_requests SET status=?, decided_at=?, decided_by=?, note=? WHERE request_id=? AND status=?"  # noqa: E501
    if has_col:
        final_note = note
    else:
        existing_tag = _extract_capture_tag(row["note"])
        final_note = _attach_capture_tag(note, existing_tag) if existing_tag else note
    cur = conn.execute(
        sql_update, (target.value, utc_now_iso(), decided_by, final_note, request_id, current.value)
    )
    if cur.rowcount != 1:
        msg = f"审批请求 {request_id} 状态并发变化，拒绝流转到 {target.value}"
        raise ValueError(msg)
    fresh = conn.execute(sql_fetch, (request_id,)).fetchone()
    assert fresh is not None
    return _row_to_record(fresh)


def list_requests(
    conn: sqlite3.Connection,
    *,
    resource_id: str | None = None,
    status: str | None = None,
) -> list[ApprovalRecord]:
    """列审批请求（created_at 升序）；resource_id/status 可选过滤。"""
    cols = _select_cols(conn)
    sql_all = f"SELECT {cols} FROM approval_requests ORDER BY created_at, request_id"
    sql_resource = (
        f"SELECT {cols} FROM approval_requests WHERE resource_id=? ORDER BY created_at, request_id"
    )
    sql_status = (
        f"SELECT {cols} FROM approval_requests WHERE status=? ORDER BY created_at, request_id"
    )
    sql_both = (
        f"SELECT {cols} FROM approval_requests "
        "WHERE resource_id=? AND status=? ORDER BY created_at, request_id"
    )
    if resource_id is not None and status is not None:
        rows = conn.execute(sql_both, (resource_id, status)).fetchall()
    elif resource_id is not None:
        rows = conn.execute(sql_resource, (resource_id,)).fetchall()
    elif status is not None:
        rows = conn.execute(sql_status, (status,)).fetchall()
    else:
        rows = conn.execute(sql_all).fetchall()
    return [_row_to_record(r) for r in rows]


def _legacy_approval_matches_capture(
    conn: sqlite3.Connection,
    resource_id: str,
    scope: str,
    capture_id: str,
    approval_ts: str,
) -> bool:
    """Legacy rows without [capture:...] only cover the original capture, never a refetch."""
    return legacy_approval_matches_capture(conn, resource_id, scope, capture_id, approval_ts)


def effective_approval(
    conn: sqlite3.Connection,
    resource_id: str,
    scope: str,
    *,
    capture_id: str | None = None,
) -> ApprovalRecord | None:
    """该 (resource, scope[, capture_id]) 当前有效的人类批准：
    最新一条 approved 且未被 revoked/expired 的请求（绑定 [capture:...] 时
    仅匹配相同 capture_id；旧行禁止跨版本授权 refetch 后的新 capture）。"""
    if scope not in _ALLOWED_SCOPES:
        msg = f"scope={scope!r} 不在允许集 {sorted(_ALLOWED_SCOPES)}"
        raise ValueError(msg)
    has_col = _has_capture_id_col(conn)
    sql = (
        f"SELECT {_select_cols(conn)} FROM approval_requests "
        "WHERE resource_id=? AND status='approved' ORDER BY decided_at DESC, created_at DESC"
    )
    for row in conn.execute(sql, (resource_id,)).fetchall():
        try:
            scopes = json.loads(row["scopes"])
        except (TypeError, ValueError):
            continue
        if scope not in scopes:
            continue
        if capture_id is not None:
            bound = row["capture_id"] if has_col else _extract_capture_tag(row["note"])
            if bound is not None:
                if bound != capture_id:
                    continue
            else:
                ts = str(row["decided_at"] or row["created_at"] or "")
                if not _legacy_approval_matches_capture(conn, resource_id, scope, capture_id, ts):
                    continue
        return _row_to_record(row)
    return None
