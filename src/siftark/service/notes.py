"""用户笔记服务（R02-T04，契约 §2.3）。

R01-7 的根因：``queue.submit`` 的 note 只进内存返回值（SubmitResult.note），
orchestrator 不读、jobs 表无列——提交即丢。本模块把 note 落到既有
``user_notes`` 表（kind='note'；kind='tag' 是 T13 领地，本模块不写）。

幂等规则（契约冻结）：

- ``source='capture'``：同一资源同 body 的 note 已存在 → 返回既有行
  （``created=False``），防同请求重放反复生成相同笔记；不同 body 照常
  追加（重复 URL 的新备注不因去重丢失）。
- ``source='manual'``：每次插入新行（UI 手动编辑=追加历史，旧行不动，
  展示取每资源最新）。

笔记永不混入原件或模型生成摘要；导出/恢复随 catalog.sqlite 整库备份
（drill 备份语义含 user_notes 表）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from siftark.jobs import new_ulid

__all__ = [
    "NoteResult",
    "attach_note",
    "delete_note",
    "latest_note",
    "list_notes",
    "persist_capture_note",
    "update_note",
]


@dataclass(frozen=True, slots=True)
class NoteResult:
    """一次 attach_note 的结果。"""

    note_id: str
    resource_id: str
    created: bool  # False = 命中幂等既有行（capture 来源同 body 重放）


def attach_note(
    conn: sqlite3.Connection,
    resource_id: str,
    body: str | None,
    *,
    source: str = "capture",
) -> NoteResult | None:
    """把一条用户备注落库（调用方负责 commit/rollback 事务边界）。

    body 为空或纯空白 → 返回 None（不建行）。source 语义见模块 docstring。
    """
    text = (body or "").strip()
    if not text:
        return None
    if source == "capture":
        existing = conn.execute(
            "SELECT note_id FROM user_notes"
            " WHERE resource_id=? AND kind='note' AND body=?"
            " ORDER BY created_at DESC, note_id DESC LIMIT 1",
            (resource_id, text),
        ).fetchone()
        if existing is not None:
            return NoteResult(existing["note_id"], resource_id, created=False)
    note_id = new_ulid()
    conn.execute(
        "INSERT INTO user_notes (note_id, resource_id, kind, body) VALUES (?, ?, 'note', ?)",
        (note_id, resource_id, text),
    )
    return NoteResult(note_id, resource_id, created=True)


def list_notes(
    conn: sqlite3.Connection, resource_id: str
) -> list[sqlite3.Row]:
    """资源的全部笔记，新→旧（展示取最新，历史在详情可见）。"""
    return list(
        conn.execute(
            "SELECT note_id, body, created_at FROM user_notes"
            " WHERE resource_id=? AND kind='note'"
            " ORDER BY created_at DESC, note_id DESC",
            (resource_id,),
        )
    )


def latest_note(conn: sqlite3.Connection, resource_id: str) -> sqlite3.Row | None:
    """资源最新一条笔记（无则 None）。"""
    return conn.execute(
        "SELECT note_id, body, created_at FROM user_notes"
        " WHERE resource_id=? AND kind='note'"
        " ORDER BY created_at DESC, note_id DESC LIMIT 1",
        (resource_id,),
    ).fetchone()


def update_note(conn: sqlite3.Connection, note_id: str, body: str) -> bool:
    """Update an existing user note's body (non-empty); returns True if updated."""
    text = (body or "").strip()
    if not text:
        raise ValueError("note body cannot be empty")
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "UPDATE user_notes SET body=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
            "WHERE note_id=? AND kind='note'",
            (text, note_id),
        )
        updated = cur.rowcount == 1
        if owns:
            conn.commit()
    except BaseException:
        if owns:
            conn.rollback()
        raise
    return updated


def delete_note(conn: sqlite3.Connection, note_id: str) -> bool:
    """Delete an existing user note (kind='note' only); returns True if deleted."""
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "DELETE FROM user_notes WHERE note_id=? AND kind='note'",
            (note_id,),
        )
        deleted = cur.rowcount == 1
        if owns:
            conn.commit()
    except BaseException:
        if owns:
            conn.rollback()
        raise
    return deleted


def persist_capture_note(
    conn: sqlite3.Connection, resource_id: str, note: str | None
) -> None:
    """把提交备注落到 user_notes（R02-T04，R01-7 修复）。

    在 queue.submit 之后调用（submit 自带事务已提交，此处无活动事务）；
    capture 来源幂等（同资源同 body 不重复建行）。失败收藏也保留备注
    （备注属用户整理信息，不随抓取成败丢弃）。空白备注无行。
    """
    if not (note or "").strip():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        attach_note(conn, resource_id, note, source="capture")
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
