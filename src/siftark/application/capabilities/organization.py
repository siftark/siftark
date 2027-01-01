"""Organization, capture submission, note proposal, and optional Vault read capabilities."""

from __future__ import annotations

import sqlite3
from typing import Any

from siftark.application.intake import CaptureIn, capture_payload
from siftark.plugins import get_vault_provider
from siftark.service import topics as topics_mod

__all__ = [
    "capture_request",
    "notes_propose",
    "topics_list",
    "xvault_query",
    "xvault_status",
]


def topics_list(conn: sqlite3.Connection) -> dict[str, Any]:
    items = [
        {"topic_id": t.topic_id, "title": t.title, "note": getattr(t, "description", None)}
        for t in topics_mod.list_topics(conn)
    ]
    return {"items": items, "total": len(items)}


def capture_request(
    service: Any,
    *,
    url: str,
    note: str = "",
    intent: str = "page",
) -> dict[str, Any]:
    status_code, receipt = capture_payload(service, CaptureIn(url=url, note=note, intent=intent))
    if status_code >= 400:
        raise ValueError(receipt.get("error", {}).get("next_action") or "收藏未完成。")
    return {
        "ok": True,
        "resource_id": receipt.get("resource_id"),
        "capture_id": receipt.get("capture_id"),
        "job_id": receipt.get("job_id"),
        "state": receipt.get("state"),
        "duplicate": bool(receipt.get("duplicate")),
        "next_action": receipt.get("next_action"),
    }


def notes_propose(
    service: Any,
    *,
    resource_id: str,
    body: str,
    basis: str = "agent_suggestion",
    capture_id: str | None = None,
    doc_id: str | None = None,
) -> dict[str, Any]:
    del capture_id, doc_id
    text = body.strip()
    if not text:
        raise ValueError("笔记内容不能为空。")
    with service.catalog_connection() as conn:
        note_id = topics_mod.suggest_note(
            conn,
            resource_id=resource_id,
            body=text,
            basis=basis,
        )
        conn.commit()
    return {
        "note_id": note_id,
        "resource_id": resource_id,
        "status": "pending",
        "author": "agent",
        "message": "已登记为待确认笔记建议。",
    }


def xvault_status(service: Any) -> dict[str, Any]:
    provider = get_vault_provider()
    if provider is None or provider.status is None:
        raise RuntimeError("vault provider not installed")
    return provider.status(service)


def xvault_query(service: Any, *, kind: str, **kwargs: Any) -> dict[str, Any]:
    provider = get_vault_provider()
    if provider is None or provider.query is None:
        raise RuntimeError("vault provider not installed")
    return provider.query(service, kind=kind, **kwargs)
