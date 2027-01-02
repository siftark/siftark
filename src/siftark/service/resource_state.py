"""Unified exact-capture resource and video transcription state inspection.

Read-only: never migrates, initializes, downloads, or calls any LLM/ASR model
unless ``probe_provider=True`` is explicitly passed (which only GETs /v1/models
on a loopback endpoint without sending audio).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from siftark.asr.destination import (
    classify_asr_endpoint,
    endpoint_fingerprint,
    probe_local_asr,
)
from siftark.export.public_text import (
    safe_object,
    sanitize_url_for_display,
    sanitize_urls_in_text,
)
from siftark.i18n import current_locale, tr
from siftark.policy.engine import Policy
from siftark.service.video_experience import content_sources

__all__ = [
    "ACTION_TRANSCRIBE",
    "AGENT_CAPABILITY_SUMMARY",
    "VIDEO_PLATFORMS",
    "inspect_resource_state",
    "is_video_resource",
    "sanitize_external_native_id",
    "sanitize_resource_state",
    "sanitize_text_urls",
]

ACTION_TRANSCRIBE = "video.transcription.request"
AGENT_CAPABILITY_SUMMARY: tuple[dict[str, object], ...] = (
    {
        "id": "system.capabilities",
        "domain": "system",
        "title": "查看纸燕能力",
        "description": "列出当前可用能力、权限边界与本机就绪情况。",
        "confirmation": "none",
        "effects": ["read_only"],
    },
    {
        "id": "resources.inspect",
        "domain": "resources",
        "title": "检查收藏与转写状态",
        "description": "精确读取某一版本的正文来源构成、缺失项和转写状态。",
        "confirmation": "none",
        "effects": ["read_only"],
    },
    {
        "id": "video.transcription.status",
        "domain": "video",
        "title": "查看视频转写状态",
        "description": "检查视频是否已有平台字幕、本地转写、部分转写或等待授权。",
        "confirmation": "none",
        "effects": ["read_only"],
    },
    {
        "id": ACTION_TRANSCRIBE,
        "domain": "video",
        "title": "申请本地转写",
        "description": "创建等待人类确认的本地转写请求，不自行授权也不直接开始执行。",
        "confirmation": "trusted_human",
        "effects": ["writes_action_request"],
    },
    {
        "id": "library.search",
        "domain": "resources",
        "title": "检索收藏库",
        "description": "关键词检索本地收藏，返回带出处的短片段。",
        "confirmation": "none",
        "effects": ["read_only"],
    },
    {
        "id": "documents.read",
        "domain": "resources",
        "title": "读取正文片段",
        "description": "按版本分页读取正文块。",
        "confirmation": "none",
        "effects": ["read_only"],
    },
)

VIDEO_PLATFORMS: frozenset[str] = frozenset({"youtube"})
SUBTITLE_ORIGINS: frozenset[str] = frozenset({"manual_subtitle", "ai_subtitle", "subtitle"})


def video_platforms() -> frozenset[str]:
    """Return built-in plus plugin-registered video platform IDs."""
    from siftark.plugins import iter_platform_plugins

    return VIDEO_PLATFORMS | frozenset(p.id for p in iter_platform_plugins() if p.is_video)


def supports_local_asr(platform: str | None) -> bool:
    """Return True if an installed plugin declares automated local ASR audio fetch."""
    if not platform:
        return False
    from siftark.plugins import get_platform_plugin

    plugin = get_platform_plugin(platform)
    return bool(plugin is not None and plugin.supports_local_asr)


def is_video_resource(content_type: str | None, platform: str | None) -> bool:
    """Prefer explicit ``content_type`` so text posts on video platforms stay articles."""
    if content_type == "video":
        return True
    return content_type in (None, "", "unknown") and platform in video_platforms()


def _safe_json_list(raw: object) -> list[str]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return [str(x) for x in data] if isinstance(data, list) else []


def _safe_json_dict(raw: object) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _localized_probe_message(probe: dict[str, Any]) -> str:
    raw = str(probe.get("message") or "")
    if current_locale() != "en-US":
        return raw
    reason = str(probe.get("reason") or "")
    mapped = {
        "endpoint_not_local": (
            "The current transcription endpoint is not a local loopback service and cannot be "
            "used for automatic local transcription."
        ),
        "endpoint_invalid": (
            "The current transcription endpoint is invalid. Please check local service settings."
        ),
        "endpoint_forbidden": (
            "The local transcription endpoint is not in the local service allowlist. "
            "Save the endpoint again or update the policy allowlist."
        ),
        "timeout": (
            "The local transcription service timed out. Make sure the service is running."
        ),
        "unreachable": (
            "Could not connect to the local transcription service. "
            "Make sure the service is running."
        ),
        "redirect_blocked": (
            "The local transcription service returned a redirect, which was refused."
        ),
        "auth_required": (
            "Service is reachable, but requires API key authentication; "
            "transcription has not been tested yet."
        ),
        "model_missing": (
            "The local transcription service is reachable, but no loaded model was detected."
        ),
        "ok": "Service is reachable (audio transcription has not been tested yet).",
    }
    if reason in mapped:
        return mapped[reason]
    if reason.startswith("http_"):
        code = reason.removeprefix("http_")
        return f"The local transcription service returned HTTP status {code}."
    return "Local transcription service status updated."


def _provider_readiness(policy: Policy | None, *, probe_provider: bool) -> dict[str, Any]:
    if policy is None or not getattr(policy, "asr", None) or not policy.asr.endpoint:
        return {
            "status": "unconfigured",
            "endpoint_mode": "invalid",
            "endpoint_fingerprint": "",
            "reachable": False,
            "local_asr_ready": False,
            "model_configured": False,
            "tested_transcription": False,
            "message": tr(
                "尚未配置本地转写服务。",
                "Local transcription service is not configured yet.",
            ),
        }
    endpoint = policy.asr.endpoint
    has_model_attr = hasattr(policy.asr, "model")
    model_configured = (
        bool(str(getattr(policy.asr, "model", "") or "").strip()) if has_model_attr else None
    )
    mode = classify_asr_endpoint(endpoint)
    fp = endpoint_fingerprint(endpoint) if mode != "invalid" else ""
    if probe_provider:
        probe = probe_local_asr(endpoint, policy=policy)
        probe_model_ok = bool(probe.get("model_configured", probe.get("local_asr_ready")))
        ready_local = bool(probe.get("local_asr_ready")) and (
            model_configured is not False and probe_model_ok
        )
        status = (
            "ready_local"
            if mode == "local" and ready_local
            else "model_missing"
            if mode == "local"
            and (model_configured is False or probe.get("reason") == "model_missing")
            else "configured_local_unreachable"
            if mode == "local"
            else "not_local"
            if mode == "remote"
            else "unconfigured"
        )
        msg = (
            tr(
                "尚未检测到可用的本地转写模型，请先在服务中加载模型。",
                "No usable local transcription model detected. Load a model in the service first.",
            )
            if status == "model_missing"
            else _localized_probe_message(probe)
        )
        return {
            **probe,
            "status": status,
            "local_asr_ready": ready_local,
            "model_configured": (
                model_configured if model_configured is False else probe_model_ok
            ),
            "message": msg,
        }
    if mode == "local":
        return {
            "status": "model_missing" if model_configured is False else "configured_local",
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": None,
            "local_asr_ready": False,
            "model_configured": model_configured,
            "tested_transcription": False,
            "message": (
                tr(
                    "尚未配置本地转写模型名称，请先在设置中填写。",
                    "Local transcription model name is not configured. Set it in Settings.",
                )
                if model_configured is False
                else tr(
                    "已配置本机转写地址（未检测连通性）。",
                    "Local transcription endpoint is configured (reachability not checked).",
                )
            ),
        }
    if mode == "remote":
        return {
            "status": "not_local",
            "endpoint_mode": "remote",
            "endpoint_fingerprint": fp,
            "reachable": None,
            "local_asr_ready": False,
            "model_configured": model_configured,
            "tested_transcription": False,
            "message": tr(
                "当前转写地址不是本机回环服务。",
                "The current transcription endpoint is not a local loopback service.",
            ),
        }
    return {
        "status": "unconfigured",
        "endpoint_mode": "invalid",
        "endpoint_fingerprint": "",
        "reachable": False,
        "local_asr_ready": False,
        "model_configured": model_configured,
        "tested_transcription": False,
        "message": tr(
            "本地转写地址无效，请检查配置。",
            "Local transcription endpoint is invalid. Please check settings.",
        ),
    }


def _select_capture_row(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str | None,
) -> sqlite3.Row | None:
    if capture_id is not None:
        return conn.execute(
            "SELECT * FROM captures WHERE resource_id=? AND capture_id=?",
            (resource_id, capture_id),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM captures WHERE resource_id=? "
        "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
        (resource_id,),
    ).fetchone()


def _resolve_resource_row(
    conn: sqlite3.Connection,
    *,
    resource_id: str | None,
    capture_id: str | None,
    native_id: str | None,
) -> sqlite3.Row | None:
    from siftark.catalog.evidence import SOURCE_TITLE_SQL

    if resource_id:
        return conn.execute(
            f"SELECT r.*, ({SOURCE_TITLE_SQL}) AS safe_title "
            "FROM resources r WHERE r.resource_id=?",
            (resource_id,),
        ).fetchone()
    if capture_id:
        return conn.execute(
            f"SELECT r.*, ({SOURCE_TITLE_SQL}) AS safe_title "
            "FROM resources r JOIN captures c ON c.resource_id=r.resource_id "
            "WHERE c.capture_id=?",
            (capture_id,),
        ).fetchone()
    if native_id:
        return conn.execute(
            f"SELECT r.*, ({SOURCE_TITLE_SQL}) AS safe_title "
            "FROM resources r WHERE r.native_id=? ORDER BY r.created_at DESC LIMIT 1",
            (native_id,),
        ).fetchone()
    return None


def _capture_content_facts(conn: sqlite3.Connection, capture_id: str) -> dict[str, Any]:
    sources = content_sources(conn, capture_id)
    artifact_kinds = {
        row["kind"]
        for row in conn.execute(
            "SELECT DISTINCT kind FROM artifacts WHERE capture_id=?", (capture_id,)
        ).fetchall()
    }
    has_transcript_artifact = bool({"transcript_raw", "transcript_readable"} & artifact_kinds)
    has_subtitle = sources.has_subtitle
    has_asr = sources.has_asr
    has_ocr = sources.has_ocr
    return {
        "platform_subtitle": has_subtitle,
        "asr": has_asr,
        "ocr": has_ocr,
        "readable_blocks": sources.total_blocks,
        "dominant": sources.dominant,
        "counts": dict(sources.counts),
        "has_transcript_artifact": has_transcript_artifact,
        "artifact_kinds": sorted(artifact_kinds),
    }


def _active_action_summary(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str,
) -> dict[str, Any] | None:
    if not _table_exists(conn, "action_requests"):
        return None
    row = conn.execute(
        "SELECT * FROM action_requests "
        "WHERE action_kind='video.transcription.request' "
        "AND resource_id=? AND capture_id=? "
        "ORDER BY created_at DESC, action_id DESC LIMIT 1",
        (resource_id, capture_id),
    ).fetchone()
    if row is None:
        return None
    progress_event = None
    if _table_exists(conn, "action_events"):
        ev = conn.execute(
            "SELECT event_type, detail_json, created_at FROM action_events "
            "WHERE action_id=? ORDER BY created_at DESC, event_id DESC LIMIT 1",
            (row["action_id"],),
        ).fetchone()
        if ev is not None:
            progress_event = {
                "event_type": ev["event_type"],
                "detail": _safe_json_dict(ev["detail_json"]),
                "created_at": ev["created_at"],
            }
    return {
        "action_id": row["action_id"],
        "action_kind": row["action_kind"],
        "resource_id": row["resource_id"],
        "capture_id": row["capture_id"],
        "source_job_id": row["source_job_id"],
        "execution_job_id": row["execution_job_id"],
        "caller": row["caller"],
        "state": row["state"],
        "summary_text": row["summary_text"],
        "error_category": row["error_category"],
        "expires_at": row["expires_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "latest_event": progress_event,
    }


def inspect_resource_state(
    conn: sqlite3.Connection,
    library_root: Path | None,
    policy: Policy | None,
    *,
    resource_id: str | None = None,
    capture_id: str | None = None,
    native_id: str | None = None,
    probe_provider: bool = False,
) -> dict[str, Any]:
    """Return exact capture-scoped resource and transcription state facts."""
    del library_root  # Reserved for future disk integrity checks; zero writes here.
    resource = _resolve_resource_row(
        conn, resource_id=resource_id, capture_id=capture_id, native_id=native_id
    )
    if resource is None:
        raise LookupError(tr("资源不存在。", "Resource not found."))
    rid = resource["resource_id"]
    platform = resource["platform"]
    content_type = resource["content_type"]
    is_video = is_video_resource(content_type, platform)

    capture = _select_capture_row(conn, rid, capture_id)
    readiness = _provider_readiness(policy, probe_provider=probe_provider)
    if capture is None:
        return {
            "resource_id": rid,
            "capture_id": None,
            "platform": platform,
            "native_id": resource["native_id"],
            "part_id": resource["part_id"],
            "content_type": content_type,
            "title": resource["safe_title"] or "",
            "author": resource["author"] or "",
            "captured_at": None,
            "submitted_url": None,
            "capture_state": "missing_capture",
            "coverage": "none",
            "coverage_complete": False,
            "missing": ["capture"],
            "content": {
                "platform_subtitle": False,
                "asr": False,
                "ocr": False,
                "readable_blocks": 0,
                "dominant": None,
                "counts": {},
                "has_transcript_artifact": False,
                "artifact_kinds": [],
            },
            "transcription": {
                "state": "not_applicable" if not is_video else "inconsistent",
                "missing": ["capture"],
                "provider_readiness": readiness,
                "other_capture_has_transcript": False,
                "active_action": None,
                "active_job": None,
                "source_job_id": None,
                "can_request_local": False,
                "reason": tr(
                    "尚未保存该视频的采集记录。",
                    "No saved capture exists for this video yet.",
                ),
            },
            "available_actions": [],
        }

    cid = capture["capture_id"]
    missing = _safe_json_list(capture["missing"])
    coverage_mode = capture["coverage_mode"]
    coverage_complete = bool(capture["coverage_complete"])
    content = _capture_content_facts(conn, cid)

    # Jobs tied to this capture (plus fallback to latest capture job on the resource if unlinked).
    jobs_rows = conn.execute(
        "SELECT job_id, kind, state, last_error, capture_id, created_at, updated_at "
        "FROM jobs WHERE resource_id=? ORDER BY created_at DESC, job_id DESC LIMIT 30",
        (rid,),
    ).fetchall()
    capture_jobs = [r for r in jobs_rows if r["capture_id"] == cid]
    unlinked_capture_jobs = [
        r for r in jobs_rows if r["kind"] == "capture" and r["capture_id"] is None
    ]
    source_job = next(
        (r for r in capture_jobs if r["kind"] == "capture"),
        unlinked_capture_jobs[0] if unlinked_capture_jobs else None,
    )
    asr_job = next((r for r in capture_jobs if r["kind"] == "asr"), None)
    active_job = asr_job or source_job
    capture_state = source_job["state"] if source_job is not None else "unknown"

    # Check whether any *other* capture of the same resource already has subtitle or ASR.
    other_has_transcript = False
    for other in conn.execute(
        "SELECT capture_id FROM captures WHERE resource_id=? AND capture_id != ?",
        (rid, cid),
    ).fetchall():
        other_sources = content_sources(conn, other["capture_id"])
        if other_sources.has_subtitle or other_sources.has_asr:
            other_has_transcript = True
            break

    active_action = _active_action_summary(conn, rid, cid)

    # Determine exact transcription state without treating OCR/notes/comments as transcripts.
    has_missing_span = any(
        item.startswith(("asr_missing_span:", "untimestamped_segments:")) for item in missing
    )
    can_request_local = False
    can_asr_platform = supports_local_asr(platform)
    t_reason = ""
    if not is_video:
        t_state = "not_applicable"
        t_reason = tr(
            "这条收藏不是视频，不需要音频转写。",
            "This item is not a video and does not need audio transcription.",
        )
    elif content["platform_subtitle"]:
        t_state = "has_platform_subtitle"
        t_reason = tr("已取得平台字幕。", "Platform subtitles are available.")
    elif active_action and active_action["state"] == "running":
        t_state = "running"
        t_reason = tr("正在本机转写这条视频。", "Transcribing this video locally.")
    elif active_action and active_action["state"] in ("confirmed", "queued"):
        t_state = "queued"
        t_reason = tr(
            "已授权，正在等待本机转写执行。",
            "Authorized and queued for local transcription.",
        )
    elif asr_job is not None and asr_job["state"] in (
        "probing",
        "metadata_saved",
        "content_saved",
        "processing",
    ):
        t_state = "running"
        t_reason = tr("正在本机转写这条视频。", "Transcribing this video locally.")
    elif asr_job is not None and asr_job["state"] == "queued":
        t_state = "queued"
        t_reason = tr(
            "已授权，正在等待本机转写执行。",
            "Authorized and queued for local transcription.",
        )
    elif content["asr"]:
        if not coverage_complete or has_missing_span:
            t_state = "transcribed_partial"
            t_reason = tr(
                "已完成部分本地转写，仍有缺失区间。",
                "Local transcription completed partially; some segments are still missing.",
            )
            can_request_local = can_asr_platform
        else:
            t_state = "transcribed_local"
            t_reason = tr("已完成本地转写。", "Local transcription is complete.")
    elif content["has_transcript_artifact"]:
        t_state = "inconsistent"
        t_reason = tr(
            "检测到转写文件记录，但正文块未同步完成。",
            "Transcript artifact found, but readable text blocks are incomplete.",
        )
    elif (
        asr_job is not None
        and asr_job["state"]
        in (
            "retryable_failure",
            "unavailable",
            "needs_file",
        )
        or active_action
        and active_action["state"] == "failed"
    ):
        t_state = "failed"
        t_reason = tr(
            "上次本地转写未完成，可以重试或检查服务。",
            "The previous local transcription did not finish. Retry or check the local service.",
        )
        can_request_local = can_asr_platform
    elif other_has_transcript:
        t_state = "other_capture_transcribed"
        t_reason = tr(
            "当前版本尚未转写，但同一视频的历史版本已有文字稿。",
            "This snapshot has no transcript yet, though an earlier version of this video does.",
        )
        can_request_local = can_asr_platform
    elif capture_state == "awaiting_deep_read" or (
        can_asr_platform and coverage_mode == "metadata_only"
    ):
        t_state = "awaiting_authorization"
        if coverage_mode == "metadata_only":
            t_reason = tr(
                "目前只保存了基本信息，未取得可用平台字幕，正在等待转写授权。",
                "Only metadata was saved and no platform subtitles were found. "
                "Awaiting transcription authorization.",
            )
        else:
            t_reason = tr(
                "当前仅保存了网页可见内容，尚未取得视频字幕或转写稿。",
                "Only visible page text was saved. No subtitles or transcript yet.",
            )
        can_request_local = can_asr_platform
    elif not can_asr_platform and coverage_mode == "metadata_only":
        t_state = "awaiting_authorization"
        t_reason = tr(
            "目前还没有字幕或转写稿，该平台暂不支持自动下载音频，可导入字幕或媒体文件。",
            "No subtitles or transcript yet. Automatic audio download is not supported for this "
            "platform; import subtitles or a media file instead.",
        )
        can_request_local = False
    else:
        t_state = "awaiting_authorization"
        if content["readable_blocks"] > 0:
            t_reason = tr(
                "当前仅保存了网页可见内容，尚未取得视频字幕或转写稿。",
                "Only visible page text was saved. No subtitles or transcript yet.",
            )
        else:
            t_reason = tr(
                "当前版本尚未取得字幕或转写稿。",
                "No subtitles or transcript are available for this snapshot yet.",
            )
        can_request_local = can_asr_platform

    available_actions: list[str] = []
    if can_request_local and t_state in (
        "awaiting_authorization",
        "failed",
        "other_capture_transcribed",
        "transcribed_partial",
    ):
        available_actions.append("video.transcription.request")
    if active_action and active_action["state"] in ("pending_confirmation", "queued", "running"):
        available_actions.append("actions.cancel")
    if content["readable_blocks"] > 0:
        available_actions.append("documents.read")

    return {
        "resource_id": rid,
        "capture_id": cid,
        "platform": platform,
        "native_id": resource["native_id"],
        "part_id": resource["part_id"],
        "content_type": content_type,
        "title": resource["safe_title"] or "",
        "author": resource["author"] or "",
        "captured_at": capture["captured_at"],
        "submitted_url": capture["submitted_url"],
        "capture_state": capture_state,
        "coverage": coverage_mode,
        "coverage_complete": coverage_complete,
        "missing": missing,
        "content": content,
        "transcription": {
            "state": t_state,
            "missing": missing,
            "provider_readiness": readiness,
            "other_capture_has_transcript": other_has_transcript,
            "active_action": active_action,
            "active_job": (
                {
                    "job_id": active_job["job_id"],
                    "kind": active_job["kind"],
                    "state": active_job["state"],
                    "last_error": active_job["last_error"],
                    "capture_id": active_job["capture_id"],
                }
                if active_job is not None
                else None
            ),
            "source_job_id": source_job["job_id"] if source_job is not None else None,
            "can_request_local": can_request_local,
            "reason": t_reason,
        },
        "available_actions": available_actions,
    }


def sanitize_external_native_id(value: str | None) -> str | None:
    """Strip userinfo, query, and fragment when a resource ``native_id`` is a URL."""
    return sanitize_url_for_display(value)


def sanitize_text_urls(text: str | None, library_root: Path | None = None) -> str:
    """Strip userinfo, query, and fragment from any URLs embedded in text."""
    return sanitize_urls_in_text(text, library_root)


def sanitize_resource_state(raw: dict[str, Any], library_root: Path | None) -> dict[str, Any]:
    """Allowlist and redact resource-state fields for external Agent/MCP/CLI boundaries."""
    tx = raw.get("transcription") or {}
    active_act = tx.get("active_action")
    active_job = tx.get("active_job")
    sanitized = {
        "resource_id": raw.get("resource_id"),
        "capture_id": raw.get("capture_id"),
        "platform": raw.get("platform"),
        "native_id": sanitize_external_native_id(raw.get("native_id")),
        "part_id": raw.get("part_id"),
        "content_type": raw.get("content_type"),
        "title": sanitize_text_urls(raw.get("title") or "", library_root),
        "author": sanitize_text_urls(raw.get("author") or "", library_root),
        "captured_at": raw.get("captured_at"),
        "capture_state": raw.get("capture_state"),
        "coverage": raw.get("coverage"),
        "coverage_complete": bool(raw.get("coverage_complete")),
        "missing": list(raw.get("missing") or ()),
        "content": dict(raw.get("content") or {}),
        "transcription": {
            "state": tx.get("state"),
            "missing": list(tx.get("missing") or ()),
            "provider_readiness": dict(tx.get("provider_readiness") or {}),
            "other_capture_has_transcript": bool(tx.get("other_capture_has_transcript")),
            "active_action": (
                {
                    "action_id": active_act.get("action_id"),
                    "state": active_act.get("state"),
                    "summary_text": sanitize_text_urls(
                        active_act.get("summary_text") or "", library_root
                    ),
                    "error_category": active_act.get("error_category"),
                }
                if isinstance(active_act, dict)
                else None
            ),
            "active_job": (
                {
                    "job_id": active_job.get("job_id"),
                    "kind": active_job.get("kind"),
                    "state": active_job.get("state"),
                    "last_error": active_job.get("last_error"),
                    "capture_id": active_job.get("capture_id"),
                }
                if isinstance(active_job, dict)
                else None
            ),
            "source_job_id": tx.get("source_job_id"),
            "can_request_local": bool(tx.get("can_request_local")),
            "reason": tx.get("reason") or "",
        },
        "available_actions": list(raw.get("available_actions") or ()),
    }
    return safe_object(sanitized, library_root)
