"""Short, atomic catalog transactions for durable conversations (R05-T03)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from siftark.agent.failures import failure
from siftark.agent.types import sanitize_urls_in_text
from siftark.jobs import new_ulid

ACTIVE = ("queued", "running")
MAX_MESSAGES_BEFORE_RUN = 198
TERMINAL = ("completed", "failed", "cancelled", "interrupted")


class ConversationBusy(ValueError):
    pass


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def session(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM agent_sessions WHERE session_id=?", (session_id,)).fetchone()
    if row is None:
        raise LookupError("对话不存在，请新建对话。")
    result = dict(row)
    result["scope"] = json.loads(result.pop("scope_json"))
    return result


def run(conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM agent_runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise LookupError("这次回答不存在。")
    return dict(row)


def route(events_json: str) -> dict | None:
    events = json.loads(events_json)
    return events[0].get("selection") if events else None


def last_selection(conn: sqlite3.Connection, session_id: str) -> dict:
    row = conn.execute(
        "SELECT events_json FROM agent_runs WHERE session_id=? AND state='completed' "
        "AND json_extract(events_json, '$[0].local_turn') IS NULL "
        "ORDER BY created_at DESC,run_id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    return (route(row[0]) or {}) if row else {}


def enqueue(
    conn: sqlite3.Connection,
    *,
    question: str,
    scope: dict[str, str],
    scope_label: str,
    web_research: bool,
    request_id: str,
    owner: str,
    session_id: str | None = None,
    selection: dict | None = None,
) -> tuple[dict[str, Any], bool]:
    """Globally deduplicate request IDs, including the first message of a chat."""
    # Normalize before comparison and persistence, including direct callers.
    question, scope_label = sanitize_urls_in_text(question), sanitize_urls_in_text(scope_label)
    stamp = now()
    try:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT * FROM agent_runs WHERE request_id=?", (request_id,)
        ).fetchone()
        if previous is not None:
            existing_session = session(conn, previous["session_id"])
            if (
                previous["question"] != question
                or route(previous["events_json"]) != selection
                or existing_session["scope"] != scope
                or bool(previous["web_research"]) != web_research
                or (session_id and session_id != previous["session_id"])
            ):
                raise ValueError("这次请求已使用，请重新发送。")
            conn.commit()
            return dict(previous), False
        if session_id:
            stored = session(conn, session_id)
            if stored["scope"] != scope:
                raise ValueError("这段对话的资料范围已固定，请新建对话切换范围。")
        else:
            session_id = new_ulid()
            conn.execute(
                "INSERT INTO agent_sessions(session_id,title,scope_json,scope_label,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (session_id, question[:50], json.dumps(scope), scope_label, stamp, stamp),
            )
        if conn.execute(
            "SELECT 1 FROM agent_runs WHERE session_id=? AND state IN ('queued','running')",
            (session_id,),
        ).fetchone():
            raise ConversationBusy("正在处理上一条问题，你可以先停止回答，再继续提问。")
        if (
            conn.execute(
                "SELECT COUNT(*) FROM agent_messages WHERE session_id=?", (session_id,)
            ).fetchone()[0]
            >= MAX_MESSAGES_BEFORE_RUN
        ):
            raise ValueError("这段对话过长，请新建对话继续。")
        run_id = new_ulid()
        conn.execute(
            "INSERT INTO agent_runs(run_id,session_id,request_id,question,web_research,owner,"
            "state,label,created_at,updated_at) VALUES(?,?,?,?,?,?,'queued',?,?,?)",
            (
                run_id,
                session_id,
                request_id,
                question,
                int(web_research),
                owner,
                "已收到，正在等待处理",
                stamp,
                stamp,
            ),
        )
        if selection:
            metadata = {
                "label": "本轮模型",
                "detail": selection["name"],
                "created_at": stamp,
                "selection": selection,
            }
            conn.execute(
                "UPDATE agent_runs SET events_json=? WHERE run_id=?",
                (json.dumps([metadata], ensure_ascii=False), run_id),
            )
        conn.execute(
            "INSERT INTO agent_messages(message_id,session_id,run_id,role,text,created_at) "
            "VALUES(?,?,?,'user',?,?)",
            (new_ulid(), session_id, run_id, question, stamp),
        )
        conn.execute(
            "UPDATE agent_sessions SET updated_at=? WHERE session_id=?", (stamp, session_id)
        )
        conn.commit()
        return run(conn, run_id), True
    except BaseException:
        conn.rollback()
        raise


def progress(conn: sqlite3.Connection, run_id: str, event: dict) -> None:
    """Retain a bounded record of ordinary progress, never exception bodies."""
    row = run(conn, run_id)
    if row["state"] not in ACTIVE:
        return
    label = str(event.get("label") or "正在整理回答")[:160]
    detail = str(event.get("detail") or "")[:300]
    clean = {"label": label, "detail": detail, "created_at": now()}
    coverage = event.get("coverage")
    if isinstance(coverage, dict):
        counts = {
            key: coverage[key]
            for key in (
                "read_blocks",
                "total_blocks",
                "complete_blocks",
                "read_chars",
                "notes_read",
                "web_sources",
            )
            if type(coverage.get(key)) is int and 0 <= coverage[key] <= 1_000_000_000
        }
        flags = {
            key: coverage[key]
            for key in ("partial", "scope_complete")
            if type(coverage.get(key)) is bool
        }
        if counts or flags:
            clean["coverage"] = {**counts, **flags}
    events = [*json.loads(row["events_json"]), clean]
    if len(events) > 30:
        events = events[:1] + events[-29:] if "selection" in events[0] else events[-30:]
    conn.execute(
        "UPDATE agent_runs SET state='running',label=?,detail=?,events_json=?,updated_at=? "
        "WHERE run_id=? AND state IN ('queued','running')",
        (label, detail, json.dumps(events, ensure_ascii=False), now(), run_id),
    )
    conn.commit()


def count_request(conn: sqlite3.Connection, run_id: str, *, limit: int = 8) -> None:
    if type(limit) is not int or not 2 <= limit <= 16:
        raise ValueError("invalid request limit")
    cursor = conn.execute(
        "UPDATE agent_runs SET model_calls=model_calls+1,updated_at=? "
        "WHERE run_id=? AND state='running' AND model_calls<?",
        (now(), run_id, limit),
    )
    conn.commit()
    if not cursor.rowcount:
        raise ValueError("这次回答已停止或达到处理上限，请再问一个更具体的问题。")


def finish(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    state: str,
    label: str,
    detail: str = "",
    text: str | None = None,
    sources: list[dict] | None = None,
    history_json: str | None = None,
    preserve_history: bool = False,
    tool_calls: int = 0,
    error_category: str | None = None,
) -> bool:
    if state not in TERMINAL:
        raise ValueError("invalid terminal state")
    stamp = now()
    try:
        conn.execute("BEGIN IMMEDIATE")
        record = run(conn, run_id)
        if record["state"] not in ACTIVE:
            conn.rollback()
            return False
        conn.execute(
            "UPDATE agent_runs SET state=?,label=?,detail=?,tool_calls=?,error_category=?,"
            "updated_at=?,finished_at=? WHERE run_id=?",
            (state, label, detail, tool_calls, error_category, stamp, stamp, run_id),
        )
        if state == "completed" and text is not None:
            conn.execute(
                "INSERT INTO agent_messages(message_id,session_id,run_id,role,text,"
                "sources_json,created_at) VALUES(?,?,?,'assistant',?,?,?)",
                (
                    new_ulid(),
                    record["session_id"],
                    run_id,
                    text,
                    json.dumps(sources or [], ensure_ascii=False),
                    stamp,
                ),
            )
            if preserve_history:
                conn.execute(
                    "UPDATE agent_sessions SET updated_at=? WHERE session_id=?",
                    (stamp, record["session_id"]),
                )
            else:
                conn.execute(
                    "UPDATE agent_sessions SET history_json=?,updated_at=? WHERE session_id=?",
                    (history_json, stamp, record["session_id"]),
                )
        conn.commit()
        return True
    except BaseException:
        conn.rollback()
        raise


def payload(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    stored = session(conn, session_id)
    messages = []
    for row in conn.execute(
        "SELECT m.role,m.text,m.sources_json,m.created_at,m.run_id,"
        "json_extract(r.events_json, '$[0].selection.name') AS model_name,"
        "r.events_json AS run_events_json "
        "FROM agent_messages m LEFT JOIN agent_runs r USING(run_id) "
        "WHERE m.session_id=? ORDER BY m.created_at,m.message_id LIMIT 200",
        (session_id,),
    ):
        item = dict(row)
        raw_events = item.pop("run_events_json", None)
        item.pop("run_id", None)
        if not item["model_name"] or item["role"] != "assistant":
            item.pop("model_name")
        item["sources"] = json.loads(item.pop("sources_json"))
        if item["role"] == "assistant" and raw_events:
            try:
                parsed_events = json.loads(raw_events)
            except ValueError:
                parsed_events = []
            for ev in parsed_events:
                if isinstance(ev, dict) and isinstance(ev.get("local_turn"), dict):
                    item["local_turn"] = ev["local_turn"]
                    break
        messages.append(item)
    latest = conn.execute(
        "SELECT * FROM agent_runs WHERE session_id=? ORDER BY created_at DESC,run_id DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    active = None
    if latest is not None and latest["state"] != "completed":
        active = {key: latest[key] for key in ("run_id", "state", "label", "detail")}
        active["events"] = json.loads(latest["events_json"])
        active["next_action"] = "等待完成，也可以停止" if latest["state"] in ACTIVE else "重新提问"
        # Retrying is a real button. A link back to this same failed chat adds
        # no action and leaves the user in a loop.
        active["href"] = ""
        if latest["state"] == "failed":
            reason = failure(latest["error_category"])
            active.update(
                label=reason.label,
                detail=reason.detail,
                next_action=reason.next_action,
                retryable=reason.retryable,
                error_category=reason.category,
            )
            if reason.category == "agent_failed" and not latest["detail"]:
                active["detail"] = "这条旧记录没有保存具体原因。问题已保留，可以重试。"
            if reason.target == "settings":
                active.update(href="/settings", action_label="打开 AI 设置")
            elif reason.target == "new_chat":
                query = urlencode(stored["scope"])
                active.update(
                    href="/search" + ("?" + query if query else ""), action_label="新建对话"
                )
            elif reason.target == "resources":
                active.update(href="/resources", action_label="选择收藏")
            elif reason.target == "source":
                capture = stored["scope"].get("capture")
                source = (
                    conn.execute(
                        "SELECT resource_id FROM captures WHERE capture_id=?", (capture,)
                    ).fetchone()
                    if capture
                    else None
                )
                if source is not None:
                    active.update(
                        href="/read/"
                        + source["resource_id"]
                        + "?"
                        + urlencode({"capture": capture}),
                        action_label="查看原文",
                    )
    return {
        "session_id": session_id,
        "title": stored["title"],
        "scope_label": stored["scope_label"],
        "messages": messages,
        "active_run": active,
        "processing_events": json.loads(latest["events_json"]) if latest is not None else [],
    }


def recent(conn: sqlite3.Connection, scope: dict[str, str]) -> list[dict]:
    """The library entry lists all chats; a collection entry keeps its scope."""
    limited_scope = bool(scope.get("capture") or scope.get("topic"))
    rows = conn.execute(
        "SELECT session_id,title,scope_json FROM agent_sessions ORDER BY updated_at DESC"
        + ("" if limited_scope else " LIMIT 20")
    )
    items = []
    for row in rows:
        if limited_scope and json.loads(row["scope_json"]) != scope:
            continue
        items.append(
            {
                "session_id": row["session_id"],
                "title": row["title"],
                "href": "/search?" + urlencode({"chat": row["session_id"]}),
            }
        )
        if len(items) == 20:
            break
    return items


def conversation_history(
    conn: sqlite3.Connection, query: str, *, offset: int, limit: int
) -> tuple[int, list[dict]]:
    """Look only in visible conversation messages, never in model history or draft events."""
    rows = conn.execute(
        """WITH matched AS (
            SELECT s.session_id AS id, s.title, s.scope_label AS label, s.updated_at,
                   m.message_id
            FROM agent_sessions s
            LEFT JOIN agent_messages m ON m.message_id = (
                SELECT m1.message_id FROM agent_messages m1
                WHERE m1.session_id=s.session_id
                  AND (:q='' OR instr(lower(m1.text),lower(:q))>0)
                ORDER BY m1.created_at DESC,m1.message_id DESC LIMIT 1)
            WHERE :q='' OR instr(lower(s.title),lower(:q))>0
               OR instr(lower(s.scope_label),lower(:q))>0 OR m.message_id IS NOT NULL
        ), page AS (
            SELECT *, count(*) OVER () AS total FROM matched
            ORDER BY updated_at DESC,id DESC LIMIT :limit OFFSET :offset
        )
        SELECT p.id, p.title, p.label, p.total, p.updated_at,
            substr(m.text,max(1,instr(lower(m.text),lower(:q))-24),144) AS excerpt,
            (SELECT state FROM agent_runs r WHERE r.session_id=p.id
             ORDER BY r.created_at DESC,r.run_id DESC LIMIT 1) AS state
        FROM page p LEFT JOIN agent_messages m ON m.message_id=p.message_id
        ORDER BY p.updated_at DESC,p.id DESC""",
        {"q": query.strip(), "limit": limit, "offset": offset},
    ).fetchall()
    if not rows and offset:
        return conversation_history(conn, query, offset=0, limit=1)[0], []
    return (rows[0]["total"] if rows else 0), [dict(row) for row in rows]
