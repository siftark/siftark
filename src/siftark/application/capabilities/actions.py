"""Durable action proposals, trusted human confirmation, cancellation, and auto-grants."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from siftark.application.capabilities.context import InteractionContext
from siftark.asr.destination import classify_asr_endpoint, endpoint_fingerprint
from siftark.export.public_text import safe_object
from siftark.jobs import JobQueue, JobState, new_ulid
from siftark.jobs.queue import utc_now_iso
from siftark.media.retention import KEEP_MEDIA_KEY
from siftark.policy import PolicyEngine
from siftark.service.resource_state import (
    ACTION_TRANSCRIBE,
    inspect_resource_state,
    sanitize_external_native_id,
    sanitize_text_urls,
)

__all__ = [
    "ACTION_TRANSCRIBE",
    "cancel_action",
    "confirm_action",
    "get_action",
    "list_actions",
    "maybe_enqueue_auto_transcription",
    "reject_action",
    "request_transcription_action",
]

_DEFAULT_TTL_HOURS = 24
_ACTIVE_STATES = ("pending_confirmation", "confirmed", "queued", "running")


def _expiry_iso(hours: int = _DEFAULT_TTL_HOURS) -> str:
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


def _row_to_action(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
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


def _append_event(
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


def _expire_stale_if_needed(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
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
        _append_event(conn, row["action_id"], "expired", "system", {})
        fresh = conn.execute(
            "SELECT * FROM action_requests WHERE action_id=?", (row["action_id"],)
        ).fetchone()
        return fresh or row
    return row


def get_action(conn: sqlite3.Connection, action_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM action_requests WHERE action_id=?", (action_id,)).fetchone()
    if row is None:
        raise LookupError("操作请求不存在。")
    return _row_to_action(conn, row)


def list_actions(
    conn: sqlite3.Connection,
    *,
    states: tuple[str, ...] | None = None,
    resource_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[object] = []
    if states:
        placeholders = ",".join("?" for _ in states)
        clauses.append(f"state IN ({placeholders})")
        params.extend(states)
    if resource_id:
        clauses.append("resource_id=?")
        params.append(resource_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(min(max(limit, 1), 100))
    rows = conn.execute(
        f"SELECT * FROM action_requests {where} ORDER BY updated_at DESC, action_id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_row_to_action(conn, r) for r in rows]


def request_transcription_action(
    service: Any,
    ctx: InteractionContext,
    *,
    resource_id: str,
    capture_id: str | None = None,
    keep_audio: bool = False,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Create or reuse a durable ``pending_confirmation`` transcription request.

    NEVER grants permission or starts execution directly — even when called by
    desktop/Agent/CLI/MCP. Human approval happens solely in ``confirm_action``.
    """
    with service.catalog_connection() as conn:
        state = inspect_resource_state(
            conn,
            service.cfg.library_root,
            service.policy,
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

        endpoint = service.policy.asr.endpoint
        dest_mode = classify_asr_endpoint(endpoint)
        fp = endpoint_fingerprint(endpoint) if dest_mode != "invalid" else ""
        source_job_id = t_info.get("source_job_id")
        safe_nid = sanitize_external_native_id(state["native_id"])
        title = sanitize_text_urls(state["title"]) or safe_nid or "B 站视频"
        summary_text = (
            f"转写《{title}》：将从 B 站获取音频，在本机转写服务处理；"
            "不做画面分析，不自动发给云端摘要模型，默认不长期保留音频。"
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
            "policy_revision": str(service.policy.auto_transcription.consent_revision),
        }

        conn.execute("BEGIN IMMEDIATE")
        try:
            if idempotency_key:
                idem = conn.execute(
                    "SELECT * FROM action_requests WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if idem is not None:
                    idem = _expire_stale_if_needed(conn, idem)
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
                        "action": _row_to_action(conn, idem),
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
                existing = _expire_stale_if_needed(conn, existing)
                if existing["state"] in _ACTIVE_STATES:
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
                        "action": _row_to_action(conn, existing),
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
                    ctx.session_id,
                    ctx.run_id,
                    ctx.caller,
                    idempotency_key,
                    json.dumps(params, ensure_ascii=False, separators=(",", ":")),
                    summary_text,
                    _expiry_iso(),
                ),
            )
            _append_event(
                conn,
                action_id,
                "requested",
                ctx.caller,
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
                "action": _row_to_action(conn, row),
                "next_action": "confirm_in_desktop",
            }
        except BaseException:
            conn.rollback()
            raise


