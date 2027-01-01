"""Cycle-free durable transcription action proposal helpers shared by Agent and application."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from siftark.asr.destination import classify_asr_endpoint, endpoint_fingerprint
from siftark.export.public_text import safe_object
from siftark.jobs import new_ulid
from siftark.jobs.queue import utc_now_iso
from siftark.service.resource_state import (
    ACTION_TRANSCRIBE,
    inspect_resource_state,
    sanitize_external_native_id,
    sanitize_text_urls,
)

__all__ = [
    "ACTIVE_ACTION_STATES",
    "DEFAULT_ACTION_TTL_HOURS",
    "append_action_event",
    "create_transcription_action_request",
    "expire_stale_action_if_needed",
    "expiry_iso",
    "row_to_action",
]

DEFAULT_ACTION_TTL_HOURS = 24
ACTIVE_ACTION_STATES = ("pending_confirmation", "confirmed", "queued", "running")


def expiry_iso(hours: int = DEFAULT_ACTION_TTL_HOURS) -> str:
    dt = datetime.now(UTC) + timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _sanitize_value_urls(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_text_urls(value)
    if isinstance(value, list):
        return [_sanitize_value_urls(item) for item in value]
    if isinstance(value, dict):
        return {k: _sanitize_value_urls(v) for k, v in value.items() if k != "submitted_url"}
    return value


def _sanitize_action_dict(data: dict[str, Any]) -> dict[str, Any]:
    raw_params = data.get("params")
    clean_params: dict[str, Any] = {}
    if isinstance(raw_params, dict):
        for k, v in raw_params.items():
            if k == "submitted_url":
                continue
            if k == "native_id":
                clean_params[k] = sanitize_external_native_id(v)
            elif k == "title":
                clean_params[k] = sanitize_text_urls(v) if isinstance(v, str) else v
            else:
                clean_params[k] = _sanitize_value_urls(v)
    clean_events = []
    for ev in data.get("events") or ():
        if isinstance(ev, dict):
            detail = ev.get("detail")
            clean_events.append(
                {
                    **ev,
                    "detail": _sanitize_value_urls(detail) if isinstance(detail, dict) else {},
                }
            )
    sanitized = {
        **data,
        "summary_text": sanitize_text_urls(data.get("summary_text")),
        "params": clean_params,
        "events": clean_events,
    }
    return safe_object(sanitized, None)


def row_to_action(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    try:
        params = json.loads(row["params_json"] or "{}")
    except ValueError:
        params = {}
    events = [
        {
            "event_type": ev["event_type"],
            "actor": ev["actor"],
            "detail": json.loads(ev["detail_json"] or "{}"),
            "created_at": ev["created_at"],
        }
        for ev in conn.execute(
            "SELECT event_type, actor, detail_json, created_at FROM action_events "
            "WHERE action_id=? ORDER BY created_at ASC, event_id ASC",
            (row["action_id"],),
        ).fetchall()
    ]
    return _sanitize_action_dict(
        {
            "action_id": row["action_id"],
            "action_kind": row["action_kind"],
            "resource_id": row["resource_id"],
            "capture_id": row["capture_id"],
            "source_job_id": row["source_job_id"],
            "execution_job_id": row["execution_job_id"],
            "session_id": row["session_id"],
            "run_id": row["run_id"],
            "caller": row["caller"],
            "state": row["state"],
            "summary_text": row["summary_text"],
            "error_category": row["error_category"],
            "params": params,
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "events": events,
        }
    )


def append_action_event(
    conn: sqlite3.Connection,
    action_id: str,
    event_type: str,
    actor: str,
    detail: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO action_events(event_id, action_id, event_type, actor, detail_json) "
        "VALUES (?,?,?,?,?)",
        (
            new_ulid(),
            action_id,
            event_type,
            actor,
            json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
        ),
    )


def expire_stale_action_if_needed(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    if (
        row["state"] == "pending_confirmation"
        and row["expires_at"]
        and row["expires_at"] < utc_now_iso()
    ):
        conn.execute(
            "UPDATE action_requests SET state='expired', updated_at=? WHERE action_id=? "
            "AND state='pending_confirmation'",
            (utc_now_iso(), row["action_id"]),
        )
        append_action_event(conn, row["action_id"], "expired", "system", {})
        fresh = conn.execute(
            "SELECT * FROM action_requests WHERE action_id=?", (row["action_id"],)
        ).fetchone()
        return fresh or row
    return row


def create_transcription_action_request(
    conn: sqlite3.Connection,
    library_root: Path,
    policy: Any,
    *,
    caller: str,
    resource_id: str,
    capture_id: str | None = None,
    keep_audio: bool = False,
    idempotency_key: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Create or reuse a durable ``pending_confirmation`` transcription request."""
    state = inspect_resource_state(
        conn,
        library_root,
        policy,
        resource_id=resource_id,
        capture_id=capture_id,
        probe_provider=False,
    )
    cid = state["capture_id"]
    if not cid:
        raise ValueError("该视频尚未建立采集版本，无法发起转写。")
    t_info = state["transcription"]
    if not t_info["can_request_local"] and t_info["state"] not in ("queued", "running"):
        raise ValueError(t_info["reason"] or "当前视频暂不支持发起本地转写。")
    if t_info["state"] in ("has_platform_subtitle", "transcribed_local"):
        return {
            "created": False,
            "executed": False,
            "state": t_info["state"],
            "resource_id": state["resource_id"],
            "capture_id": cid,
            "action": t_info.get("active_action"),
            "message": t_info["reason"],
        }

    endpoint = policy.asr.endpoint
    dest_mode = classify_asr_endpoint(endpoint)
    fp = endpoint_fingerprint(endpoint) if dest_mode != "invalid" else ""
    source_job_id = t_info.get("source_job_id")
    safe_nid = sanitize_external_native_id(state["native_id"])
    title = sanitize_text_urls(state["title"]) or safe_nid or "视频"
    from siftark.summarize.llm import is_local_loopback_llm

    local_summary_copy = (
        "完成后仅在本机生成摘要，不自动发给云端摘要模型，"
        if is_local_loopback_llm(policy)
        else "仅建立本地检索索引，不自动发给云端摘要模型，"
    )
    summary_text = (
        f"转写《{title}》：将获取音频，在本机转写服务处理；"
        f"不做画面分析，{local_summary_copy}默认不长期保留音频。"
    )
    params = {
        "destination_mode": "local_only",
        "endpoint_mode": dest_mode,
        "endpoint_fingerprint": fp,
        "keep_audio": bool(keep_audio),
        "allow_audio_fetch": True,
        "title": title,
        "native_id": safe_nid,
        "platform": state["platform"],
        "policy_revision": str(policy.auto_transcription.consent_revision),
    }

    conn.execute("BEGIN IMMEDIATE")
    try:
        if idempotency_key:
            idem = conn.execute(
                "SELECT * FROM action_requests WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if idem is not None:
                idem = expire_stale_action_if_needed(conn, idem)
                try:
                    idem_params = json.loads(idem["params_json"] or "{}")
                except (TypeError, ValueError):
                    idem_params = {}
                if (
                    idem["action_kind"] != ACTION_TRANSCRIBE
                    or idem["resource_id"] != state["resource_id"]
                    or idem["capture_id"] != cid
                    or bool(idem_params.get("keep_audio", False)) != bool(keep_audio)
                ):
                    conn.commit()
                    raise ValueError("幂等键已被其他操作或不同参数使用。")
                conn.commit()
                return {
                    "created": False,
                    "executed": idem["state"] in ("queued", "running", "completed", "partial"),
                    "state": idem["state"],
                    "resource_id": idem["resource_id"],
                    "capture_id": idem["capture_id"],
                    "action_id": idem["action_id"],
                    "action": row_to_action(conn, idem),
                    "next_action": "confirm_in_desktop"
                    if idem["state"] == "pending_confirmation"
                    else idem["state"],
                }

        existing = conn.execute(
            "SELECT * FROM action_requests "
            "WHERE action_kind=? AND resource_id=? AND capture_id=? "
            "AND state IN ('pending_confirmation','confirmed','queued','running') "
            "LIMIT 1",
            (ACTION_TRANSCRIBE, state["resource_id"], cid),
        ).fetchone()
        if existing is not None:
            existing = expire_stale_action_if_needed(conn, existing)
            if existing["state"] in ACTIVE_ACTION_STATES:
                if idempotency_key:
                    if existing["idempotency_key"] is None:
                        try:
                            existing_params = json.loads(existing["params_json"] or "{}")
                        except (TypeError, ValueError):
                            existing_params = {}
                        if bool(existing_params.get("keep_audio", False)) == bool(keep_audio):
                            conn.execute(
                                "UPDATE action_requests SET idempotency_key=? "
                                "WHERE action_id=?",
                                (idempotency_key, existing["action_id"]),
                            )
                    elif existing["idempotency_key"] != idempotency_key:
                        conn.commit()
                        raise ValueError("已有待处理操作绑定了其他幂等键。")
                conn.commit()
                return {
                    "created": False,
                    "executed": existing["state"] in ("queued", "running"),
                    "state": (
                        "awaiting_human_confirmation"
                        if existing["state"] == "pending_confirmation"
                        else existing["state"]
                    ),
                    "resource_id": existing["resource_id"],
                    "capture_id": existing["capture_id"],
                    "action_id": existing["action_id"],
                    "action": row_to_action(conn, existing),
                    "next_action": "confirm_in_desktop"
                    if existing["state"] == "pending_confirmation"
                    else existing["state"],
                }

        action_id = new_ulid()
        conn.execute(
            "INSERT INTO action_requests("
            "action_id, action_kind, resource_id, capture_id, source_job_id, "
            "session_id, run_id, caller, state, idempotency_key, params_json, "
            "summary_text, expires_at"
            ") VALUES (?,?,?,?,?,?,?,?, 'pending_confirmation', ?,?,?,?)",
            (
                action_id,
                ACTION_TRANSCRIBE,
                state["resource_id"],
                cid,
                source_job_id,
                session_id,
                run_id,
                caller,
                idempotency_key,
                json.dumps(params, ensure_ascii=False, separators=(",", ":")),
                summary_text,
                expiry_iso(),
            ),
        )
        append_action_event(
            conn,
            action_id,
            "requested",
            caller,
            {
                "resource_id": state["resource_id"],
                "capture_id": cid,
                "keep_audio": bool(keep_audio),
            },
        )
        row = conn.execute(
            "SELECT * FROM action_requests WHERE action_id=?", (action_id,)
        ).fetchone()
        conn.commit()
        assert row is not None
        return {
            "created": True,
            "executed": False,
            "state": "awaiting_human_confirmation",
            "resource_id": row["resource_id"],
            "capture_id": row["capture_id"],
            "action_id": action_id,
            "action": row_to_action(conn, row),
            "next_action": "confirm_in_desktop",
        }
    except BaseException:
        conn.rollback()
        raise
