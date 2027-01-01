"""Video transcription, job inspection, summary, translation, and index capabilities."""

from __future__ import annotations

import sqlite3
from typing import Any

from siftark.application.capabilities.actions import request_transcription_action
from siftark.application.capabilities.context import InteractionContext
from siftark.service.capture_select import select_capture
from siftark.service.resource_state import (
    inspect_resource_state,
    sanitize_resource_state,
)
from siftark.service.stages import register_stage_jobs
from siftark.service.summary_requests import request_manual_summary
from siftark.service.translation import request as request_translation

__all__ = [
    "jobs_get",
    "jobs_list",
    "request_index",
    "request_summary",
    "request_translation_cap",
    "transcription_request",
    "transcription_status",
]


def transcription_status(
    conn: sqlite3.Connection,
    library_root: Any,
    policy: Any,
    *,
    resource_id: str | None = None,
    capture_id: str | None = None,
    native_id: str | None = None,
    probe_provider: bool = False,
) -> dict[str, Any]:
    raw = inspect_resource_state(
        conn,
        library_root,
        policy,
        resource_id=resource_id,
        capture_id=capture_id,
        native_id=native_id,
        probe_provider=probe_provider,
    )
    state = sanitize_resource_state(raw, library_root)
    return {
        "resource_id": state["resource_id"],
        "capture_id": state["capture_id"],
        "platform": state["platform"],
        "native_id": state["native_id"],
        "title": state["title"],
        "capture_state": state["capture_state"],
        "coverage": state["coverage"],
        "content": state["content"],
        "transcription": state["transcription"],
        "available_actions": state["available_actions"],
    }


def transcription_request(
    service: Any,
    ctx: InteractionContext,
    *,
    resource_id: str,
    capture_id: str | None = None,
    keep_audio: bool = False,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return request_transcription_action(
        service,
        ctx,
        resource_id=resource_id,
        capture_id=capture_id,
        keep_audio=keep_audio,
        idempotency_key=idempotency_key,
    )


def jobs_get(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT job_id, resource_id, capture_id, kind, state, attempts, max_attempts, "
        "last_error, owner, lease_expires_at, cost_calls, created_at, updated_at "
        "FROM jobs WHERE job_id=?",
        (job_id,),
    ).fetchone()
    if row is None:
        raise LookupError("任务不存在。")
    return dict(row)


def jobs_list(
    conn: sqlite3.Connection,
    *,
    resource_id: str | None = None,
    kind: str | None = None,
    state: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[object] = []
    if resource_id:
        clauses.append("resource_id=?")
        params.append(resource_id)
    if kind:
        clauses.append("kind=?")
        params.append(kind)
    if state:
        clauses.append("state=?")
        params.append(state)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(min(max(limit, 1), 100))
    rows = conn.execute(
        "SELECT job_id, resource_id, capture_id, kind, state, attempts, max_attempts, "
        f"last_error, owner, lease_expires_at, cost_calls, created_at, updated_at "
        f"FROM jobs {where} ORDER BY created_at DESC, job_id DESC LIMIT ?",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def request_summary(
    service: Any,
    *,
    resource_id: str | None = None,
    capture_id: str | None = None,
    fresh: bool = False,
) -> dict[str, Any]:
    with service.catalog_connection() as conn:
        if resource_id:
            selected = select_capture(
                conn,
                resource_id,
                capture_id=capture_id,
                library_root=service.cfg.library_root,
            )
            capture_id = selected.capture_id
        elif not capture_id:
            raise ValueError("需要指定 resource_id 或 capture_id。")
        result = request_manual_summary(conn, service.cfg.library_root, capture_id, fresh=fresh)
    return {
        "ok": bool(result.job_id),
        "capture_id": capture_id,
        "job_id": result.job_id,
        "message": result.message,
        "status": "queued" if result.job_id else "rejected",
    }


def request_translation_cap(
    service: Any,
    *,
    resource_id: str | None = None,
    capture_id: str | None = None,
    force_retranslate: bool = False,
) -> dict[str, Any]:
    with service.catalog_connection() as conn:
        if resource_id:
            selected = select_capture(
                conn,
                resource_id,
                capture_id=capture_id,
                library_root=service.cfg.library_root,
            )
            capture_id = selected.capture_id
        elif not capture_id:
            raise ValueError("需要指定 resource_id 或 capture_id。")
        result = request_translation(
            conn,
            service.cfg.library_root,
            capture_id,
            force_retranslate=force_retranslate,
        )
    return {
        "ok": bool(result.get("ok")),
        "capture_id": capture_id,
        "queued": bool(result.get("queued")),
        "message": str(result.get("message", "")),
        "status": "queued" if result.get("queued") else "rejected",
    }


def request_index(
    service: Any,
    *,
    resource_id: str | None = None,
    capture_id: str | None = None,
) -> dict[str, Any]:
    with service.catalog_connection() as conn:
        if resource_id:
            selected = select_capture(
                conn,
                resource_id,
                capture_id=capture_id,
                library_root=service.cfg.library_root,
            )
            capture_id = selected.capture_id
        elif capture_id:
            row = conn.execute(
                "SELECT resource_id FROM captures WHERE capture_id=?", (capture_id,)
            ).fetchone()
            if row is None:
                raise LookupError("版本不存在。")
            resource_id = row["resource_id"]
        else:
            raise ValueError("需要指定 resource_id 或 capture_id。")
        created = register_stage_jobs(conn, resource_id, capture_id, kinds=("index",))
        job_row = conn.execute(
            "SELECT job_id FROM jobs WHERE kind='index' AND capture_id=? "
            "ORDER BY created_at DESC, job_id DESC LIMIT 1",
            (capture_id,),
        ).fetchone()
    return {
        "ok": True,
        "resource_id": resource_id,
        "capture_id": capture_id,
        "job_id": job_row["job_id"] if job_row else (created[0] if created else None),
        "status": "accepted",
        "message": "索引任务已登记，等待执行器处理。",
    }