def confirm_action(
    service: Any,
    ctx: InteractionContext,
    *,
    action_id: str,
    expected_resource_id: str | None = None,
    expected_capture_id: str | None = None,
    keep_audio: bool | None = None,
) -> dict[str, Any]:
    """Atomically confirm a pending action and enqueue one capture-scoped ASR job.

    STRICTLY requires ``ctx.is_trusted_human`` (desktop UI click). Rejects
    stale, expired, mismatched-capture, or non-local endpoints.
    """
    if not ctx.is_trusted_human:
        raise PermissionError("只有可信桌面确认才能批准此操作。")
    endpoint = service.policy.asr.endpoint
    if classify_asr_endpoint(endpoint) != "local":
        raise ValueError("当前转写服务不是本机回环地址，无法开始本地转写。")
    fp = endpoint_fingerprint(endpoint)

    with service.catalog_connection() as conn:
        queue = JobQueue(conn, PolicyEngine(service.policy))
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM action_requests WHERE action_id=?", (action_id,)
            ).fetchone()
            if row is None:
                raise LookupError("操作请求不存在。")
            row = _expire_stale_if_needed(conn, row)
            if row["state"] != "pending_confirmation":
                conn.commit()
                raise ValueError(f"当前操作状态为 {row['state']}，不能再次确认。")
            if expected_resource_id and row["resource_id"] != expected_resource_id:
                raise ValueError("确认目标与当前视频不一致，请刷新后重试。")
            if expected_capture_id and row["capture_id"] != expected_capture_id:
                raise ValueError("确认版本与当前版本不一致，请刷新后重试。")
            if row["action_kind"] != ACTION_TRANSCRIBE:
                raise ValueError("暂不支持确认此类操作。")

            params = json.loads(row["params_json"] or "{}")
            effective_keep = (
                bool(params.get("keep_audio", False)) if keep_audio is None else bool(keep_audio)
            )
            # Validate target capture still exists
            cap_exists = conn.execute(
                "SELECT 1 FROM captures WHERE resource_id=? AND capture_id=?",
                (row["resource_id"], row["capture_id"]),
            ).fetchone()
            if cap_exists is None:
                conn.execute(
                    "UPDATE action_requests SET state='stale', updated_at=? WHERE action_id=?",
                    (utc_now_iso(), action_id),
                )
                _append_event(conn, action_id, "stale", "system", {"reason": "capture_missing"})
                conn.commit()
                raise ValueError("对应的视频版本已不存在，无法继续。")

            # Snapshot with explicit asr=True only for this single capture job.
            snapshot_json = json.dumps(
                {
                    "asr": True,
                    "vision": False,
                    "cloud_processing": False,
                    KEEP_MEDIA_KEY: {
                        "keep_audio": effective_keep,
                        "keep_video": False,
                    },
                },
                ensure_ascii=False,
            )
            exec_job_id = queue.enqueue_kind_in_tx(
                row["resource_id"],
                capture_id=row["capture_id"],
                kind="asr",
                permissions_json=snapshot_json,
                idempotency_key=f"action-asr:{action_id}",
                state=JobState.QUEUED,
            )

            grant_id = new_ulid()
            policy_rev = str(service.policy.auto_transcription.consent_revision)
            conn.execute(
                "INSERT INTO action_grants("
                "grant_id, action_id, grant_type, action_kind, resource_id, capture_id, "
                "source_job_id, destination_mode, endpoint_fingerprint, keep_audio, "
                "allow_audio_fetch, policy_revision, decided_by, state"
                ") VALUES (?,?,?,?,?,?,?,'local_only',?,?,?,?,?, 'active')",
                (
                    grant_id,
                    action_id,
                    "single_action",
                    ACTION_TRANSCRIBE,
                    row["resource_id"],
                    row["capture_id"],
                    row["source_job_id"],
                    fp,
                    int(effective_keep),
                    1,
                    policy_rev,
                    "desktop_human",
                ),
            )
            stamp = utc_now_iso()
            params["keep_audio"] = effective_keep
            params["endpoint_fingerprint"] = fp
            conn.execute(
                "UPDATE action_requests SET state='queued', execution_job_id=?, "
                "params_json=?, updated_at=? WHERE action_id=?",
                (
                    exec_job_id,
                    json.dumps(params, ensure_ascii=False, separators=(",", ":")),
                    stamp,
                    action_id,
                ),
            )
            _append_event(
                conn,
                action_id,
                "confirmed",
                "desktop_human",
                {
                    "grant_id": grant_id,
                    "execution_job_id": exec_job_id,
                    "keep_audio": effective_keep,
                },
            )
            fresh = conn.execute(
                "SELECT * FROM action_requests WHERE action_id=?", (action_id,)
            ).fetchone()
            conn.commit()
            assert fresh is not None
            return {
                "ok": True,
                "action_id": action_id,
                "grant_id": grant_id,
                "execution_job_id": exec_job_id,
                "state": "queued",
                "action": _row_to_action(conn, fresh),
                "message": "已授权并加入本地转写队列。",
            }
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise


