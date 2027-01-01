"""Resolve an explicit library scope once. A follow-up inherits its saved scope."""

from __future__ import annotations

from typing import Any

from siftark.agent import store as agent_store
from siftark.search.scope import SearchScope
from siftark.service import ClipService


def search_context(service: ClipService, params: Any) -> tuple[SearchScope, dict[str, str], str]:
    tid = str(params.get("topic") or "").strip() or None
    cid = str(params.get("capture") or "").strip() or None
    history = str(params.get("history") or "").strip() in ("1", "true")
    label = "全部收藏"
    hidden: dict[str, str] = {}
    if tid:
        label = service.topic_details(tid).title
        hidden["topic"] = tid
    if cid:
        with service.catalog_connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(s.title_override, r.title) FROM captures c JOIN resources r ON "
                "r.resource_id=c.resource_id LEFT JOIN resource_user_state s ON "
                "s.resource_id=r.resource_id WHERE c.capture_id=?",
                (cid,),
            ).fetchone()
        if row is None:
            raise LookupError(cid)
        label = row[0] or "当前资料"
        hidden["capture"] = cid
    if history:
        hidden["history"] = "1"
    return SearchScope(topic_id=tid, capture_id=cid, history=history), hidden, label


def agent_context(
    service: ClipService, params: Any
) -> tuple[SearchScope, dict[str, str], str, str | None]:
    sid = str(params.get("session_id") or params.get("chat") or "").strip() or None
    if sid:
        with service.catalog_connection() as conn:
            stored = agent_store.session(conn, sid)
        for key in ("capture", "topic", "history"):
            if params.get(key) is not None and str(params[key]) != stored["scope"].get(key, ""):
                raise ValueError("这段对话的资料范围已固定，请新建对话切换范围。")
        scope, hidden, label = search_context(service, stored["scope"])
        return scope, hidden, label, sid
    scope, hidden, label = search_context(service, params)
    return scope, hidden, label, None
