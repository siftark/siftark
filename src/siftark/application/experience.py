"""One honest user-facing result per resource, separate from raw job history.

Read-only projection using the common capture selector. A duplicate, stale job
or optional vision failure cannot turn saved content into a failure or an empty
resource into a success. No schema migration and no media permission mutation.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from siftark.application.brief import point_doc_id, point_position, summary_brief
from siftark.contracts import effective_save_intent
from siftark.contracts.records import (
    BROWSER_PAGE,
    BROWSER_POST,
    BROWSER_SELECTION,
    X_TEXT_NOTICE,
    X_TEXT_ONLY,
    capture_missing_labels,
)
from siftark.i18n import current_locale, tr
from siftark.identity.parsers import x_status_label
from siftark.service.capture_select import (
    SelectedCapture,
    UnknownCapture,
    resolve_artifact_path,
    select_capture,
    select_captures,
)

CAPTURE_CONNECT_SECONDS = 10
LEGACY_BROWSER_ADAPTERS = frozenset({"browser_page", "browser_clip"})
_ACTIVE_TASK_JOB_STATES = (
    "queued",
    "probing",
    "metadata_saved",
    "content_saved",
    "processing",
    "awaiting_deep_read",
    "retryable_failure",
    "unavailable",
)
_RUNNING_TASK_JOB_STATES = frozenset(
    {"queued", "probing", "metadata_saved", "content_saved", "processing"}
)
_FAILED_TASK_JOB_STATES = frozenset({"retryable_failure", "unavailable"})
_STAGE_KINDS = ("capture", "asr", "summarize", "translate", "index")
_TRANSCRIPT_ORIGINS = frozenset({"manual_subtitle", "ai_subtitle", "subtitle", "asr"})
_LOCAL_ASR_CACHE_LOCK = threading.Lock()
_LOCAL_ASR_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}
_LOCAL_ASR_CACHE_TTL_S = 10.0


def invalidate_local_asr_cache() -> None:
    """Clear the cached loopback ASR readiness check after settings or probe updates."""
    with _LOCAL_ASR_CACHE_LOCK:
        _LOCAL_ASR_CACHE.clear()


def cached_local_asr_ready(
    policy: Any,
    *,
    sample: bool = False,
    ttl_s: float = _LOCAL_ASR_CACHE_TTL_S,
) -> bool:
    """Return verified loopback ASR readiness with a short TTL cache to keep views responsive."""
    if sample or policy is None:
        return False
    asr_cfg = getattr(policy, "asr", None)
    endpoint = str(getattr(asr_cfg, "endpoint", "") or "").strip()
    model = (
        str(getattr(asr_cfg, "model", "") or "").strip()
        if asr_cfg is not None and hasattr(asr_cfg, "model")
        else ""
    )
    if not endpoint:
        return False
    from siftark.asr.destination import classify_asr_endpoint, is_local_asr_ready

    if classify_asr_endpoint(endpoint) != "local":
        return False
    key = (endpoint, model)
    now = time.monotonic()
    with _LOCAL_ASR_CACHE_LOCK:
        hit = _LOCAL_ASR_CACHE.get(key)
        if hit is not None and now < hit[0]:
            return hit[1]
    ready = bool(
        is_local_asr_ready(policy, probe_provider=True, timeout_s=0.35).get("ready")
    )
    with _LOCAL_ASR_CACHE_LOCK:
        _LOCAL_ASR_CACHE[key] = (now + max(0.5, ttl_s), ready)
    return ready


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _capture_has_transcript_rows(
    origins: dict[str, int],
    *,
    coverage_mode: str | None,
    has_transcript_artifact: bool,
    has_timecode: bool,
) -> bool:
    if any(origins.get(k, 0) > 0 for k in _TRANSCRIPT_ORIGINS):
        return True
    if origins.get("__null__", 0) > 0 and coverage_mode in (
        "platform_subtitle",
        "local_transcript",
    ):
        return has_transcript_artifact or has_timecode
    return False


def _job_is_superseded(
    job: dict[str, Any],
    *,
    selected_cid: str | None,
    selected_captured_at: str | None,
    selected_adapter: str | None,
    selected_coverage: str | None,
    has_transcript: bool,
) -> bool:
    state = job["state"]
    if state in _RUNNING_TASK_JOB_STATES:
        return False
    if state not in (
        "awaiting_deep_read",
        "retryable_failure",
        "unavailable",
        "needs_login",
        "needs_client",
        "needs_file",
    ):
        return False
    kind = job["kind"]
    jcid = job.get("capture_id")
    if kind == "capture":
        if state == "awaiting_deep_read" and has_transcript:
            return True
        return bool(
            selected_cid
            and selected_captured_at
            and jcid != selected_cid
            and (selected_adapter or "") not in LEGACY_BROWSER_ADAPTERS
            and (selected_coverage or "") != "metadata_only"
            and str(selected_captured_at) > str(job.get("created_at") or "")
        )
    return jcid is not None and selected_cid is not None and jcid != selected_cid


def _parse_event_chunks(detail_json: str | None) -> tuple[int, int]:
    if not detail_json:
        return 0, 0
    try:
        parsed = json.loads(detail_json)
    except ValueError:
        return 0, 0
    if not isinstance(parsed, dict):
        return 0, 0
    seg = parsed.get("segment")
    tot = parsed.get("total_segments")
    if (
        isinstance(seg, int)
        and not isinstance(seg, bool)
        and isinstance(tot, int)
        and not isinstance(tot, bool)
        and tot > 0
    ):
        return max(0, min(seg, tot)), tot
    return 0, 0


def _capture_progress_fraction(state: str) -> float | None:
    return {
        "probing": 0.2,
        "metadata_saved": 0.45,
        "content_saved": 0.7,
        "processing": 0.85,
    }.get(state)


def _format_chunk_progress(done: int, total: int) -> tuple[str, float | None]:
    if total > 0:
        ratio = round(max(0.05, min(0.99, done / total)), 3)
        return tr(f"转写中 {done}/{total}", f"Transcribing {done}/{total}"), ratio
    return tr("转写中", "Transcribing"), None


def batch_stage_progress(
    conn: sqlite3.Connection,
    service: Any,
    resource_ids: list[str],
    *,
    selections: dict[str, SelectedCapture] | None = None,
    local_ready: bool = False,
    worker_running: bool = False,
    paused: bool = False,
    sample: bool = False,
) -> dict[str, dict[str, Any]]:
    """Batch pure-SQL stage progress projection for a list of resources (zero file reads)."""
    if not resource_ids:
        return {}
    from siftark.service.resource_state import is_video_resource, supports_local_asr

    ids_json = json.dumps(list(dict.fromkeys(resource_ids)))
    resources = {
        row["resource_id"]: dict(row)
        for row in conn.execute(
            "SELECT r.resource_id, r.platform, r.content_type, r.save_intent "
            "FROM resources r WHERE r.resource_id IN (SELECT value FROM json_each(?))",
            (ids_json,),
        ).fetchall()
    }
    if not resources:
        return {}

    # Resolve latest/selected capture per resource without touching disk.
    caps_by_rid: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT capture_id, resource_id, adapter, coverage_mode, captured_at, missing "
        "FROM captures WHERE resource_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY captured_at DESC, capture_id DESC",
        (ids_json,),
    ).fetchall():
        caps_by_rid.setdefault(row["resource_id"], []).append(row)

    selected_cap_by_rid: dict[str, sqlite3.Row | None] = {}
    for rid in resources:
        explicit = selections.get(rid) if selections is not None else None
        rows = caps_by_rid.get(rid, [])
        if explicit is not None:
            match = next((c for c in rows if c["capture_id"] == explicit.capture_id), None)
            selected_cap_by_rid[rid] = match
        elif rows:
            # Mirror capture ranking cheaply using DB metadata when caller has no selection map.
            r = resources[rid]
            if is_video_resource(r["content_type"], r["platform"]):
                # Pre-check transcript evidence cheaply across candidate captures later via
                # the batched query below; keep metadata ranking here as a fallback tie-breaker.
                def _cap_rank(c: sqlite3.Row) -> int:
                    ad = c["adapter"] or ""
                    cm = c["coverage_mode"] or ""
                    if ad not in LEGACY_BROWSER_ADAPTERS and cm in (
                        "platform_subtitle",
                        "local_transcript",
                        "full_text",
                    ):
                        return 0
                    if cm in ("platform_subtitle", "local_transcript"):
                        return 1
                    if ad not in LEGACY_BROWSER_ADAPTERS and cm == "metadata_only":
                        return 2
                    if ad in LEGACY_BROWSER_ADAPTERS and cm != "metadata_only":
                        return 3
                    return 4

                selected_cap_by_rid[rid] = min(rows, key=_cap_rank)
            else:
                non_meta = next((c for c in rows if c["coverage_mode"] != "metadata_only"), None)
                selected_cap_by_rid[rid] = non_meta or rows[0]
        else:
            selected_cap_by_rid[rid] = None

    cids = list(
        dict.fromkeys(
            c["capture_id"] for c in selected_cap_by_rid.values() if c is not None
        )
    )
    cids_json = json.dumps(cids) if cids else "[]"

    origins_by_cid: dict[str, dict[str, int]] = {}
    timecode_cids: set[str] = set()
    transcript_art_cids: set[str] = set()
    summary_cids: set[str] = set()
    if cids:
        for row in conn.execute(
            "SELECT capture_id, coalesce(origin, '__null__') AS org, "
            "COUNT(*) AS n, MAX(start_ms IS NOT NULL) AS has_tc "
            "FROM documents WHERE capture_id IN (SELECT value FROM json_each(?)) "
            "AND (derivation_id IS NULL OR derivation_id IN ("
            "  SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1)) "
            "GROUP BY capture_id, org",
            (cids_json,),
        ).fetchall():
            cid_key = row["capture_id"]
            origins_by_cid.setdefault(cid_key, {})[row["org"]] = int(row["n"])
            if row["has_tc"]:
                timecode_cids.add(cid_key)
        for row in conn.execute(
            "SELECT DISTINCT capture_id, kind FROM artifacts "
            "WHERE capture_id IN (SELECT value FROM json_each(?)) "
            "AND kind IN ('subtitle_raw','transcript_raw','transcript_readable','summary')",
            (cids_json,),
        ).fetchall():
            if row["kind"] == "summary":
                summary_cids.add(row["capture_id"])
            else:
                transcript_art_cids.add(row["capture_id"])

    # Latest non-duplicate job per (resource_id, kind).
    jobs_by_rid_kind: dict[str, dict[str, dict[str, Any]]] = {}
    bg_capture_job_ids: set[str] = set()
    if not sample:
        kind_marks = ",".join("?" for _ in _STAGE_KINDS)
        for row in conn.execute(
            f"SELECT job_id, resource_id, capture_id, kind, state, last_error, "
            f"created_at, updated_at, owner, lease_expires_at FROM jobs "
            f"WHERE resource_id IN (SELECT value FROM json_each(?)) "
            f"AND kind IN ({kind_marks}) "
            f"AND NOT (state='completed' AND coalesce(last_error,'')='duplicate') "
            f"ORDER BY created_at DESC, job_id DESC",
            (ids_json, *_STAGE_KINDS),
        ).fetchall():
            rid = row["resource_id"]
            kind = row["kind"]
            per_rid = jobs_by_rid_kind.setdefault(rid, {})
            sel_cap = selected_cap_by_rid.get(rid)
            sel_cid = sel_cap["capture_id"] if sel_cap is not None else None
            # For non-capture stages, prefer jobs bound to the selected capture or unlinked newer.
            if kind in per_rid:
                continue
            if (
                kind != "capture"
                and row["capture_id"] is not None
                and sel_cid is not None
                and row["capture_id"] != sel_cid
                and row["state"] not in _RUNNING_TASK_JOB_STATES
            ):
                continue
            per_rid[kind] = dict(row)
        bg_rows = conn.execute(
            "SELECT substr(key, 16) AS job_id FROM catalog_meta "
            "WHERE key LIKE 'bg_capture_job:%'"
        ).fetchall()
        bg_capture_job_ids = {str(r["job_id"]) for r in bg_rows}

    actions_by_rid: dict[str, dict[str, Any]] = {}
    chunks_by_aid: dict[str, tuple[int, int]] = {}
    if not sample and _table_exists(conn, "action_requests"):
        act_rows = conn.execute(
            "SELECT a.action_id, a.action_kind, a.resource_id, a.capture_id, a.state, "
            "a.error_category, a.updated_at FROM action_requests a "
            "WHERE a.resource_id IN (SELECT value FROM json_each(?)) "
            "AND a.state IN ('pending_confirmation','confirmed','queued','running','failed') "
            "AND NOT (a.state='failed' AND EXISTS ("
            "  SELECT 1 FROM action_requests ok "
            "  WHERE ok.resource_id=a.resource_id "
            "    AND coalesce(ok.capture_id,'')=coalesce(a.capture_id,'') "
            "    AND ok.state IN ('completed','partial') "
            "    AND ok.updated_at >= a.updated_at"
            ")) "
            "ORDER BY CASE a.state "
            "  WHEN 'running' THEN 0 WHEN 'queued' THEN 1 WHEN 'confirmed' THEN 2 "
            "  WHEN 'pending_confirmation' THEN 3 ELSE 4 END, a.updated_at DESC, a.action_id DESC",
            (ids_json,),
        ).fetchall()
        for row in act_rows:
            rid = row["resource_id"]
            if not rid or rid in actions_by_rid:
                continue
            sel_cap = selected_cap_by_rid.get(rid)
            sel_cid = sel_cap["capture_id"] if sel_cap is not None else None
            if row["capture_id"] and sel_cid and row["capture_id"] != sel_cid:
                continue
            actions_by_rid[rid] = dict(row)
        if actions_by_rid and _table_exists(conn, "action_events"):
            aids_json = json.dumps([a["action_id"] for a in actions_by_rid.values()])
            for ev in conn.execute(
                "SELECT action_id, detail_json FROM ("
                "  SELECT action_id, detail_json, ROW_NUMBER() OVER ("
                "    PARTITION BY action_id ORDER BY created_at DESC, event_id DESC"
                "  ) AS rn FROM action_events "
                "  WHERE action_id IN (SELECT value FROM json_each(?))"
                ") WHERE rn=1",
                (aids_json,),
            ).fetchall():
                chunks_by_aid[ev["action_id"]] = _parse_event_chunks(ev["detail_json"])

    ai_wait = None if sample else ai_wait_reason(service)
    out: dict[str, dict[str, Any]] = {}

    for rid in resource_ids:
        r = resources.get(rid)
        if r is None:
            continue
        sel_cap = selected_cap_by_rid.get(rid)
        cid = sel_cap["capture_id"] if sel_cap is not None else None
        cap_adapter = (sel_cap["adapter"] or "") if sel_cap is not None else ""
        cap_coverage = (sel_cap["coverage_mode"] or "") if sel_cap is not None else ""
        cap_at = sel_cap["captured_at"] if sel_cap is not None else None
        is_video = is_video_resource(r["content_type"], r["platform"])
        can_asr = supports_local_asr(r["platform"])
        intent = effective_save_intent(r.get("save_intent"), r.get("content_type"))
        total_steps = 4 if is_video else 3

        origins = origins_by_cid.get(cid, {}) if cid else {}
        has_transcript = (
            _capture_has_transcript_rows(
                origins,
                coverage_mode=cap_coverage,
                has_transcript_artifact=bool(cid and cid in transcript_art_cids),
                has_timecode=bool(cid and cid in timecode_cids),
            )
            if is_video and cid
            else False
        )
        needs_reparse = bool(
            is_video and cid and cap_adapter in LEGACY_BROWSER_ADAPTERS and not has_transcript
        )

        if sample or intent in ("site_entry", "file_register"):
            out[rid] = {
                "status": "ready",
                "label": "",
                "step": total_steps,
                "total": total_steps,
                "progress": None,
                "detail": "",
                "action_kind": "",
                "retry_stage": "",
                "capture_id": cid,
                "chunk_done": 0,
                "chunk_total": 0,
                "is_active": False,
                "is_completed": True,
                "needs_reparse": False,
                "has_transcript": has_transcript,
            }
            continue

        per_kind = jobs_by_rid_kind.get(rid, {})
        active_action = actions_by_rid.get(rid)
        chunk_done, chunk_total = (
            chunks_by_aid.get(active_action["action_id"], (0, 0))
            if active_action is not None
            else (0, 0)
        )

        def _live_job(
            kind: str,
            _per_kind: dict[str, dict[str, Any]] = per_kind,
            _cid: str | None = cid,
            _cap_at: str | None = cap_at,
            _cap_adapter: str = cap_adapter,
            _cap_coverage: str = cap_coverage,
            _has_transcript: bool = has_transcript,
        ) -> dict[str, Any] | None:
            j = _per_kind.get(kind)
            if j is None:
                return None
            if _job_is_superseded(
                j,
                selected_cid=_cid,
                selected_captured_at=_cap_at,
                selected_adapter=_cap_adapter,
                selected_coverage=_cap_coverage,
                has_transcript=_has_transcript,
            ):
                return None
            return j

        cap_job = _live_job("capture")
        asr_job = _live_job("asr")
        sum_job = _live_job("summarize")
        tr_job = _live_job("translate")
        idx_job = _live_job("index")

        def _make(
            status: str,
            label: str,
            step: int,
            progress: float | None,
            detail: str,
            action_kind: str = "",
            *,
            retry_stage: str = "",
            total: int = total_steps,
            is_active: bool = True,
            _cid: str | None = cid,
            _chunk_done: int = chunk_done,
            _chunk_total: int = chunk_total,
            _needs_reparse: bool = needs_reparse,
            _has_transcript: bool = has_transcript,
        ) -> dict[str, Any]:
            return {
                "status": status,
                "label": label,
                "step": step,
                "total": total,
                "progress": progress,
                "detail": detail,
                "action_kind": action_kind,
                "retry_stage": retry_stage,
                "capture_id": _cid,
                "chunk_done": _chunk_done,
                "chunk_total": _chunk_total,
                "is_active": is_active,
                "is_completed": not is_active,
                "needs_reparse": _needs_reparse,
                "has_transcript": _has_transcript,
            }

        # 1. Capture actively running/queued
        if cap_job and cap_job["state"] in _RUNNING_TASK_JOB_STATES:
            st = cap_job["state"]
            is_bg = cap_job["job_id"] in bg_capture_job_ids
            if st == "queued":
                try:
                    age = (
                        datetime.now(UTC)
                        - datetime.fromisoformat(cap_job["updated_at"].replace("Z", "+00:00"))
                    ).total_seconds()
                except (ValueError, TypeError, KeyError):
                    age = CAPTURE_CONNECT_SECONDS
                if is_bg or _live_lease(cap_job) or age < CAPTURE_CONNECT_SECONDS:
                    out[rid] = _make(
                        "working",
                        tr("解析中", "Fetching")
                        if not is_bg
                        else tr("解析排队中", "Queued to Fetch"),
                        1,
                        None,
                        tr(
                            "正在后台队列等待解析视频信息。",
                            "Queued in the background to fetch video info.",
                        )
                        if is_bg
                        else tr("正在开始获取内容。", "Starting to fetch content."),
                    )
                else:
                    out[rid] = _make(
                        "waiting",
                        tr("待获取", "Pending Fetch"),
                        1,
                        None,
                        tr(
                            "链接已保存，尚未开始获取正文。",
                            "Link saved; content has not been fetched yet.",
                        ),
                        "retry_stage",
                        retry_stage="capture",
                    )
            else:
                out[rid] = _make(
                    "working",
                    tr("解析中", "Fetching"),
                    1,
                    _capture_progress_fraction(st),
                    tr("正在从来源读取并保存内容。", "Reading and saving content from the source."),
                )
            continue

        # 2. ASR actively running/queued (job or action)
        if (active_action and active_action["state"] == "running") or (
            asr_job and asr_job["state"] in ("probing", "metadata_saved", "content_saved", "processing")  # noqa: E501
        ):
            lbl, pct = _format_chunk_progress(chunk_done, chunk_total)
            detail = (
                tr(
                    f"正在本机转写（第 {chunk_done}/{chunk_total} 段）。",
                    f"Transcribing locally (segment {chunk_done}/{chunk_total}).",
                )
                if chunk_total > 0
                else tr(
                    "正在本机转写音频，完成后会自动更新文字稿。",
                    "Transcribing audio locally. The transcript will update automatically.",
                )
            )
            out[rid] = _make("working", lbl, 2, pct, detail)
            continue

        if (active_action and active_action["state"] in ("confirmed", "queued")) or (
            asr_job and asr_job["state"] == "queued"
        ):
            out[rid] = _make(
                "working",
                tr("待转写", "Queued for ASR"),
                2,
                None,
                tr("已加入本地转写队列，等待执行。", "Queued for local transcription."),
            )
            continue

        if active_action and active_action["state"] == "pending_confirmation":
            out[rid] = _make(
                "waiting",
                tr("待确认", "Needs Approval"),
                2,
                None,
                tr(
                    "本地转写请求等待你确认。",
                    "Local transcription request is awaiting your approval.",
                ),
                "confirm",
            )
            continue

        # 3. Capture failures / waiting gates
        if cap_job and cap_job["state"] in _FAILED_TASK_JOB_STATES:
            out[rid] = _make(
                "failed",
                tr("失败", "Failed"),
                1,
                None,
                tr(
                    "本次获取未完成，可以重试或重新解析。",
                    "Capture did not finish. You can retry or re-fetch.",
                ),
                "reparse_video" if is_video else "retry_stage",
                retry_stage="" if is_video else "capture",
            )
            continue

        if cap_job and cap_job["state"] == "needs_login":
            out[rid] = _make(
                "waiting",
                tr("需登录", "Login Required"),
                1,
                None,
                tr(
                    "请在原网页登录后导入文件。",
                    "Sign in on the original page, then import the saved file.",
                ),
            )
            continue

        if cap_job and cap_job["state"] in ("needs_client", "needs_file"):
            out[rid] = _make(
                "waiting",
                tr("待导入", "Needs Import"),
                1,
                None,
                tr(
                    "需要从客户端或本地文件导入内容。",
                    "Import content from the browser extension or a local file.",
                ),
            )
            continue

        # 4. ASR failure (suppressed once the selected capture has verified transcript rows)
        if not has_transcript and (
            (asr_job and asr_job["state"] in (*_FAILED_TASK_JOB_STATES, "needs_file"))
            or (active_action and active_action["state"] == "failed")
        ):
            if can_asr and local_ready:
                asr_action = "start_local_transcription"
                asr_detail = tr(
                    "上次本地转写失败，可以重试本地转写。",
                    "The previous local transcription failed. You can retry it.",
                )
            elif can_asr:
                asr_action = "configure"
                asr_detail = tr(
                    "上次本地转写失败，请先检查本机转写服务设置。",
                    "The previous local transcription failed. Check local ASR settings first.",
                )
            else:
                asr_action = "configure"
                asr_detail = tr(
                    "上次转写失败，当前平台暂不支持自动本地转写，请导入字幕或媒体文件。",
                    "Previous transcription failed. Automatic local ASR is unsupported for this "
                    "platform; import subtitles or a media file.",
                )
            out[rid] = _make("failed", tr("失败", "Failed"), 2, None, asr_detail, asr_action)
            continue

        # 5. Legacy video clip needing standard reparse
        if needs_reparse:
            out[rid] = _make(
                "waiting",
                tr("待重新解析", "Needs Re-fetch"),
                1,
                None,
                tr(
                    "当前仅保存了网页可见文字，建议重新解析为标准视频。",
                    "Only visible page text was saved. Re-fetch as a standard video capture.",
                ),
                "reparse_video",
            )
            continue

        # 6. Video awaiting transcription / subtitle
        if is_video and not has_transcript and (
            (cap_job and cap_job["state"] == "awaiting_deep_read") or cid is not None
        ):
            act_kind = (
                "start_local_transcription"
                if (can_asr and local_ready)
                else ("confirm" if can_asr else "")
            )
            out[rid] = _make(
                "waiting",
                tr("待转写", "Needs Transcript"),
                2,
                None,
                tr(
                    "尚未取得字幕或转写稿，可开始本地转写或导入字幕。",
                    "No subtitles or transcript yet. Start local transcription "
                    "or import subtitles.",
                )
                if can_asr
                else tr(
                    "尚未取得字幕或转写稿，可导入字幕或本地媒体文件。",
                    "No subtitles or transcript yet. Import subtitles or a local media file.",
                ),
                act_kind,
            )
            continue

        # 7. Downstream stages: summarize, translate, index
        sum_step = 3 if is_video else 2
        if sum_job and sum_job["state"] != "completed":
            st = sum_job["state"]
            if st == "queued":
                if ai_wait:
                    out[rid] = _make(
                        "waiting", tr("待配置 AI", "Needs AI Setup"), sum_step, None, ai_wait[1]
                    )
                elif _live_lease(sum_job):
                    out[rid] = _make(
                        "working",
                        tr("摘要中", "Summarizing"),
                        sum_step,
                        None,
                        tr("正在提炼要点。", "Generating key takeaways."),
                    )
                elif paused:
                    out[rid] = _make(
                        "waiting",
                        tr("已暂停", "Paused"),
                        sum_step,
                        None,
                        tr("备份期间暂停整理。", "Processing paused during backup."),
                    )
                elif worker_running:
                    out[rid] = _make(
                        "waiting",
                        tr("摘要排队", "Summary Queued"),
                        sum_step,
                        None,
                        tr("等待自动生成要点。", "Waiting to generate summary automatically."),
                    )
                else:
                    out[rid] = _make(
                        "waiting",
                        tr("待摘要", "Pending Summary"),
                        sum_step,
                        None,
                        tr("自动整理尚未启动。", "Automatic processing has not started yet."),
                        "retry_stage",
                        retry_stage="summarize",
                    )
                continue
            if st in _RUNNING_TASK_JOB_STATES:
                out[rid] = _make(
                    "working",
                    tr("摘要中", "Summarizing"),
                    sum_step,
                    None,
                    tr("正在提炼要点。", "Generating key takeaways."),
                )
                continue
            if st in _FAILED_TASK_JOB_STATES:
                out[rid] = _make(
                    "failed",
                    tr("失败", "Failed"),
                    sum_step,
                    None,
                    tr("摘要未生成成功，可以重试。", "Summary generation failed. You can retry."),
                    "retry_stage",
                    retry_stage="summarize",
                )
                continue

        if tr_job and tr_job["state"] != "completed":
            st = tr_job["state"]
            if st in _RUNNING_TASK_JOB_STATES:
                out[rid] = _make(
                    "working",
                    tr("翻译中", "Translating"),
                    total_steps,
                    None,
                    tr("正在生成中文译文。", "Generating reading translation."),
                )
                continue
            if st in _FAILED_TASK_JOB_STATES:
                out[rid] = _make(
                    "failed",
                    tr("失败", "Failed"),
                    total_steps,
                    None,
                    tr("翻译未完成，可以重试。", "Translation did not finish. You can retry."),
                    "retry_stage",
                    retry_stage="translate",
                )
                continue

        if idx_job and idx_job["state"] != "completed":
            st = idx_job["state"]
            if st in _RUNNING_TASK_JOB_STATES:
                out[rid] = _make(
                    "working",
                    tr("索引中", "Indexing"),
                    total_steps,
                    None,
                    tr("正在更新检索索引。", "Updating search index."),
                )
                continue
            if st in _FAILED_TASK_JOB_STATES:
                out[rid] = _make(
                    "failed",
                    tr("失败", "Failed"),
                    total_steps,
                    None,
                    tr(
                        "检索索引更新失败，可以重试。",
                        "Search indexing failed. You can retry.",
                    ),
                    "retry_stage",
                    retry_stage="index",
                )
                continue

        # 8. Settled / ready
        out[rid] = _make(
            "ready",
            "",
            total_steps,
            None,
            tr("已完成整理。", "Processing complete.")
            if (cid and cid in summary_cids)
            else tr("已可阅读。", "Ready to read."),
            "",
            is_active=False,
        )
    return out


def count_active_tasks(conn: sqlite3.Connection, *, sample: bool = False) -> int:
    """Count deduped active resources across live/failed latest jobs and pending actions."""
    if sample:
        return 0
    from siftark.catalog.visibility import visible_where

    vis = visible_where("r")
    state_marks = ",".join("?" for _ in _ACTIVE_TASK_JOB_STATES)
    rows = conn.execute(
        f"""WITH latest_jobs AS (
              SELECT j.job_id, j.resource_id, j.capture_id, j.kind, j.state, j.created_at,
                     ROW_NUMBER() OVER (
                       PARTITION BY j.resource_id, j.kind
                       ORDER BY j.created_at DESC, j.job_id DESC
                     ) AS rn
              FROM jobs j
              JOIN resources r ON r.resource_id = j.resource_id
              LEFT JOIN resource_user_state s ON s.resource_id = r.resource_id
              WHERE s.removed_at IS NULL AND {vis}
                AND NOT (j.state='completed' AND coalesce(j.last_error,'')='duplicate')
            )
            SELECT lj.resource_id, lj.capture_id, lj.kind, lj.state, lj.created_at,
                   lc.capture_id AS latest_cid, lc.captured_at AS latest_at,
                   lc.adapter AS latest_adapter, lc.coverage_mode AS latest_coverage
            FROM latest_jobs lj
            LEFT JOIN captures lc ON lc.capture_id = (
              SELECT c2.capture_id FROM captures c2
              WHERE c2.resource_id = lj.resource_id
              ORDER BY c2.captured_at DESC, c2.capture_id DESC LIMIT 1
            )
            WHERE lj.rn = 1 AND lj.state IN ({state_marks})""",
        _ACTIVE_TASK_JOB_STATES,
    ).fetchall()

    active_ids: set[str] = set()
    awaiting_cids: list[str] = []
    awaiting_rows: list[sqlite3.Row] = []
    for row in rows:
        state = row["state"]
        if state in _RUNNING_TASK_JOB_STATES:
            active_ids.add(row["resource_id"])
            continue
        if state == "awaiting_deep_read" and row["latest_cid"]:
            awaiting_cids.append(row["latest_cid"])
            awaiting_rows.append(row)
            continue
        # retryable_failure / unavailable: skip historical superseded failures
        if row["kind"] == "capture":
            if (
                row["latest_cid"]
                and row["latest_at"]
                and row["capture_id"] != row["latest_cid"]
                and (row["latest_adapter"] or "") not in LEGACY_BROWSER_ADAPTERS
                and (row["latest_coverage"] or "") != "metadata_only"
                and str(row["latest_at"]) > str(row["created_at"] or "")
            ):
                continue
        elif row["capture_id"] is not None and row["latest_cid"] and row["capture_id"] != row["latest_cid"]:  # noqa: E501
            continue
        active_ids.add(row["resource_id"])

    if awaiting_rows:
        has_tx_cids: set[str] = set()
        if awaiting_cids:
            unique_cids = list(dict.fromkeys(awaiting_cids))
            cids_json = json.dumps(unique_cids)
            origins_by_cid: dict[str, dict[str, int]] = {}
            tc_cids: set[str] = set()
            for r in conn.execute(
                "SELECT capture_id, coalesce(origin, '__null__') AS org, "
                "COUNT(*) AS n, MAX(start_ms IS NOT NULL) AS has_tc "
                "FROM documents WHERE capture_id IN (SELECT value FROM json_each(?)) "
                "AND (derivation_id IS NULL OR derivation_id IN ("
                "  SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1)) "  # noqa: E501
                "GROUP BY capture_id, org",
                (cids_json,),
            ).fetchall():
                cid_key = r["capture_id"]
                origins_by_cid.setdefault(cid_key, {})[r["org"]] = int(r["n"])
                if r["has_tc"]:
                    tc_cids.add(cid_key)
            art_cids = {
                r["capture_id"]
                for r in conn.execute(
                    "SELECT DISTINCT capture_id FROM artifacts "
                    "WHERE capture_id IN (SELECT value FROM json_each(?)) "
                    "AND kind IN ('subtitle_raw','transcript_raw','transcript_readable')",
                    (cids_json,),
                ).fetchall()
            }
            for row in awaiting_rows:
                lcid = row["latest_cid"]
                if lcid and _capture_has_transcript_rows(
                    origins_by_cid.get(lcid, {}),
                    coverage_mode=row["latest_coverage"],
                    has_transcript_artifact=(lcid in art_cids),
                    has_timecode=(lcid in tc_cids),
                ):
                    has_tx_cids.add(lcid)
        for row in awaiting_rows:
            if row["latest_cid"] not in has_tx_cids:
                active_ids.add(row["resource_id"])

    if _table_exists(conn, "action_requests"):
        for arow in conn.execute(
            "SELECT a.action_id, a.resource_id, a.capture_id, ("
            "  SELECT c2.capture_id FROM captures c2 WHERE c2.resource_id = a.resource_id "
            "  ORDER BY c2.captured_at DESC, c2.capture_id DESC LIMIT 1"
            ") AS latest_cid "
            "FROM action_requests a "
            "LEFT JOIN resource_user_state s ON s.resource_id = a.resource_id "
            "WHERE a.state IN ('pending_confirmation','queued','running') "
            "AND (a.resource_id IS NULL OR s.removed_at IS NULL)"
        ).fetchall():
            if (
                arow["capture_id"]
                and arow["latest_cid"]
                and arow["capture_id"] != arow["latest_cid"]
            ):
                continue
            rid = arow["resource_id"]
            active_ids.add(str(rid) if rid else f"action:{arow['action_id']}")

    return len(active_ids)


def ai_wait_reason(service: Any) -> tuple[str, str] | None:
    llm = service.policy.llm
    if llm is None:
        return "needs_ai", tr(
            "正文已保存。设置 AI 后，会自动生成摘要。",
            "Content saved. Configure AI to generate summaries automatically.",
        )
    from siftark.policy.chat import valid_model_id
    from siftark.policy.secrets import secret_is_available
    from siftark.summarize.llm import is_local_loopback_llm

    is_local = is_local_loopback_llm(service.policy)
    key_ok = (is_local and not llm.key_ref) or secret_is_available(llm.key_ref)
    if not valid_model_id(llm.model) or not key_ok:
        return "needs_ai", tr(
            "正文已保存。请先完善 AI 设置，摘要会自动继续。",
            "Content saved. Complete AI settings and summaries will resume automatically.",
        )
    if not is_local and not service.policy.permissions_default.cloud_processing:
        return "needs_ai", tr(
            "正文已保存。请在 AI 设置中允许云端处理，摘要会自动继续。",
            "Content saved. Enable cloud processing in AI settings for summaries to continue.",
        )
    return None


def _localized_summary_failure_guide(category: object) -> str | None:
    if current_locale() != "en-US":
        from siftark.agent.failures import summary_failure_guide

        return summary_failure_guide(category)
    cat = str(category or "")
    if cat == "citation_failed":
        return (
            "Summary did not pass source citation checks and was not published. "
            "You can try again."
        )
    guides = {
        "context_limit": (
            "The article and prompt exceeded the input context limit. Check context limits "
            "in AI Settings and try again."
        ),
        "input_limit": (
            "The article and prompt exceeded the input limit. Check AI Settings and try again."
        ),
        "input_budget": (
            "Input exceeded the configured budget. Check AI Settings and try again."
        ),
        "output_truncated": (
            "Summary generation or verification was truncated. Increase the output limit "
            "in AI Settings and try again."
        ),
        "budget_exceeded": (
            "This summary run reached the call limit. Adjust limits in AI Settings and try again."
        ),
        "tool_budget": (
            "Reading steps reached the configured limit. Adjust tool limits in AI Settings."
        ),
        "evidence_unverified": (
            "Some claims could not be verified against the source, so the summary was not "
            "published. Read the original or try again."
        ),
        "key_invalid": "API key is invalid or unauthorized for this model. Check AI Settings.",
        "key_missing": "API key is missing. Bind a valid key in AI Settings.",
        "model_unavailable": "Model or endpoint is unavailable. Check AI Settings.",
        "timeout": "AI request timed out. Please try again later.",
        "rate_limited": "AI provider rate-limited this request. Please try again later.",
        "permission_denied": "Cloud processing is not enabled. Check AI Settings.",
    }
    return guides.get(cat)


def _live_lease(job: dict[str, Any]) -> bool:
    if not job.get("owner") or not job.get("lease_expires_at"):
        return False
    try:
        return datetime.fromisoformat(
            job["lease_expires_at"].replace("Z", "+00:00")
        ) > datetime.now(UTC)
    except (ValueError, TypeError):
        return False


def _capture_status(result: dict[str, Any], latest: dict[str, Any], platform: str) -> None:
    from siftark.plugins import get_platform_plugin

    plugin = get_platform_plugin(platform)
    state = latest["state"]
    if state == "needs_login":
        result.update(
            status="needs_login",
            label=tr("需要登录", "Login Required"),
            message=tr(
                "请在原网页完成登录，再导入已保存的 HTML 或 Markdown 文件，即可继续整理。",
                "Sign in on the original page, then import the saved HTML or Markdown file "
                "to continue.",
            ),
            action="import",
            action_label=tr("导入 HTML / Markdown 文件", "Import HTML / Markdown"),
            tone="amber",
        )
    elif state == "awaiting_deep_read":
        result.update(
            status="needs_asr",
            label=tr("等待你的决定", "Awaiting Approval"),
            message=tr(
                "没有取得可用字幕。允许这条视频转写后，才能整理内容；也可以导入字幕或文字。",
                "No subtitles were found. Authorize local transcription to process this video, "
                "or import subtitles or text.",
            ),
            action="approve",
            action_label=tr("选择转写方式", "Choose Transcription"),
            tone="amber",
        )
    elif state in ("processing", "probing", "metadata_saved", "content_saved"):
        result.update(
            status="working",
            label=tr("正在获取内容", "Fetching Content"),
            message=tr(
                "正在从来源读取内容。完成后会自动更新结果。",
                "Reading content from the source. Results will update automatically.",
            ),
            tone="blue",
        )
    elif state == "queued":
        try:
            age = (
                datetime.now(UTC)
                - datetime.fromisoformat(latest["updated_at"].replace("Z", "+00:00"))
            ).total_seconds()
        except (ValueError, TypeError, KeyError):
            age = CAPTURE_CONNECT_SECONDS
        if _live_lease(latest) or age < CAPTURE_CONNECT_SECONDS:
            result.update(
                status="working",
                label=tr("正在连接来源", "Connecting"),
                message=tr(
                    "正在开始获取内容，结果会自动更新。",
                    "Starting to fetch content. Results will update automatically.",
                ),
                tone="blue",
            )
            return
        result.update(
            status="needs_retry",
            label=tr("尚未开始获取", "Not Fetched Yet"),
            message=tr(
                "链接已保存，但还没有取得正文。点击重新获取，或导入已有文件。",
                "The link was saved, but its content has not been fetched yet. "
                "Refetch or import a file.",
            ),
            action="refetch",
            action_label=tr("重新获取", "Refetch"),
            tone="amber",
        )
    else:
        result.update(
            status="unavailable",
            label=tr("暂未取得正文", "Content Unavailable"),
            message=tr(
                "本次未取得可阅读的内容。可以重新获取，或导入已有文件。",
                "No readable content was retrieved. You can refetch or import a saved file.",
            ),
            action="refetch",
            action_label=tr("重新获取", "Refetch"),
            tone="amber",
        )
        if state == "needs_client" and plugin is not None and plugin.client_required_bookmark:
            result.update(
                message=tr(
                    "请在浏览器打开原页，用浏览器扩展保存可见正文与配图，或导入本地文件。",
                    "Open the original page in your browser and save visible content with the "
                    "browser extension, or import a local file.",
                ),
                action="",
                action_label="",
            )
        elif state in ("needs_client", "needs_file"):
            result.update(
                message=tr(
                    "这个来源需要从客户端导入。拖入已保存的视频、网页或文字文件即可继续。",
                    "This source requires local import. Drop a saved video, webpage, "
                    "or text file to continue.",
                ),
                action="import",
                action_label=tr("选择文件", "Choose File"),
            )


def resource_experience(
    conn: sqlite3.Connection,
    service: Any,
    rid: str,
    *,
    capture_id: str | None = None,
    page_selections: dict[str, SelectedCapture] | None = None,
    include_summary: bool = False,
    include_image: bool = True,
    worker_running: bool = False,
    paused: bool = False,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT r.*, COALESCE(s.title_override, r.title) AS effective_title FROM resources r "
        "LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id WHERE r.resource_id=?",
        (rid,),
    ).fetchone()
    if row is None:
        raise LookupError(rid)
    r = dict(row)
    # R2-02：图片资源清单缺失/滞后（发布失败残留）在读侧触发本地补发布，
    # 使状态/动作即时准确（不等重开）；恢复幂等、纯本地、不重取原件。
    if (
        r.get("platform") == "image"
        and not getattr(conn, "_siftark_persistent_ro", False)
        and hasattr(service, "repair_image_manifest")
    ):
        with contextlib.suppress(Exception):  # 读侧展示不被恢复失败阻断
            service.repair_image_manifest(conn, rid)
    jobs = [
        dict(j)
        for j in conn.execute(
            "SELECT job_id, capture_id, kind, state, last_error, created_at, updated_at, owner, "
            "lease_expires_at, cost_calls, cost_budget, idempotency_key FROM jobs "
            "WHERE resource_id=? "
            "ORDER BY created_at DESC, job_id DESC LIMIT 100",
            (rid,),
        )
    ]
    real = [j for j in jobs if j["last_error"] != "duplicate"]
    latest = next((j for j in real if j["kind"] == "capture"), None)
    if page_selections is not None and capture_id is None:
        selected = page_selections.get(rid)
    else:
        try:
            selected = select_capture(conn, rid, capture_id, library_root=service.cfg.library_root)
        except UnknownCapture:
            if capture_id:
                raise
            selected = None
    cid = selected.capture_id if selected else None
    readable = bool(selected and selected.body_available)
    summary = None
    clipped = False
    summary_version = ""
    if cid:
        artifact = conn.execute(
            "SELECT path, artifact_id FROM artifacts WHERE capture_id=? AND kind='summary' "
            "ORDER BY created_at DESC, artifact_id DESC LIMIT 1",
            (cid,),
        ).fetchone()
        if artifact:
            try:
                path = resolve_artifact_path(service.cfg.library_root, rid, artifact["path"])
                with path.open("rb") as fh:
                    summary = fh.read(262144).decode("utf-8", errors="replace").strip() or None
                    clipped = bool(fh.read(1))
                if summary:
                    summary_version = artifact["artifact_id"]
            except (OSError, ValueError):
                pass
    brief = summary_brief(summary)
    title = r["effective_title"] or ""
    if not title:
        from siftark.plugins import get_platform_plugin

        plugin = get_platform_plugin(r["platform"])
        locale = current_locale()
        fallback_label = (
            tr("YouTube 视频", "YouTube Video")
            if r["platform"] == "youtube"
            else (
                tr(
                    f"{plugin.localized_label(locale)}内容",
                    f"{plugin.localized_label(locale)} Item",
                )
                if plugin is not None
                else None
            )
        )
        title = (
            fallback_label
            or x_status_label(r.get("native_id") or "")
            or urlparse(r.get("native_id") or "").hostname
            or tr("已收藏的链接", "Saved Link")
        )
    result: dict[str, Any] = {
        "resource_id": rid,
        "title": title,
        "platform": r["platform"],
        "capture_id": cid,
        "readable": readable,
        "has_summary": bool(summary),
        "summary_version": summary_version,
        "overview": brief.overview,
        "status": "saved",
        "label": tr("链接已保存", "Link Saved"),
        "message": tr(
            "可以打开原链接，或导入已有文件。",
            "You can open the original link or import a saved file.",
        ),
        "tone": "gray",
        "action": "open",
        "action_label": tr("查看收藏", "Open Item"),
        "history": jobs,
        "updated_at": (latest or {}).get("updated_at") or r["created_at"],
        "steps": [],
        "points": [],
    }
    if include_summary:
        result.update(summary_text=summary, summary_clipped=clipped)
    # R14-T01：选定 capture 的首张可显示图片（卡片缩略图共用准入规则）。
    # T01r1 REV03：卡片缩略图只取**可内联显示的栅格图**——SVG 属"可安全
    # 打开资产"（attachment 策略），跳过后继续找下一张有效栅格图；只有
    # SVG 时卡片不带缩略图（详情页画廊/hero 仍保留 SVG 打开入口）。
    if cid and include_image:
        from siftark.service.image_admission import capture_display_images

        images = capture_display_images(
            conn, service.cfg.library_root, rid, cid, limit=6
        )
        raster = next((img for img in images if not img.is_svg), None)
        if raster is not None:
            result["image"] = {
                "capture_id": cid,
                "path": raster.rel_path,
                "is_svg": False,
            }
    from siftark.service.video import source_link

    try:
        result["source_url"] = source_link(conn, rid).url
    except ValueError:
        result["source_url"] = ""
    if r.get("content_type") == "image":
        # R14-T01：图片来源标注——仅 http(s) 提供外链；本地导入如实标注，
        # 内部身份串（local-image:…）绝不渲染为可点 URL
        if result["source_url"]:
            result["source_href"] = result["source_url"]
            result["source_label"] = tr("来源链接", "Source Link")
        else:
            result["source_label"] = tr("本地导入", "Local Import")
    intent = effective_save_intent(r.get("save_intent"), r.get("content_type"))
    if intent in ("site_entry", "file_register"):
        result.update(
            status="registered",
            label=tr("网站入口已保存", "Site Bookmark Saved")
            if intent == "site_entry"
            else tr("文件链接已登记", "File Link Registered"),
            message=tr(
                "打开网站后，可以单独收藏想保留的文章。",
                "Open the site to save individual articles you want to keep.",
            )
            if intent == "site_entry"
            else tr(
                "文件链接已保存，尚未下载文件内容。",
                "File link saved; the file has not been downloaded.",
            ),
            action="source",
            action_label=tr("打开网站", "Open Site")
            if intent == "site_entry"
            else tr("打开文件链接", "Open File Link"),
        )
    elif readable:
        if r.get("content_type") == "image":
            # R14-T01：图片收藏——图片本体即内容，无摘要预期。
            # R4-03：当前图片本体/清单缺件或恢复未完成时给准确的局部提示
            # （amber，区别于正常绿色 ready），阅读入口保留（元数据/历史
            # 仍可读）；不改历史 job、不触发下载或原件改写。
            availability = "ok"
            if hasattr(service, "image_availability"):
                with contextlib.suppress(Exception):  # 诊断失败不阻断展示
                    availability = service.image_availability(conn, rid, cid)
            if availability == "missing_original":
                result.update(
                    status="needs_content",
                    label=tr("图片本体缺失", "Image File Missing"),
                    tone="amber",
                    message=tr(
                        "原图文件当前缺失，本地恢复无法补齐；收藏记录与元数据仍可阅读。",
                        "The original image file is missing locally; metadata remains readable.",
                    ),
                    action="read",
                    action_label=tr("阅读元数据", "View Metadata"),
                )
            elif availability == "recovery_incomplete":
                result.update(
                    status="needs_content",
                    label=tr("图片清单未恢复", "Image Manifest Incomplete"),
                    tone="amber",
                    message=tr(
                        "图片本体仍在，资源清单恢复未完成；重开或重试会再次尝试本地恢复。",
                        "The image file is intact, but its manifest recovery is incomplete.",
                    ),
                    action="read",
                    action_label=tr("查看图片", "View Image"),
                )
            else:
                result.update(
                    status="ready",
                    label=tr("图片已保存", "Image Saved"),
                    tone="green",
                    message=tr(
                        "图片已保存，可打开原图、加入专题或搜索标题找回。",
                        "Image saved. You can view the original, file it into a topic, "
                        "or search by title.",
                    ),
                    action="read",
                    action_label=tr("查看图片", "View Image"),
                )
        else:
            from siftark.service.resource_state import is_video_resource
            from siftark.service.video_experience import content_sources

            cap_info = (
                conn.execute(
                    "SELECT adapter, coverage_mode FROM captures WHERE capture_id=?",
                    (cid,),
                ).fetchone()
                if cid
                else None
            )
            cap_adapter = (cap_info["adapter"] or "") if cap_info else ""
            is_vid = is_video_resource(r.get("content_type"), r.get("platform"))
            vid_has_tx = False
            if is_vid and cid:
                cs = content_sources(conn, cid)
                vid_has_tx = cs.has_subtitle or cs.has_asr
            if is_vid and not vid_has_tx:
                if cap_adapter in LEGACY_BROWSER_ADAPTERS:
                    result.update(
                        status="needs_reparse",
                        label=tr("待重新解析", "Needs Re-fetch"),
                        tone="amber",
                        message=tr(
                            "这条视频当前仅保存了网页可见文字，尚未取得字幕或转写稿。"
                            "可以重新解析为标准视频。",
                            "Only visible webpage text was saved for this video, with no subtitles "
                            "or transcript. You can re-fetch it as a standard video.",
                        ),
                        action="reparse_video",
                        action_label=tr("重新解析为标准视频", "Re-fetch Video"),
                    )
                else:
                    result.update(
                        status="needs_asr",
                        label=tr("待转写", "Needs Transcript"),
                        tone="amber",
                        message=tr(
                            "尚未取得可用字幕或转写稿。可以开始本地转写，或导入字幕与本地文件。",
                            "No subtitles or transcript yet. Start local transcription or import "
                            "subtitles or media.",
                        ),
                        action="approve",
                        action_label=tr("选择转写方式", "Choose Transcription"),
                    )
            else:
                result.update(
                    status="ready",
                    label=(
                        tr("整理好了", "Summarized")
                        if summary
                        else tr("已可阅读", "Ready to Read")
                    ),
                    tone="green",
                    message=(
                        tr(
                            "正文与摘要已保存，可以阅读、提问或加入专题。",
                            "Content and summary are saved. Ready to read, ask questions, "
                            "or add to a topic.",
                        )
                        if summary
                        else tr("正文已保存，可以先阅读。", "Content saved and ready to read.")
                    ),
                    action="read",
                    action_label=(
                        tr("阅读要点", "Read Summary") if summary else tr("开始阅读", "Read")
                    ),
                )
        asr_stage = next((j for j in real if j["capture_id"] == cid and j["kind"] == "asr"), None)
        if asr_stage and asr_stage["state"] in _RUNNING_TASK_JOB_STATES:
            result.update(
                status="working",
                label=tr("待转写", "Queued for ASR")
                if asr_stage["state"] == "queued"
                else tr("转写中", "Transcribing"),
                tone="blue",
                message=tr(
                    "正在本机转写音频，完成后会自动更新文字稿。",
                    "Transcribing audio locally. The transcript will update automatically.",
                ),
            )
        elif (
            asr_stage
            and asr_stage["state"] in _FAILED_TASK_JOB_STATES
            and not (r.get("content_type") == "video" and cid and vid_has_tx)
        ):
            result.update(
                status="needs_asr",
                label=tr("转写失败", "Transcription Failed"),
                tone="amber",
                message=tr(
                    "上次本地转写失败，可以检查本机转写服务后重试。",
                    "The previous local transcription failed. Check local ASR settings and retry.",
                ),
                action="approve",
                action_label=tr("重试转写", "Retry Transcription"),
            )
        stage = next((j for j in real if j["capture_id"] == cid and j["kind"] == "summarize"), None)
        if stage:
            if stage["state"] == "queued":
                wait = ai_wait_reason(service)
                if wait:
                    result.update(
                        status=wait[0],
                        message=wait[1],
                        action="settings",
                        action_label=tr("设置 AI", "Configure AI"),
                    )
                elif _live_lease(stage):
                    result.update(
                        status="working",
                        label=tr("正在提炼要点", "Summarizing"),
                        message=tr(
                            "正在提炼要点。正文已保存，你可以先阅读。",
                            "Generating summary. Content is saved so you can start reading.",
                        ),
                        tone="blue",
                    )
                elif paused:
                    result.update(
                        status="waiting",
                        message=tr(
                            "备份期间暂停整理，完成后会自动继续。",
                            "Processing paused during backup and will resume afterward.",
                        ),
                        tone="gray",
                    )
                elif worker_running:
                    result.update(
                        status="waiting",
                        label=tr("等待自动整理", "Queued for Summary"),
                        message=tr(
                            "等待前面的内容整理完成，随后自动生成要点。",
                            "Waiting for earlier items to finish before generating a summary.",
                        ),
                        tone="blue",
                    )
                else:
                    result.update(
                        status="needs_worker",
                        message=tr(
                            "自动整理尚未启动，点击继续整理即可恢复。",
                            "Automatic processing is not running. Resume to continue.",
                        ),
                        action="resume",
                        action_label=tr("继续整理", "Resume Processing"),
                        tone="amber",
                    )
            elif stage["state"] in ("retryable_failure", "unavailable"):
                guide = _localized_summary_failure_guide(stage["last_error"])
                if stage["last_error"] == "citation_failed":
                    guide = tr(
                        "摘要未通过原文引用检查，未发布新摘要。可以重新整理。",
                        "Summary did not pass source citation checks and was not published. "
                        "You can try again.",
                    )
                result.update(
                    status="summary_failed",
                    label=tr("摘要更新失败", "Summary Update Failed")
                    if summary
                    else tr("摘要未生成", "Summary Failed"),
                    message=(
                        guide
                        or tr(
                            "本次 AI 整理未完成，没有生成可用的新摘要。",
                            "AI summarization did not finish and no new summary was saved.",
                        )
                    )
                    + (
                        tr(
                            f" 本次已尝试 {stage['cost_calls']} 次 AI 请求。",
                            f" Tried {stage['cost_calls']} AI request(s).",
                        )
                        if stage["cost_calls"]
                        else ""
                    )
                    + (
                        tr(
                            " 已有摘要与原文仍保留。",
                            " The previous summary and original text are preserved.",
                        )
                        if summary
                        else tr(
                            " 已保存的原文仍可阅读。",
                            " The saved original text remains readable.",
                        )
                    ),
                    action="summary",
                    action_label=tr("重试摘要", "Retry Summary"),
                    tone="amber",
                )
        tr_stage = next(
            (j for j in real if j["capture_id"] == cid and j["kind"] == "translate"), None
        )
        if tr_stage and (
            tr_stage["state"] in ("probing", "metadata_saved", "content_saved", "processing")
            or (tr_stage["state"] == "queued" and _live_lease(tr_stage))
        ):
            result.update(
                status="working",
                label=tr("翻译中", "Translating"),
                tone="blue",
                message=tr(
                    "正在生成中文译文，原文仍可继续阅读。",
                    "Generating reading translation. You can keep reading the original.",
                ),
            )
        quality = conn.execute(
            "SELECT q.extract,q.fetch,c.missing FROM captures c "
            "LEFT JOIN capture_quality q USING(capture_id) WHERE c.capture_id=?", (cid,),
        ).fetchone()
        missing = capture_missing_labels(quality["missing"]) if quality else []
        if X_TEXT_ONLY in missing:
            result["coverage_note"] = tr(
                X_TEXT_NOTICE,
                "Only publicly visible X post text was saved. Open the original post for quotes, "
                "replies, and media.",
            )
            result["post_author"] = r["author"]
        elif BROWSER_SELECTION in missing:
            result["coverage_note"] = tr(
                "仅收录了你选中的文字。完整上下文请打开原网页。",
                "Only the selected text was clipped. Open the original page for full context.",
            )
        elif "x_thread_unverified" in missing:
            result["coverage_note"] = tr(
                "已保存归档原文和附件。作者回复单列，串帖完整性未核实。",
                "Saved archived text and attachments. Author replies are listed separately; "
                "thread completeness is unverified.",
            )
            result["post_author"] = r["author"]
        elif "x_browser_detail" in missing or "x_browser_card" in missing:
            import json

            from siftark.service.image_admission import safe_registered_artifact_path

            snap: dict[str, Any] = {}
            if cid:
                snap_row = conn.execute(
                    "SELECT path FROM artifacts WHERE capture_id=? AND kind='x_snapshot' LIMIT 1",
                    (cid,),
                ).fetchone()
                if snap_row:
                    target = safe_registered_artifact_path(
                        service.cfg.library_root,
                        rid,
                        cid,
                        snap_row["path"],
                        require_capture_subtree=True,
                    )
                    if target is not None:
                        with contextlib.suppress(OSError, ValueError):
                            if target.stat().st_size <= 1_048_576:
                                parsed = json.loads(target.read_text(encoding="utf-8"))
                                if isinstance(parsed, dict):
                                    snap = parsed
            notes: list[str] = []
            if snap:
                saved_parts: list[str] = []
                if int(snap.get("main_chars", 0)) > 0:
                    saved_parts.append(tr("正文", "body"))
                if snap.get("has_quote") or int(snap.get("quote_chars", 0)) > 0:
                    saved_parts.append(tr("引用帖", "quoted post"))
                img_saved = int(snap.get("image_saved", 0))
                poster_saved = int(snap.get("video_poster_saved", 0))
                if img_saved > poster_saved:
                    saved_parts.append(tr("配图", "images"))
                if poster_saved > 0:
                    saved_parts.append(tr("视频封面", "video poster"))
                if snap.get("reply_ids"):
                    saved_parts.append(tr("作者回复", "author replies"))
                if int(snap.get("comment_count", 0)) > 0:
                    saved_parts.append(
                        tr("可见评论（独立展示）", "visible comments (shown separately)")
                    )
                if saved_parts:
                    sep = ", " if current_locale() == "en-US" else "、"
                    notes.append(
                        tr(
                            f"已保存{sep.join(saved_parts)}。",
                            f"Saved {sep.join(saved_parts)}.",
                        )
                    )
                else:
                    notes.append(tr("已保存帖子快照。", "Saved post snapshot."))
                if "x_browser_card" in missing:
                    notes.append(
                        tr(
                            "未打开详情页，暂未采集评论和后续回复。",
                            "Saved from feed card; comments and follow-up replies "
                            "were not captured.",
                        )
                    )
            else:
                notes.append(
                    tr("已保存帖子快照。", "Saved post snapshot.")
                    if "x_browser_detail" in missing
                    else tr(
                        "已保存卡片快照；未打开详情页，暂未采集评论和后续回复。",
                        "Saved feed card snapshot; comments and follow-up replies "
                        "were not captured.",
                    )
                )
            if "x_main_truncated" in missing:
                notes.append(
                    tr("主帖可能尚未完全展开。", "The main post may not have been fully expanded.")
                )
            if "x_video_not_downloaded" in missing:
                if int(snap.get("video_poster_saved", 0)) > 0:
                    notes.append(
                        tr(
                            "视频仅保存封面，原视频请打开原帖观看。",
                            "Only the video poster was saved. Open the original post to watch.",
                        )
                    )
                else:
                    notes.append(
                        tr(
                            "原视频未下载，请打开原帖观看。",
                            "Video was not downloaded. Open the original post to watch.",
                        )
                    )
            if "x_images_partial" in missing:
                notes.append(tr("部分配图暂未取得。", "Some images could not be saved."))
            if "x_payload_truncated" in missing:
                notes.append(
                    tr(
                        "内容超出单包上限，部分内容已裁剪。",
                        "Content exceeded the capture limit and was partially truncated.",
                    )
                )
            result["coverage_note"] = " ".join(notes)
            result["post_author"] = r["author"]
        elif BROWSER_POST in missing:
            result["coverage_note"] = tr(
                "仅保存当时已展开的帖子文字。引用帖、评论和媒体请看原帖。",
                "Only expanded post text was saved. Open the original post for quotes, "
                "comments, and media.",
            )
            result["post_author"] = r["author"]
        elif BROWSER_PAGE in missing:
            result["coverage_note"] = tr(
                "已剪藏浏览时可见的正文。图片、附件和未加载内容请看原网页。",
                "Clipped visible page text. Open the original page for unloaded content "
                "or attachments.",
            )
        if quality and (quality[0] in ("partial", "failed") or quality[1] in ("partial", "failed")):
            result.update(
                status="needs_content",
                label=tr("正文获取不完整", "Incomplete Content"),
                tone="amber",
                message=tr(
                    "当前保存的内容有缺口。可以重新获取原文；取得完整正文后再整理摘要。",
                    "Saved content is incomplete. Refetch the original before summarizing.",
                ),
                action="refetch",
                action_label=tr("重新获取原文", "Refetch Content"),
            )
        if latest and (latest.get("idempotency_key") or "").startswith("acquisition-pending:"):
            result.update(
                status="working",
                label=tr("正在检查获取结果", "Checking Capture"),
                tone="blue",
                message=tr(
                    "正文已保存，获取助手正在检查内容；完成后会自动整理要点。",
                    "Content saved; verifying capture quality before summarizing.",
                ),
                action="read",
                action_label=tr("先阅读原文", "Read Now"),
            )
        if (
            not capture_id
            and latest
            and latest["state"] in ("processing", "probing", "metadata_saved", "content_saved")
        ):
            result.update(
                status="working",
                label=tr("来源更新中", "Updating Source"),
                tone="blue",
                action="read",
                message=tr(
                    "本次获取尚未结束。已经保存的版本可以继续阅读，更新结果会自动显示。",
                    "Update in progress. You can keep reading the saved version while it finishes.",
                ),
            )
        elif (
            not capture_id
            and latest
            and latest["state"] == "queued"
            and conn.execute(
                "SELECT 1 FROM catalog_meta WHERE key=?",
                (f"bg_capture_job:{latest['job_id']}",),
            ).fetchone()
            is not None
        ):
            result.update(
                status="working",
                label=tr("解析排队中", "Queued to Fetch"),
                tone="blue",
                action="read",
                message=tr(
                    "已加入后台解析队列，正在获取视频信息与字幕。",
                    "Queued in the background to fetch video info and subtitles.",
                ),
            )
    elif latest:
        _capture_status(result, latest, r["platform"])
    elif cid and conn.execute(
        "SELECT 1 FROM captures WHERE capture_id=? AND adapter='browser_clip' "
        "AND coverage_mode='metadata_only' AND access_state='client_required'", (cid,)
    ).fetchone():
        result.update(
            status="needs_content",
            label=tr("已收链接 · 待补正文", "Link Saved · Needs Text"),
            tone="amber",
            message=tr(
                "打开原帖并展开全文，再用扩展保存可见文字。也可以在这里尝试获取公开文字。",
                "Open the original post and clip the visible text with the extension, "
                "or try fetching public text here.",
            ),
            action="retry_public_post",
            action_label=tr("重新获取公开文字", "Retry Public Text"),
        )
    if readable and latest and not capture_id:
        cap = conn.execute("SELECT captured_at FROM captures WHERE capture_id=?", (cid,)).fetchone()
        try:
            started = datetime.fromisoformat(latest["created_at"].replace("Z", "+00:00"))
            saved = datetime.fromisoformat(cap[0].replace("Z", "+00:00"))
            newer = started > saved
        except (ValueError, TypeError):
            newer = False
        if newer and latest["state"] not in ("completed", "cancelled", "queued"):
            _capture_status(result, latest, r["platform"])
            result["message"] = (
                tr("已经保存的版本可以继续阅读。", "You can keep reading the saved version. ")
                + result["message"]
            )
            result["label"] = tr("更新中 · ", "Updating · ") + result["label"]
    if result["status"] in ("needs_ai", "needs_worker"):
        result["label"] = (
            tr("摘要等待 AI 设置", "Summary Awaits AI Setup")
            if result["status"] == "needs_ai"
            else tr("摘要等待启动", "Summary Pending")
        )
        result["tone"] = "amber"
    if result.get("coverage_note"):
        sep = " " if current_locale() == "en-US" and result["message"] else ""
        result["message"] += sep + result["coverage_note"]
    result["steps"] = [
        {"label": tr("保存链接", "Save Link"), "state": "done"},
        {"label": tr("获取正文", "Fetch Content"), "state": "done" if readable else "current"},
        {
            "label": tr("提炼要点", "Summarize"),
            "state": "done" if summary else "current" if readable else "pending",
        },
    ]
    for p in brief.points:
        ms, ord_ = point_position(p)
        doc = None
        source_doc_id = point_doc_id(p)
        if cid and source_doc_id:
            doc = conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id=? AND doc_id=? "
                "AND (derivation_id IS NULL OR derivation_id IN "
                "(SELECT derivation_id FROM derived_sets WHERE capture_id=? "
                "AND kind='extraction' AND is_current=1)) LIMIT 1",
                (cid, source_doc_id, cid),
            ).fetchone()
        elif cid and ms is not None:
            doc = conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id=? AND start_ms IS NOT NULL "
                "AND start_ms<=? AND (derivation_id IS NULL OR derivation_id IN "
                "(SELECT derivation_id FROM derived_sets WHERE capture_id=? "
                "AND kind='extraction' AND is_current=1)) "
                "ORDER BY start_ms DESC, ord DESC LIMIT 1",
                (cid, ms, cid),
            ).fetchone()
        elif cid and ord_ is not None:
            doc = conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id=? AND ord=? "
                "AND (derivation_id IS NULL OR derivation_id IN "
                "(SELECT derivation_id FROM derived_sets WHERE capture_id=? "
                "AND kind='extraction' AND is_current=1)) LIMIT 1",
                (cid, ord_, cid),
            ).fetchone()
        href = f"/read/{rid}?capture={cid}" if cid else f"/resource/{rid}"
        if doc:
            href += f"&focus={doc['doc_id']}#rd-{doc['doc_id']}"
        result["points"].append({"text": p, "href": href, "located": doc is not None})
    return result


def list_experiences(
    conn: sqlite3.Connection,
    service: Any,
    *,
    limit: int = 50,
    offset: int = 0,
    include_image: bool = True,
    worker_running: bool = False,
    paused: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    from siftark.catalog.visibility import visible_where

    vis = visible_where("r")
    total = int(
        conn.execute(
            "SELECT COUNT(*) FROM resources r LEFT JOIN resource_user_state s "
            f"ON s.resource_id=r.resource_id WHERE s.removed_at IS NULL AND {vis}"
        ).fetchone()[0]
    )
    rows = conn.execute(
        "SELECT r.resource_id FROM resources r LEFT JOIN resource_user_state s "
        f"ON s.resource_id=r.resource_id WHERE s.removed_at IS NULL AND {vis} "
        "ORDER BY r.created_at DESC, r.resource_id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    page = [row["resource_id"] for row in rows]
    selections = select_captures(conn, page, library_root=service.cfg.library_root)
    return [
        resource_experience(
            conn,
            service,
            rid,
            page_selections=selections,
            include_image=include_image,
            worker_running=worker_running,
            paused=paused,
        )
        for rid in page
    ], total