def reject_action(
    service: Any,
    ctx: InteractionContext,
    *,
    action_id: str,
) -> dict[str, Any]:
    if not ctx.is_trusted_human:
        raise PermissionError("只有可信桌面确认才能拒绝此操作。")
    with service.catalog_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM action_requests WHERE action_id=?", (action_id,)
            ).fetchone()
            if row is None:
                raise LookupError("操作请求不存在。")
            if row["state"] != "pending_confirmation":
                raise ValueError(f"当前状态为 {row['state']}，无法拒绝。")
            conn.execute(
                "UPDATE action_requests SET state='denied', updated_at=? WHERE action_id=?",
                (utc_now_iso(), action_id),
            )
            _append_event(conn, action_id, "denied", "desktop_human", {})
            fresh = conn.execute(
                "SELECT * FROM action_requests WHERE action_id=?", (action_id,)
            ).fetchone()
            conn.commit()
            assert fresh is not None
            return {
                "ok": True,
                "action_id": action_id,
                "state": "denied",
                "action": _row_to_action(conn, fresh),
            }
        except BaseException:
            conn.rollback()
            raise


def cancel_action(
    service: Any,
    ctx: InteractionContext,
    *,
    action_id: str,
) -> dict[str, Any]:
    with service.catalog_connection() as conn:
        queue = JobQueue(conn, PolicyEngine(service.policy))
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM action_requests WHERE action_id=?", (action_id,)
            ).fetchone()
            if row is None:
                raise LookupError("操作请求不存在。")
            if row["state"] not in _ACTIVE_STATES:
                raise ValueError(f"当前状态为 {row['state']}，无法取消。")
            stamp = utc_now_iso()
            conn.execute(
                "UPDATE action_requests SET state='cancelled', error_category='cancelled', "
                "updated_at=? WHERE action_id=?",
                (stamp, action_id),
            )
            conn.execute(
                "UPDATE action_grants SET state='revoked', revoked_at=? "
                "WHERE action_id=? AND state='active'",
                (stamp, action_id),
            )
            exec_job_id = row["execution_job_id"]
            if exec_job_id:
                jrow = conn.execute(
                    "SELECT state FROM jobs WHERE job_id=?", (exec_job_id,)
                ).fetchone()
                if jrow is not None and jrow["state"] == "completed":
                    raise ValueError("转写结果已保存完成，无法取消。")
                consumed = conn.execute(
                    "SELECT 1 FROM action_grants WHERE action_id=? AND state='consumed' LIMIT 1",
                    (action_id,),
                ).fetchone()
                if consumed is not None:
                    raise ValueError("转写结果已保存完成，无法取消。")
                if jrow is not None and jrow["state"] not in (
                    "completed",
                    "unavailable",
                    "cancelled",
                ):
                    conn.execute(
                        "UPDATE jobs SET state='cancelled', updated_at=? WHERE job_id=?",
                        (stamp, exec_job_id),
                    )
            _append_event(conn, action_id, "cancelled", ctx.caller, {})
            fresh = conn.execute(
                "SELECT * FROM action_requests WHERE action_id=?", (action_id,)
            ).fetchone()
            conn.commit()
            del queue
            assert fresh is not None
            return {
                "ok": True,
                "action_id": action_id,
                "state": "cancelled",
                "action": _row_to_action(conn, fresh),
            }
        except BaseException:
            conn.rollback()
            raise


def maybe_enqueue_auto_transcription(
    service: Any,
    *,
    resource_id: str,
    capture_id: str | None,
    source_job_id: str | None,
    is_import: bool = False,
    duration_seconds: float | None = None,
) -> dict[str, Any] | None:
    """Enqueue an ``auto_policy`` local ASR job only when every policy gate passes.

    Serialized against ``save_transcription_settings`` via ``AUTO_POLICY_LOCK`` and
    checks the actual capture adapter so duplicate URL captures cannot bypass
    ``include_imports=False``.
    """
    from siftark.application.transcription_settings import AUTO_POLICY_LOCK

    with AUTO_POLICY_LOCK:
        return _maybe_enqueue_auto_transcription_locked(
            service,
            resource_id=resource_id,
            capture_id=capture_id,
            source_job_id=source_job_id,
            is_import=is_import,
            duration_seconds=duration_seconds,
        )


def _maybe_enqueue_auto_transcription_locked(
    service: Any,
    *,
    resource_id: str,
    capture_id: str | None,
    source_job_id: str | None,
    is_import: bool = False,
    duration_seconds: float | None = None,
) -> dict[str, Any] | None:
    cfg = service.policy.auto_transcription
    if not cfg.enabled or cfg.mode != "local_only" or not cfg.effective_from:
        return None
    if not capture_id:
        return None
    endpoint = service.policy.asr.endpoint
    if classify_asr_endpoint(endpoint) != "local":
        return None
    fp = endpoint_fingerprint(endpoint)
    if not cfg.endpoint_fingerprint or cfg.endpoint_fingerprint != fp:
        return None
    if (
        cfg.max_duration_minutes is not None
        and duration_seconds is not None
        and duration_seconds > cfg.max_duration_minutes * 60
    ):
        return None

    with service.catalog_connection() as conn:
        cap_row = conn.execute(
            "SELECT adapter, adapter_revision FROM captures WHERE resource_id=? AND capture_id=?",
            (resource_id, capture_id),
        ).fetchone()
        if cap_row is None:
            return None
        effective_is_import = (
            bool(is_import)
            or cap_row["adapter"] == "local_import"
            or cap_row["adapter_revision"] == "manual"
        )
        if effective_is_import and not cfg.include_imports:
            return None
        if not effective_is_import and not cfg.allow_audio_fetch:
            return None
        state = inspect_resource_state(
            conn,
            service.cfg.library_root,
            service.policy,
            resource_id=resource_id,
            capture_id=capture_id,
            probe_provider=False,
        )
        if state["platform"] not in cfg.platforms and not (
            effective_is_import and cfg.include_imports
        ):
            return None
        captured_at = state.get("captured_at") or ""
        if not captured_at or captured_at < cfg.effective_from:
            return None
        t_info = state["transcription"]
        if t_info["state"] != "awaiting_authorization":
            return None
        if t_info["active_action"] and t_info["active_action"]["state"] in _ACTIVE_STATES:
            return None

        queue = JobQueue(conn, PolicyEngine(service.policy))
        conn.execute("BEGIN IMMEDIATE")
        try:
            action_id = new_ulid()
            exec_job_id = queue.enqueue_kind_in_tx(
                resource_id,
                capture_id=capture_id,
                kind="asr",
                permissions_json=json.dumps(
                    {
                        "asr": True,
                        "vision": False,
                        "cloud_processing": False,
                        KEEP_MEDIA_KEY: {
                            "keep_audio": cfg.keep_audio,
                            "keep_video": False,
                        },
                    },
                    ensure_ascii=False,
                ),
                idempotency_key=f"auto-asr:{capture_id}:rev{cfg.consent_revision}",
                state=JobState.QUEUED,
            )
            grant_id = new_ulid()
            safe_nid = sanitize_external_native_id(state["native_id"])
            safe_title = sanitize_text_urls(state["title"]) or safe_nid or ""
            params = {
                "destination_mode": "local_only",
                "endpoint_mode": "local",
                "endpoint_fingerprint": fp,
                "keep_audio": cfg.keep_audio,
                "allow_audio_fetch": cfg.allow_audio_fetch,
                "title": safe_title,
                "native_id": safe_nid,
                "platform": state["platform"],
                "auto_policy": True,
                "policy_revision": str(cfg.consent_revision),
            }
            conn.execute(
                "INSERT INTO action_requests("
                "action_id, action_kind, resource_id, capture_id, source_job_id, "
                "execution_job_id, caller, state, params_json, summary_text"
                ") VALUES (?,?,?,?,?,?, 'auto_policy', 'queued', ?, ?)",
                (
                    action_id,
                    ACTION_TRANSCRIBE,
                    resource_id,
                    capture_id,
                    source_job_id,
                    exec_job_id,
                    json.dumps(params, ensure_ascii=False, separators=(",", ":")),
                    f"已按自动本地转写设置加入队列：《{safe_title}》",
                ),
            )
            conn.execute(
                "INSERT INTO action_grants("
                "grant_id, action_id, grant_type, action_kind, resource_id, capture_id, "
                "source_job_id, destination_mode, endpoint_fingerprint, keep_audio, "
                "allow_audio_fetch, policy_revision, decided_by, state"
                ") VALUES (?,?, 'auto_policy', ?,?,?,?, 'local_only', "
                "?,?,?,?, 'auto_policy', 'active')",
                (
                    grant_id,
                    action_id,
                    ACTION_TRANSCRIBE,
                    resource_id,
                    capture_id,
                    source_job_id,
                    fp,
                    int(cfg.keep_audio),
                    int(cfg.allow_audio_fetch),
                    str(cfg.consent_revision),
                ),
            )
            _append_event(
                conn,
                action_id,
                "auto_queued",
                "auto_policy",
                {
                    "grant_id": grant_id,
                    "execution_job_id": exec_job_id,
                    "revision": cfg.consent_revision,
                },
            )
            conn.commit()
            return {"action_id": action_id, "grant_id": grant_id, "execution_job_id": exec_job_id}
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
