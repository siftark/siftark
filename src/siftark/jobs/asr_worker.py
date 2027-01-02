"""Dedicated bounded ASR execution loop (concurrency 1, lease/cancel/revoke safe).

Runs ``kind='asr'`` jobs bound to exact ``action_requests`` + ``action_grants``
rows without blocking the single-thread FIFO ``JobRunner`` or ``DesktopStages``.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable
from contextlib import closing, suppress
from typing import Any

from siftark.asr.deep_read import AsrAborted
from siftark.asr.destination import classify_asr_endpoint, endpoint_fingerprint
from siftark.asr.omlx import check_asr_url
from siftark.jobs import JobQueue, JobState, new_ulid
from siftark.jobs.queue import utc_now_iso
from siftark.media.retention import (
    MediaRetentionError,
    capture_has_conflicted_cache_audio,
    complete_pending_retention_for_job,
    has_active_capture_or_asr_job,
    has_pending_or_conflicting_retention_for_job,
    has_pending_retention_marker_for_job,
    is_audio_file,
    reconcile_pending_retention,
    resolve_pending_retention_plan,
    transcript_raw_source_audio_shas,
)
from siftark.objects.layout import UnsafePathError, capture_dir, require_safe_id
from siftark.policy import NetworkForbidden, PolicyEngine, load_policy
from siftark.service.stages import finalize_content_ready

log = logging.getLogger(__name__)

__all__ = ["AsrWorker", "DesktopAsrLoop"]

_LEASE_SECONDS = 300.0
_RENEW_INTERVAL_S = 60.0
_TERMINAL_JOB_STATES = (
    "completed",
    "cancelled",
    "retryable_failure",
    "unavailable",
    "needs_file",
    "needs_login",
    "needs_client",
)
_DEAD_ASR_STATES = (
    "cancelled",
    "retryable_failure",
    "unavailable",
    "needs_file",
    "needs_login",
    "needs_client",
)


def _cleanup_capture_tmp_files(
    library_root: Any, resource_id: str | None, capture_id: str | None
) -> None:
    if not library_root or not resource_id or not capture_id:
        return
    try:
        rid = require_safe_id(resource_id, field="resource_id")
        cid = require_safe_id(capture_id, field="capture_id")
        cap_dir = capture_dir(library_root, rid, cid)
    except UnsafePathError:
        return
    if not cap_dir.is_dir() or cap_dir.is_symlink():
        return
    for entry in cap_dir.iterdir():
        if entry.name.startswith(".tmp-") and entry.is_file() and not entry.is_symlink():
            with suppress(OSError):
                entry.unlink(missing_ok=True)


def _has_asr_partial_missing(missing_items: list[str] | tuple[str, ...]) -> bool:
    return any(
        m.startswith(("asr_missing_span:", "untimestamped_segments:")) for m in missing_items
    )


def _parse_committed_detail(detail_json: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "expected_sha": None,
        "expected_bytes": None,
        "source_in_objects": False,
        "expected_source_rel": None,
        "snapshot_final_state": None,
    }
    if not detail_json:
        return out
    try:
        doc = json.loads(detail_json)
    except (TypeError, ValueError):
        return out
    if not isinstance(doc, dict):
        return out
    fs = doc.get("final_state")
    if fs in ("completed", "partial"):
        out["snapshot_final_state"] = str(fs)
    elif isinstance(doc.get("missing"), list):
        missing_items = [str(x) for x in doc["missing"]]
        out["snapshot_final_state"] = (
            "partial" if _has_asr_partial_missing(missing_items) else "completed"
        )
    exp = doc.get("expected_audio")
    if isinstance(exp, dict):
        sha = exp.get("sha256")
        nbytes = exp.get("bytes")
        if (
            isinstance(sha, str)
            and sha
            and isinstance(nbytes, int)
            and not isinstance(nbytes, bool)
            and nbytes > 0
        ):
            out["expected_sha"] = sha
            out["expected_bytes"] = nbytes
        out["source_in_objects"] = bool(exp.get("source_in_objects"))
        src_rel = exp.get("source_rel")
        if isinstance(src_rel, str) and src_rel.startswith("cache/"):
            out["expected_source_rel"] = src_rel
    return out


def _resolve_committed_final_state(
    conn: sqlite3.Connection, capture_id: str | None, detail_json: str | None
) -> str:
    parsed = _parse_committed_detail(detail_json)
    if parsed["snapshot_final_state"] in ("completed", "partial"):
        return str(parsed["snapshot_final_state"])
    cap_row = (
        conn.execute("SELECT missing FROM captures WHERE capture_id=?", (capture_id,)).fetchone()
        if capture_id
        else None
    )
    missing_items: list[str] = []
    if cap_row and cap_row["missing"]:
        with suppress(TypeError, ValueError):
            loaded = json.loads(cap_row["missing"])
            if isinstance(loaded, list):
                missing_items = [str(x) for x in loaded]
    return "partial" if _has_asr_partial_missing(missing_items) else "completed"


def _has_verified_retained_audio(
    conn: sqlite3.Connection,
    library_root: Any,
    resource_id: str | None,
    capture_id: str | None,
    *,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
    source_in_objects: bool = False,
) -> bool:
    if not capture_id:
        return False
    if source_in_objects:
        if not resource_id:
            return False
        rows = conn.execute(
            "SELECT a.path, a.mime, a.bytes, a.sha256 FROM artifacts a "
            "JOIN captures c ON c.capture_id = a.capture_id "
            "WHERE c.resource_id=? AND a.kind='audio' AND a.path LIKE 'captures/%'",
            (resource_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT path, mime, bytes, sha256 FROM artifacts "
            "WHERE capture_id=? AND kind='audio' AND path LIKE 'captures/%'",
            (capture_id,),
        ).fetchall()
    if not rows:
        return False
    if not library_root or not resource_id:
        from pathlib import Path

        valid_rows = [
            art
            for art in rows
            if not str(art["mime"] or "").lower().startswith("video/")
            and is_audio_file(Path(str(art["path"])))
        ]
        if not valid_rows:
            return False
        if expected_sha is None:
            return True
        return any(
            art["sha256"] == expected_sha
            and (
                expected_bytes is None
                or art["bytes"] is None
                or (
                    isinstance(art["bytes"], int)
                    and not isinstance(art["bytes"], bool)
                    and int(art["bytes"]) == expected_bytes
                )
            )
            for art in valid_rows
        )
    from siftark.file_hash import sha256_and_size
    from siftark.objects.layout import resource_dir as obj_resource_dir

    try:
        rid = require_safe_id(resource_id, field="resource_id")
        cid = require_safe_id(capture_id, field="capture_id")
        cap_resolved = capture_dir(library_root, rid, cid).resolve()
        res_dir = obj_resource_dir(library_root, rid)
        res_resolved = res_dir.resolve()
    except (UnsafePathError, OSError):
        return False
    manifest_matches_cid = False
    manifest_artifacts: list[dict[str, Any]] = []
    if not source_in_objects:
        manifest_path = res_dir / "manifest.json"
        if manifest_path.is_file() and not manifest_path.is_symlink():
            with suppress(OSError, UnicodeDecodeError, ValueError):
                mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
                if (
                    isinstance(mdoc, dict)
                    and mdoc.get("capture_id") == cid
                    and isinstance(mdoc.get("artifacts"), list)
                ):
                    manifest_matches_cid = True
                    manifest_artifacts = [a for a in mdoc["artifacts"] if isinstance(a, dict)]
    from pathlib import Path

    for art in rows:
        rel_path = str(art["path"])
        if str(art["mime"] or "").lower().startswith("video/") or not is_audio_file(Path(rel_path)):
            continue
        if expected_sha is not None and art["sha256"] != expected_sha:
            continue
        reg_bytes = (
            int(art["bytes"])
            if isinstance(art["bytes"], int)
            and not isinstance(art["bytes"], bool)
            and art["bytes"] > 0
            else None
        )
        if expected_bytes is not None and reg_bytes is not None and reg_bytes != expected_bytes:
            continue
        candidate = res_dir / rel_path
        if candidate.is_symlink():
            continue
        try:
            resolved = candidate.resolve()
            allowed_root = res_resolved if source_in_objects else cap_resolved
            if not resolved.is_relative_to(allowed_root) or not resolved.is_file():
                continue
            actual_sha, actual_bytes = sha256_and_size(candidate)
        except OSError:
            continue
        if (
            actual_bytes <= 0
            or actual_sha != art["sha256"]
            or (reg_bytes is not None and actual_bytes != reg_bytes)
            or (expected_bytes is not None and actual_bytes != expected_bytes)
        ):
            continue
        if manifest_matches_cid:
            declared = [a for a in manifest_artifacts if a.get("path") == rel_path]
            if not declared or not all(
                a.get("kind") == "audio"
                and not isinstance(a.get("bytes"), bool)
                and a.get("bytes") is not None
                and int(a["bytes"]) == actual_bytes
                and a.get("sha256") == actual_sha
                for a in declared
            ):
                continue
        return True
    return False


def _action_requires_keep_audio(
    conn: sqlite3.Connection, action_id: str, detail_json: str | None
) -> bool:
    grant_keep = conn.execute(
        "SELECT keep_audio FROM action_grants WHERE action_id=? ORDER BY created_at DESC LIMIT 1",
        (action_id,),
    ).fetchone()
    if grant_keep is not None and bool(grant_keep["keep_audio"]):
        return True
    if detail_json:
        with suppress(TypeError, ValueError):
            doc = json.loads(detail_json)
            if isinstance(doc, dict):
                return bool(doc.get("keep_audio"))
    return False


def _has_unsettled_retained_audio(
    conn: sqlite3.Connection, library_root: Any, job_id: str | None, capture_id: str | None
) -> bool:
    if not job_id:
        return False
    row = conn.execute(
        "SELECT a.action_id, a.resource_id, a.capture_id, j.state AS job_state, "
        "e.detail_json "
        "FROM action_requests a "
        "JOIN action_events e ON e.action_id = a.action_id "
        "LEFT JOIN jobs j ON j.job_id = a.execution_job_id "
        "WHERE a.execution_job_id = ? AND e.event_type = 'transcript_committed' "
        "ORDER BY e.rowid DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    if row is None:
        return False
    if not _action_requires_keep_audio(conn, row["action_id"], row["detail_json"]):
        return False
    eff_cid = capture_id or row["capture_id"]
    parsed = _parse_committed_detail(row["detail_json"])
    expected_sha = parsed["expected_sha"]
    expected_bytes = parsed["expected_bytes"]
    if library_root and row["resource_id"] and eff_cid:
        if capture_has_conflicted_cache_audio(conn, library_root, eff_cid):
            return True
        try:
            plan = resolve_pending_retention_plan(
                conn,
                library_root,
                job_id=job_id,
                resource_id=row["resource_id"],
                capture_id=eff_cid,
                expected_sha=expected_sha,
                expected_bytes=expected_bytes,
                expected_source_rel=parsed["expected_source_rel"],
            )
        except (MediaRetentionError, UnsafePathError, OSError):
            return True
        expected_sha = plan.target_sha
        expected_bytes = plan.target_bytes
        if has_pending_or_conflicting_retention_for_job(
            library_root,
            resource_id=row["resource_id"],
            capture_id=eff_cid,
            job_id=job_id,
            expected_sha=expected_sha,
            expected_bytes=expected_bytes,
            expected_source_rel=parsed["expected_source_rel"],
        ):
            return True
    return not (
        row["job_state"] == "completed"
        and _has_verified_retained_audio(
            conn,
            library_root,
            row["resource_id"],
            eff_cid,
            expected_sha=expected_sha,
            expected_bytes=expected_bytes,
            source_in_objects=bool(parsed["source_in_objects"]),
        )
    )


def _capture_has_unsettled_retained_audio(
    conn: sqlite3.Connection, library_root: Any, resource_id: str, capture_id: str
) -> bool:
    rows = conn.execute(
        "SELECT a.action_id, a.execution_job_id, e.detail_json FROM action_requests a "
        "JOIN action_events e ON e.action_id = a.action_id "
        "WHERE a.capture_id=? AND e.event_type='transcript_committed' "
        "ORDER BY e.rowid DESC",
        (capture_id,),
    ).fetchall()
    if not rows:
        return False
    for r in rows:
        if not _action_requires_keep_audio(conn, r["action_id"], r["detail_json"]):
            continue
        parsed = _parse_committed_detail(r["detail_json"])
        eff_sha = parsed["expected_sha"]
        eff_bytes = parsed["expected_bytes"]
        if library_root:
            if capture_has_conflicted_cache_audio(conn, library_root, capture_id):
                return True
            if r["execution_job_id"]:
                try:
                    plan = resolve_pending_retention_plan(
                        conn,
                        library_root,
                        job_id=r["execution_job_id"],
                        resource_id=resource_id,
                        capture_id=capture_id,
                        expected_sha=eff_sha,
                        expected_bytes=eff_bytes,
                        expected_source_rel=parsed["expected_source_rel"],
                    )
                except (MediaRetentionError, UnsafePathError, OSError):
                    return True
                eff_sha = plan.target_sha
                eff_bytes = plan.target_bytes
                if has_pending_or_conflicting_retention_for_job(
                    library_root,
                    resource_id=resource_id,
                    capture_id=capture_id,
                    job_id=r["execution_job_id"],
                    expected_sha=eff_sha,
                    expected_bytes=eff_bytes,
                    expected_source_rel=parsed["expected_source_rel"],
                ):
                    return True
            else:
                tr_shas, tr_corrupt = transcript_raw_source_audio_shas(
                    conn, library_root, resource_id, capture_id
                )
                if tr_corrupt:
                    return True
                if eff_sha is None:
                    if len(tr_shas) > 1:
                        return True
                    if len(tr_shas) == 1:
                        eff_sha = next(iter(tr_shas))
                        eff_bytes = None
                elif tr_shas and eff_sha.lower() not in tr_shas:
                    return True
        if not _has_verified_retained_audio(
            conn,
            library_root,
            resource_id,
            capture_id,
            expected_sha=eff_sha,
            expected_bytes=eff_bytes,
            source_in_objects=bool(parsed["source_in_objects"]),
        ):
            return True
    return False


def _sweep_orphan_asr_media(conn: sqlite3.Connection, library_root: Any) -> None:
    """Remove abandoned ``tmp-asr-*`` dirs and unreferenced temp WAV files safely."""
    if not library_root:
        return
    try:
        reconcile_pending_retention(conn, library_root)
    except OSError as exc:
        log.warning("pending retention reconciliation failed (%s)", type(exc).__name__)
    media_root = library_root / "cache" / "media"
    if not media_root.is_dir():
        return
    for res_dir in media_root.iterdir():
        if not res_dir.is_dir() or res_dir.is_symlink():
            continue
        for entry in res_dir.iterdir():
            if not entry.name.startswith("tmp-asr-") or not entry.is_dir() or entry.is_symlink():
                continue
            jid = entry.name.removeprefix("tmp-asr-")
            if not jid:
                continue
            row = conn.execute(
                "SELECT state, capture_id FROM jobs WHERE job_id=?", (jid,)
            ).fetchone()
            if _has_unsettled_retained_audio(
                conn, library_root, jid, row["capture_id"] if row else None
            ) or has_pending_retention_marker_for_job(
                library_root,
                resource_id=res_dir.name,
                job_id=jid,
                capture_id=row["capture_id"] if row else None,
            ):
                continue
            if row is None or row["state"] in _TERMINAL_JOB_STATES:
                shutil.rmtree(entry, ignore_errors=True)

    marks = ",".join("?" for _ in _DEAD_ASR_STATES)
    dead_jobs = conn.execute(
        f"SELECT resource_id, capture_id FROM jobs WHERE kind='asr' AND state IN ({marks})",
        _DEAD_ASR_STATES,
    ).fetchall()
    for row in dead_jobs:
        rid = row["resource_id"]
        cid = row["capture_id"]
        if not rid or not cid:
            continue
        wav_path = media_root / rid / f"audio-{cid}.wav"
        if not wav_path.is_file() or wav_path.is_symlink():
            continue
        if _capture_has_unsettled_retained_audio(conn, library_root, rid, cid):
            continue
        active_keep = conn.execute(
            "SELECT 1 FROM action_grants "
            "WHERE resource_id=? AND capture_id=? AND keep_audio=1 AND state='active' LIMIT 1",
            (rid, cid),
        ).fetchone()
        if active_keep is not None:
            continue
        if has_active_capture_or_asr_job(conn, rid, cid):
            continue
        rel_cache = f"cache/media/{rid}/audio-{cid}.wav"
        ref = conn.execute(
            "SELECT 1 FROM artifacts WHERE capture_id=? AND (path=? OR path=? OR path LIKE ?) "
            "LIMIT 1",
            (cid, rel_cache, f"audio-{cid}.wav", f"%/audio-{cid}.wav"),
        ).fetchone()
        if ref is None:
            wav_path.unlink(missing_ok=True)


def _check_auto_policy(
    live_policy: Any,
    *,
    grant_type: str,
    expected_fp: str,
    keep_audio: bool,
    allow_audio_fetch: bool,
    target_platform: str,
    effective_is_import: bool,
) -> None:
    if grant_type != "auto_policy":
        return
    live_auto = live_policy.auto_transcription
    if not live_auto.enabled:
        raise AsrAborted("auto_disabled", terminal_state="cancelled")
    if live_auto.mode != "local_only":
        raise AsrAborted("auto_policy_changed", terminal_state="cancelled")
    if live_auto.endpoint_fingerprint != expected_fp:
        raise AsrAborted("endpoint_changed", terminal_state="cancelled")
    if keep_audio and not live_auto.keep_audio:
        raise AsrAborted("auto_policy_changed", terminal_state="cancelled")
    if allow_audio_fetch and not live_auto.allow_audio_fetch:
        raise AsrAborted("auto_policy_changed", terminal_state="cancelled")
    if effective_is_import and not live_auto.include_imports:
        raise AsrAborted("auto_policy_changed", terminal_state="cancelled")
    if target_platform not in live_auto.platforms and not (
        effective_is_import and live_auto.include_imports
    ):
        raise AsrAborted("auto_policy_changed", terminal_state="cancelled")


def _append_event(
    conn, action_id: str, event_type: str, actor: str, detail: dict[str, object]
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


def _update_action(
    conn,
    action_id: str,
    state: str,
    *,
    error_category: str | None = None,
    event_type: str | None = None,
    actor: str = "asr_worker",
    detail: dict[str, object] | None = None,
    allowed_from: tuple[str, ...] | None = None,
) -> bool:
    stamp = utc_now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if allowed_from is not None:
            marks = ",".join("?" for _ in allowed_from)
            cur = conn.execute(
                f"UPDATE action_requests SET state=?, error_category=?, updated_at=? "
                f"WHERE action_id=? AND state IN ({marks})",
                (state, error_category, stamp, action_id, *allowed_from),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return False
        else:
            cur = conn.execute(
                "UPDATE action_requests SET state=?, error_category=?, updated_at=? "
                "WHERE action_id=?",
                (state, error_category, stamp, action_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return False
        if event_type:
            _append_event(conn, action_id, event_type, actor, detail or {})
        conn.commit()
        return True
    except BaseException:
        conn.rollback()
        raise


def _owner_process_dead(owner: str | None, current_owner: str) -> bool:
    if not owner or owner == current_owner:
        return False
    head = owner.split(":", 1)[0]
    if not head.isdigit():
        return False
    pid = int(head)
    if pid == os.getpid():
        # Same PID with a different worker suffix means the old in-process worker died.
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _cleanup_temp_asr_dir(library_root: Any, resource_id: str | None, job_id: str | None) -> None:
    if not library_root or not resource_id or not job_id:
        return
    temp_dir = library_root / "cache" / "media" / resource_id / f"tmp-asr-{job_id}"
    if temp_dir.exists():
        shutil.rmtree(temp_dir, ignore_errors=True)


def _has_committed_transcript(
    conn: sqlite3.Connection, action_id: str | None, capture_id: str | None
) -> bool:
    if not action_id or not capture_id:
        return False
    row = conn.execute(
        "SELECT 1 FROM action_events e "
        "JOIN captures c ON c.capture_id = ? "
        "WHERE e.action_id = ? AND e.event_type = 'transcript_committed' "
        "AND c.coverage_mode = 'local_transcript' LIMIT 1",
        (capture_id, action_id),
    ).fetchone()
    return row is not None


def _asr_summary_scope(
    conn: sqlite3.Connection, job_id: str, policy: Any
) -> tuple[bool, str]:
    """Return ``(allow_enqueue, summary_permissions_json)`` from the ASR grant snapshot."""
    row = conn.execute("SELECT permissions FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    cloud_granted = False
    if row is not None and row[0]:
        try:
            perms = json.loads(row[0])
            if isinstance(perms, dict):
                cloud_granted = perms.get("cloud_processing") is True
        except (TypeError, ValueError):
            cloud_granted = False
    if cloud_granted:
        return True, '{"cloud_processing":true}'
    if policy is None:
        return False, '{"cloud_processing":false}'
    from siftark.summarize.llm import is_local_loopback_llm

    return bool(is_local_loopback_llm(policy)), '{"cloud_processing":false}'


def _asr_allows_auto_summary(
    conn: sqlite3.Connection, job_id: str, policy: Any
) -> bool:
    """Honor the ASR job's grant snapshot: never enqueue cloud summary when denied."""
    return _asr_summary_scope(conn, job_id, policy)[0]


def _finalize_recovered_asr_tx(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    action_id: str,
    resource_id: str | None,
    capture_id: str | None,
    final_state: str,
    event_type: str,
    detail: dict[str, object],
    allowed_from: tuple[str, ...],
    policy: Any = None,
) -> bool:
    stamp = utc_now_iso()
    marks = ",".join("?" for _ in allowed_from)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE jobs SET state='completed', last_error=NULL, owner=NULL, "
            "lease_expires_at=NULL, updated_at=? WHERE job_id=?",
            (stamp, job_id),
        )
        conn.execute(
            "UPDATE action_grants SET state='consumed', consumed_at=? "
            "WHERE action_id=? AND state='active'",
            (stamp, action_id),
        )
        cur = conn.execute(
            f"UPDATE action_requests SET state=?, error_category=NULL, updated_at=? "
            f"WHERE action_id=? AND state IN ({marks})",
            (final_state, stamp, action_id, *allowed_from),
        )
        changed = cur.rowcount > 0
        if changed:
            _append_event(conn, action_id, event_type, "asr_worker", detail)
            if resource_id and capture_id:
                include_summary, summary_perms = _asr_summary_scope(conn, job_id, policy)
                finalize_content_ready(
                    conn,
                    None,
                    resource_id,
                    capture_id,
                    policy=policy,
                    include_summary=include_summary,
                    summary_permissions_json=summary_perms,
                    require_content=False,
                )
        conn.commit()
        return changed
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _mark_retention_incomplete_tx(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    action_id: str,
    job_error_category: str,
    action_error_category: str,
    detail: dict[str, object],
    allowed_from: tuple[str, ...],
) -> bool:
    stamp = utc_now_iso()
    marks = ",".join("?" for _ in allowed_from)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE jobs SET state='retryable_failure', last_error=?, owner=NULL, "
            "lease_expires_at=NULL, updated_at=? WHERE job_id=?",
            (job_error_category, stamp, job_id),
        )
        conn.execute(
            "UPDATE action_grants SET state='consumed', consumed_at=? "
            "WHERE action_id=? AND state='active'",
            (stamp, action_id),
        )
        cur = conn.execute(
            f"UPDATE action_requests SET state='partial', error_category=?, updated_at=? "
            f"WHERE action_id=? AND state IN ({marks})",
            (action_error_category, stamp, action_id, *allowed_from),
        )
        changed = cur.rowcount > 0
        if changed:
            _append_event(conn, action_id, "partial", "asr_worker", detail)
        conn.commit()
        return changed
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _mark_grant(conn, grant_id: str, state: str) -> None:
    stamp = utc_now_iso()
    col = "consumed_at" if state == "consumed" else "revoked_at" if state == "revoked" else None
    conn.execute("BEGIN IMMEDIATE")
    try:
        if col:
            conn.execute(
                f"UPDATE action_grants SET state=?, {col}=? WHERE grant_id=? AND state='active'",
                (state, stamp, grant_id),
            )
        else:
            conn.execute(
                "UPDATE action_grants SET state=? WHERE grant_id=? AND state='active'",
                (state, grant_id),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


class AsrWorker:
    """Claims and executes at most one ``kind='asr'`` job per call."""

    def __init__(
        self,
        service: Any,
        *,
        provider_factory: Callable[[Any], Any] | None = None,
        on_done: Callable[[str | None], None] | None = None,
        lease_seconds: float = _LEASE_SECONDS,
    ) -> None:
        self.service = service
        self.owner = f"{os.getpid()}:asr:{new_ulid()}"
        self.provider_factory = provider_factory
        self.on_done = on_done
        self.lease_seconds = lease_seconds
        self._stop = threading.Event()
        self._settled_actions: set[str] = set()
        self._idle_ro_dv: weakref.WeakKeyDictionary[sqlite3.Connection, int] = (
            weakref.WeakKeyDictionary()
        )

    def stop(self) -> None:
        self._stop.set()

    def recover_interrupted(self) -> int:
        """Reconcile dead/expired ASR jobs and orphaned active actions honestly."""
        now_iso = utc_now_iso()
        recovered = 0
        active_action_states = ("confirmed", "queued", "running")
        with self.service.catalog_connection() as conn:
            queue = JobQueue(conn, PolicyEngine(self.service.policy))
            rows = conn.execute(
                "SELECT job_id, resource_id, capture_id, owner, lease_expires_at "
                "FROM jobs WHERE kind='asr' AND state IN ('probing','metadata_saved',"
                "'content_saved','processing')"
            ).fetchall()
            for row in rows:
                job_id = row["job_id"]
                lease_exp = row["lease_expires_at"]
                expired = lease_exp is None or lease_exp < now_iso
                owner_dead = _owner_process_dead(row["owner"], self.owner)
                if not expired and not owner_dead:
                    continue
                resource_id = row["resource_id"]
                capture_id = row["capture_id"]
                action_row = conn.execute(
                    "SELECT action_id FROM action_requests WHERE execution_job_id=?",
                    (job_id,),
                ).fetchone()
                committed_evt = (
                    conn.execute(
                        "SELECT e.detail_json FROM action_events e "
                        "JOIN captures c ON c.capture_id=? "
                        "WHERE e.action_id=? AND e.event_type='transcript_committed' "
                        "AND c.coverage_mode='local_transcript' "
                        "ORDER BY e.rowid DESC LIMIT 1",
                        (capture_id, action_row["action_id"]),
                    ).fetchone()
                    if action_row is not None and capture_id
                    else None
                )
                if committed_evt is not None and action_row is not None:
                    aid = action_row["action_id"]
                    grant_keep = conn.execute(
                        "SELECT keep_audio FROM action_grants WHERE action_id=? "
                        "ORDER BY created_at DESC LIMIT 1",
                        (aid,),
                    ).fetchone()
                    need_keep_audio = bool(grant_keep["keep_audio"]) if grant_keep else False
                    if not need_keep_audio and committed_evt["detail_json"]:
                        with suppress(TypeError, ValueError):
                            detail_doc = json.loads(committed_evt["detail_json"])
                            if isinstance(detail_doc, dict):
                                need_keep_audio = bool(detail_doc.get("keep_audio"))
                    committed_detail = _parse_committed_detail(committed_evt["detail_json"])
                    if need_keep_audio:
                        try:
                            retained_ok = complete_pending_retention_for_job(
                                conn,
                                self.service.cfg.library_root,
                                job_id=job_id,
                                resource_id=resource_id,
                                capture_id=capture_id,
                                expected_sha=committed_detail["expected_sha"],
                                expected_bytes=committed_detail["expected_bytes"],
                                source_in_objects=bool(committed_detail["source_in_objects"]),
                                expected_source_rel=committed_detail["expected_source_rel"],
                            )
                        except (MediaRetentionError, sqlite3.Error, OSError):
                            retained_ok = False
                    else:
                        retained_ok = True
                    if retained_ok:
                        final_state = _resolve_committed_final_state(
                            conn, capture_id, committed_evt["detail_json"]
                        )
                        _finalize_recovered_asr_tx(
                            conn,
                            job_id=job_id,
                            action_id=aid,
                            resource_id=resource_id,
                            capture_id=capture_id,
                            final_state=final_state,
                            event_type="recovered_completed",
                            detail={
                                "recovered_retention": need_keep_audio,
                                "final_state": final_state,
                            },
                            allowed_from=active_action_states,
                            policy=self.service.policy,
                        )
                        _cleanup_temp_asr_dir(self.service.cfg.library_root, resource_id, job_id)
                    else:
                        _mark_retention_incomplete_tx(
                            conn,
                            job_id=job_id,
                            action_id=aid,
                            job_error_category="internal_error",
                            action_error_category="interrupted",
                            detail={
                                "expired_lease": expired,
                                "owner_dead": owner_dead,
                                "retention_incomplete": True,
                            },
                            allowed_from=active_action_states,
                        )
                    _cleanup_capture_tmp_files(
                        self.service.cfg.library_root, resource_id, capture_id
                    )
                    recovered += 1
                    continue

                with suppress(Exception):
                    queue.transition(
                        job_id, JobState.RETRYABLE_FAILURE, error_category="internal_error"
                    )
                    queue.clear_holder(job_id)
                _cleanup_temp_asr_dir(self.service.cfg.library_root, resource_id, job_id)
                _cleanup_capture_tmp_files(self.service.cfg.library_root, resource_id, capture_id)
                if action_row:
                    grant_rows = conn.execute(
                        "SELECT grant_id FROM action_grants WHERE action_id=? AND state='active'",
                        (action_row["action_id"],),
                    ).fetchall()
                    for g_row in grant_rows:
                        _mark_grant(conn, g_row["grant_id"], "revoked")
                    _update_action(
                        conn,
                        action_row["action_id"],
                        "failed",
                        error_category="interrupted",
                        event_type="interrupted",
                        detail={"expired_lease": expired, "owner_dead": owner_dead},
                        allowed_from=active_action_states,
                    )
                recovered += 1

            # Second recovery: reconcile committed transcripts (incl. unavailable/failed/split).
            retry_retention_rows = conn.execute(
                "SELECT j.job_id, j.resource_id, j.capture_id, j.state AS job_state, "
                "a.action_id, a.state AS action_state, a.error_category AS action_error "
                "FROM jobs j JOIN action_requests a ON a.execution_job_id = j.job_id "
                "JOIN captures c ON c.capture_id = j.capture_id "
                "WHERE j.kind='asr' AND j.state IN ('retryable_failure','unavailable','completed') "
                "AND a.state IN ('confirmed','queued','running','partial','failed') "
                "AND c.coverage_mode='local_transcript' "
                "AND EXISTS (SELECT 1 FROM action_events e "
                "WHERE e.action_id = a.action_id AND e.event_type='transcript_committed')"
            ).fetchall()
            for rrow in retry_retention_rows:
                job_id = rrow["job_id"]
                resource_id = rrow["resource_id"]
                capture_id = rrow["capture_id"]
                aid = rrow["action_id"]
                evt = conn.execute(
                    "SELECT detail_json FROM action_events "
                    "WHERE action_id=? AND event_type='transcript_committed' "
                    "ORDER BY rowid DESC LIMIT 1",
                    (aid,),
                ).fetchone()
                evt_detail_json = evt["detail_json"] if evt else None
                need_keep_audio = _action_requires_keep_audio(conn, aid, evt_detail_json)
                committed_detail = _parse_committed_detail(evt_detail_json)
                has_active_grant = (
                    conn.execute(
                        "SELECT 1 FROM action_grants WHERE action_id=? AND state='active' LIMIT 1",
                        (aid,),
                    ).fetchone()
                    is not None
                )
                is_settled_terminal = (
                    rrow["job_state"] == "completed"
                    and rrow["action_state"] in ("completed", "partial")
                    and rrow["action_error"] is None
                    and not has_active_grant
                )
                if is_settled_terminal and aid in self._settled_actions:
                    continue
                if not need_keep_audio:
                    retained_verified = True
                else:
                    try:
                        plan = resolve_pending_retention_plan(
                            conn,
                            self.service.cfg.library_root,
                            job_id=job_id,
                            resource_id=resource_id,
                            capture_id=capture_id,
                            expected_sha=committed_detail["expected_sha"],
                            expected_bytes=committed_detail["expected_bytes"],
                            expected_source_rel=committed_detail["expected_source_rel"],
                        )
                    except (MediaRetentionError, UnsafePathError, OSError):
                        retained_verified = False
                    else:
                        retained_verified = _has_verified_retained_audio(
                            conn,
                            self.service.cfg.library_root,
                            resource_id,
                            capture_id,
                            expected_sha=plan.target_sha,
                            expected_bytes=plan.target_bytes,
                            source_in_objects=bool(committed_detail["source_in_objects"]),
                        )
                # Preserve already-settled historical completed/partial actions cleanly.
                if is_settled_terminal and retained_verified:
                    self._settled_actions.add(aid)
                    continue
                final_state = _resolve_committed_final_state(conn, capture_id, evt_detail_json)
                if need_keep_audio:
                    try:
                        retained_ok = complete_pending_retention_for_job(
                            conn,
                            self.service.cfg.library_root,
                            job_id=job_id,
                            resource_id=resource_id,
                            capture_id=capture_id,
                            expected_sha=committed_detail["expected_sha"],
                            expected_bytes=committed_detail["expected_bytes"],
                            source_in_objects=bool(committed_detail["source_in_objects"]),
                            expected_source_rel=committed_detail["expected_source_rel"],
                        )
                    except (MediaRetentionError, sqlite3.Error, OSError):
                        retained_ok = False
                    if not retained_ok:
                        continue
                _finalize_recovered_asr_tx(
                    conn,
                    job_id=job_id,
                    action_id=aid,
                    resource_id=resource_id,
                    capture_id=capture_id,
                    final_state=final_state,
                    event_type="recovered_completed",
                    detail={"recovered_retention": need_keep_audio, "final_state": final_state},
                    allowed_from=("confirmed", "queued", "running", "partial", "failed"),
                    policy=self.service.policy,
                )
                _cleanup_temp_asr_dir(self.service.cfg.library_root, resource_id, job_id)
                _cleanup_capture_tmp_files(self.service.cfg.library_root, resource_id, capture_id)
                recovered += 1

            # Also reconcile actions left active after their execution job reached a terminal state.
            orphans = conn.execute(
                "SELECT a.action_id, a.resource_id, a.capture_id, a.execution_job_id, "
                "j.state AS job_state, j.last_error AS job_error "
                "FROM action_requests a JOIN jobs j ON j.job_id=a.execution_job_id "
                "WHERE a.state IN ('confirmed','queued','running') "
                "AND j.state IN ('completed','cancelled','retryable_failure','unavailable',"
                "'needs_file','needs_login','needs_client')"
            ).fetchall()
            for orph in orphans:
                aid = orph["action_id"]
                job_id = orph["execution_job_id"]
                job_state = orph["job_state"]
                unsettled_audio = _has_unsettled_retained_audio(
                    conn, self.service.cfg.library_root, job_id, orph["capture_id"]
                )
                if not unsettled_audio:
                    _cleanup_temp_asr_dir(
                        self.service.cfg.library_root, orph["resource_id"], job_id
                    )
                _cleanup_capture_tmp_files(
                    self.service.cfg.library_root, orph["resource_id"], orph["capture_id"]
                )
                if job_state == "completed":
                    if unsettled_audio:
                        continue
                    evt_orph = conn.execute(
                        "SELECT detail_json FROM action_events "
                        "WHERE action_id=? AND event_type='transcript_committed' "
                        "ORDER BY rowid DESC LIMIT 1",
                        (aid,),
                    ).fetchone()
                    final_state = _resolve_committed_final_state(
                        conn, orph["capture_id"], evt_orph["detail_json"] if evt_orph else None
                    )
                    _finalize_recovered_asr_tx(
                        conn,
                        job_id=job_id,
                        action_id=aid,
                        resource_id=orph["resource_id"],
                        capture_id=orph["capture_id"],
                        final_state=final_state,
                        event_type="recovered_completed",
                        detail={"job_state": "completed", "final_state": final_state},
                        allowed_from=active_action_states,
                        policy=self.service.policy,
                    )
                elif job_state == "cancelled":
                    grant_rows = conn.execute(
                        "SELECT grant_id FROM action_grants WHERE action_id=? AND state='active'",
                        (aid,),
                    ).fetchall()
                    for g_row in grant_rows:
                        _mark_grant(conn, g_row["grant_id"], "revoked")
                    _update_action(
                        conn,
                        aid,
                        "cancelled",
                        error_category=orph["job_error"] or "cancelled",
                        event_type="cancelled",
                        detail={"recovered_from_job": "cancelled"},
                        allowed_from=active_action_states,
                    )
                else:
                    committed_row = conn.execute(
                        "SELECT 1 FROM action_events "
                        "WHERE action_id=? AND event_type='transcript_committed' LIMIT 1",
                        (aid,),
                    ).fetchone()
                    grant_rows = conn.execute(
                        "SELECT grant_id FROM action_grants WHERE action_id=? AND state='active'",
                        (aid,),
                    ).fetchall()
                    if committed_row is not None:
                        for g_row in grant_rows:
                            _mark_grant(conn, g_row["grant_id"], "consumed")
                        _update_action(
                            conn,
                            aid,
                            "partial",
                            error_category=orph["job_error"] or job_state,
                            event_type="partial",
                            detail={"recovered_from_job": job_state, "transcript_committed": True},
                            allowed_from=active_action_states,
                        )
                    else:
                        for g_row in grant_rows:
                            _mark_grant(conn, g_row["grant_id"], "revoked")
                        _update_action(
                            conn,
                            aid,
                            "failed",
                            error_category=orph["job_error"] or job_state,
                            event_type="failed",
                            detail={"recovered_from_job": job_state},
                            allowed_from=active_action_states,
                        )
                recovered += 1
            _sweep_orphan_asr_media(conn, self.service.cfg.library_root)
        return recovered

    def _has_queued_asr_job(self) -> bool:
        """Lightweight RO check so idle polls execute 0 ``BEGIN IMMEDIATE`` write locks."""
        if hasattr(self.service, "search_connection"):
            try:
                with self.service.search_connection() as ro_conn:
                    persistent = bool(getattr(ro_conn, "_siftark_persistent_ro", False))
                    dv: int | None = None
                    if persistent:
                        dv = int(ro_conn.execute("PRAGMA data_version").fetchone()[0])
                        if self._idle_ro_dv.get(ro_conn) == dv:
                            return False
                    has_queued = (
                        ro_conn.execute(
                            "SELECT 1 FROM jobs WHERE kind='asr' AND state='queued' LIMIT 1"
                        ).fetchone()
                        is not None
                    )
                    if not has_queued:
                        if persistent and dv is not None:
                            self._idle_ro_dv[ro_conn] = dv
                        return False
                    if persistent:
                        self._idle_ro_dv.pop(ro_conn, None)
                    return True
            except sqlite3.Error:
                return True
        with self.service.catalog_connection() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM jobs WHERE kind='asr' AND state='queued' LIMIT 1"
                ).fetchone()
                is not None
            )

    def run_once(self) -> dict[str, Any] | None:
        if self._stop.is_set():
            return None
        if not self._has_queued_asr_job():
            return None
        with self.service.catalog_connection() as conn:
            queue = JobQueue(conn, PolicyEngine(self.service.policy))
            job = queue.claim("asr", self.owner, lease_seconds=self.lease_seconds)
            if job is None:
                return None
            job_id = job.job_id
            resource_id = job.resource_id
            capture_id = job.capture_id
            action = conn.execute(
                "SELECT * FROM action_requests WHERE execution_job_id=? LIMIT 1",
                (job_id,),
            ).fetchone()
            grant = (
                conn.execute(
                    "SELECT * FROM action_grants WHERE action_id=? "
                    "ORDER BY created_at DESC LIMIT 1",
                    (action["action_id"],),
                ).fetchone()
                if action is not None
                else None
            )
            target_row = conn.execute(
                "SELECT r.platform, c.adapter, c.adapter_revision "
                "FROM captures c JOIN resources r ON r.resource_id=c.resource_id "
                "WHERE c.resource_id=? AND c.capture_id=?",
                (resource_id, capture_id),
            ).fetchone()
            if (
                not resource_id
                or not capture_id
                or action is None
                or grant is None
                or target_row is None
            ):
                with suppress(Exception):
                    queue.transition(job_id, JobState.CANCELLED)
                    queue.release(job_id, self.owner)
                if action is not None:
                    _update_action(
                        conn,
                        action["action_id"],
                        "failed",
                        error_category="missing_grant",
                        event_type="failed",
                        detail={"reason": "missing_capture_scoped_grant"},
                    )
                return {"job_id": job_id, "state": "failed", "reason": "missing_grant"}

            action_id = action["action_id"]
            grant_id = grant["grant_id"]
            expected_fp = grant["endpoint_fingerprint"]
            grant_type = grant["grant_type"]
            keep_audio = bool(grant["keep_audio"])
            allow_audio_fetch = bool(grant["allow_audio_fetch"])
            target_platform = str(target_row["platform"] or "")
            effective_is_import = (
                target_row["adapter"] == "local_import"
                or target_row["adapter_revision"] == "manual"
            )

        policy_path = self.service.cfg.policy_path

        def _policy_disk_sig(path: Any) -> tuple[int, str] | None:
            if not path or not path.is_file():
                return None
            import hashlib

            data = path.read_bytes()
            return (len(data), hashlib.sha256(data).hexdigest())

        def _live_policy() -> Any:
            if not policy_path or not policy_path.is_file():
                raise AsrAborted("policy_missing", terminal_state="cancelled")
            disk_sig = _policy_disk_sig(policy_path)
            if disk_sig is None:
                raise AsrAborted("policy_missing", terminal_state="cancelled")
            loaded_sig = getattr(self.service, "_policy_disk_sig", None)
            if disk_sig != loaded_sig:
                try:
                    reloaded = load_policy(policy_path)
                except Exception as exc:  # noqa: BLE001 — fail closed on corrupt policy
                    raise AsrAborted("policy_invalid", terminal_state="cancelled") from exc
                self.service.policy = reloaded
                self.service.engine = PolicyEngine(reloaded)
                self.service._policy_disk_sig = disk_sig
                return reloaded
            return self.service.policy

        measured_duration_s: float | None = None

        def _check_live_duration(live_policy: Any, duration_s: float | None) -> None:
            if grant_type != "auto_policy" or duration_s is None:
                return
            limit_min = live_policy.auto_transcription.max_duration_minutes
            if limit_min is not None and duration_s > float(limit_min) * 60.0:
                raise AsrAborted("duration_exceeded", terminal_state="cancelled")

        stop_renew = threading.Event()

        def _renew_loop() -> None:
            while not stop_renew.wait(_RENEW_INTERVAL_S):
                with suppress(Exception), self.service.catalog_connection() as rc:
                    JobQueue(rc, PolicyEngine(self.service.policy)).renew_lease(
                        job_id, self.owner, lease_seconds=self.lease_seconds
                    )

        renewer = threading.Thread(target=_renew_loop, name=f"asr-lease-{job_id[:8]}", daemon=True)
        renewer.start()

        def preflight() -> None:
            if self._stop.is_set():
                raise AsrAborted("shutdown", terminal_state="cancelled")
            live_policy = _live_policy()
            if classify_asr_endpoint(live_policy.asr.endpoint) != "local":
                raise AsrAborted("endpoint_not_local", terminal_state="cancelled")
            if endpoint_fingerprint(live_policy.asr.endpoint) != expected_fp:
                raise AsrAborted("endpoint_changed", terminal_state="cancelled")
            try:
                check_asr_url(live_policy, live_policy.asr.endpoint, local_only=True)
            except (NetworkForbidden, ValueError) as exc:
                raise AsrAborted("endpoint_forbidden", terminal_state="cancelled") from exc
            # Use a short read-only SQLite connection so preflight checks called
            # inside deep_read never re-enter WriteCoordinator.session_guard().
            ro_uri = self.service.cfg.catalog_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(ro_uri, uri=True, timeout=3)) as cc:
                cc.row_factory = sqlite3.Row
                cc.execute("PRAGMA query_only=ON")
                act_row = cc.execute(
                    "SELECT state FROM action_requests WHERE action_id=?", (action_id,)
                ).fetchone()
                gr_row = cc.execute(
                    "SELECT state FROM action_grants WHERE grant_id=?", (grant_id,)
                ).fetchone()
            if act_row is None or act_row["state"] not in ("confirmed", "queued", "running"):
                raise AsrAborted("cancelled", terminal_state="cancelled")
            if gr_row is None or gr_row["state"] != "active":
                raise AsrAborted("grant_revoked", terminal_state="cancelled")
            _check_auto_policy(
                live_policy,
                grant_type=grant_type,
                expected_fp=expected_fp,
                keep_audio=keep_audio,
                allow_audio_fetch=allow_audio_fetch,
                target_platform=target_platform,
                effective_is_import=effective_is_import,
            )
            _check_live_duration(live_policy, measured_duration_s)

        def commit_guard(tx_conn: sqlite3.Connection) -> None:
            if self._stop.is_set():
                raise AsrAborted("shutdown", terminal_state="cancelled")
            live_policy = _live_policy()
            if classify_asr_endpoint(live_policy.asr.endpoint) != "local":
                raise AsrAborted("endpoint_not_local", terminal_state="cancelled")
            if endpoint_fingerprint(live_policy.asr.endpoint) != expected_fp:
                raise AsrAborted("endpoint_changed", terminal_state="cancelled")
            try:
                check_asr_url(live_policy, live_policy.asr.endpoint, local_only=True)
            except (NetworkForbidden, ValueError) as exc:
                raise AsrAborted("endpoint_forbidden", terminal_state="cancelled") from exc
            job_row = tx_conn.execute(
                "SELECT state, owner FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            act_row = tx_conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (action_id,)
            ).fetchone()
            gr_row = tx_conn.execute(
                "SELECT state FROM action_grants WHERE grant_id=?", (grant_id,)
            ).fetchone()
            if (
                job_row is None
                or job_row["state"] != "processing"
                or job_row["owner"] != self.owner
            ):
                raise AsrAborted("cancelled", terminal_state="cancelled")
            if act_row is None or act_row["state"] != "running":
                raise AsrAborted("cancelled", terminal_state="cancelled")
            if gr_row is None or gr_row["state"] != "active":
                raise AsrAborted("grant_revoked", terminal_state="cancelled")
            _check_auto_policy(
                live_policy,
                grant_type=grant_type,
                expected_fp=expected_fp,
                keep_audio=keep_audio,
                allow_audio_fetch=allow_audio_fetch,
                target_platform=target_platform,
                effective_is_import=effective_is_import,
            )
            _check_live_duration(live_policy, measured_duration_s)

        def duration_check(actual_duration_s: float) -> None:
            nonlocal measured_duration_s
            measured_duration_s = actual_duration_s
            _check_live_duration(_live_policy(), measured_duration_s)

        active_states = ("confirmed", "queued", "running")
        atomic_finalized = False

        def finalize_in_tx(
            tx_conn: sqlite3.Connection,
            missing_items: tuple[str, ...],
            documents_n: int,
            keep_media_pending: bool,
            expected_audio: dict[str, object] | None = None,
        ) -> None:
            nonlocal atomic_finalized
            marks = ",".join("?" for _ in active_states)
            still_active = tx_conn.execute(
                f"SELECT 1 FROM action_requests WHERE action_id=? AND state IN ({marks})",
                (action_id, *active_states),
            ).fetchone()
            if still_active is None:
                raise AsrAborted("cancelled", terminal_state="cancelled")
            stamp = utc_now_iso()
            tx_conn.execute(
                "UPDATE action_grants SET state='consumed', consumed_at=? "
                "WHERE grant_id=? AND state='active'",
                (stamp, grant_id),
            )
            include_summary, summary_perms = _asr_summary_scope(
                tx_conn, job_id, self.service.policy
            )
            finalize_content_ready(
                tx_conn,
                self.service.cfg.library_root,
                resource_id,
                capture_id,
                policy=self.service.policy,
                include_summary=include_summary,
                summary_permissions_json=summary_perms,
            )
            has_missing_span = _has_asr_partial_missing(missing_items)
            final_action_state = "partial" if has_missing_span else "completed"
            if keep_media_pending:
                commit_detail: dict[str, object] = {
                    "documents_n": documents_n,
                    "keep_audio": keep_audio,
                    "missing": list(missing_items),
                    "final_state": final_action_state,
                }
                if keep_audio and expected_audio:
                    commit_detail["expected_audio"] = expected_audio
                _append_event(
                    tx_conn,
                    action_id,
                    "transcript_committed",
                    "asr_worker",
                    commit_detail,
                )
                return
            tx_conn.execute(
                "UPDATE jobs SET state='completed', owner=NULL, lease_expires_at=NULL, "
                "updated_at=? WHERE job_id=?",
                (stamp, job_id),
            )
            cur = tx_conn.execute(
                f"UPDATE action_requests SET state=?, error_category=NULL, updated_at=? "
                f"WHERE action_id=? AND state IN ({marks})",
                (final_action_state, stamp, action_id, *active_states),
            )
            if cur.rowcount == 0:
                raise AsrAborted("cancelled", terminal_state="cancelled")
            _append_event(
                tx_conn,
                action_id,
                final_action_state,
                "asr_worker",
                {
                    "documents_n": documents_n,
                    "missing": list(missing_items),
                    "keep_audio": keep_audio,
                },
            )
            atomic_finalized = True

        def progress(stage: str, detail: dict[str, object]) -> None:
            with suppress(Exception), self.service.catalog_connection() as pc:
                pc.execute("BEGIN IMMEDIATE")
                _append_event(pc, action_id, stage, "asr_worker", detail)
                pc.execute(
                    "UPDATE action_requests SET updated_at=? WHERE action_id=?",
                    (utc_now_iso(), action_id),
                )
                pc.commit()

        try:
            preflight()
            with self.service.catalog_connection() as cc:
                if not _update_action(
                    cc,
                    action_id,
                    "running",
                    event_type="running",
                    detail={"job_id": job_id, "capture_id": capture_id},
                    allowed_from=("confirmed", "queued"),
                ):
                    raise AsrAborted("cancelled", terminal_state="cancelled")
            provider = (
                self.provider_factory(self.service.policy)
                if self.provider_factory is not None
                else None
            )
            outcome = self.service.deep_read(
                resource_id,
                provider=provider,
                capture_id=capture_id,
                job_id=job_id,
                preflight_check=preflight,
                commit_guard=commit_guard,
                finalize_in_tx=finalize_in_tx,
                progress_cb=progress,
                temporary_audio=(not keep_audio and allow_audio_fetch),
                allow_audio_fetch=allow_audio_fetch,
                max_duration_s=None,
                duration_check=(duration_check if grant_type == "auto_policy" else None),
                local_only=True,
            )
            if outcome.state == "completed" and atomic_finalized:
                if self.on_done is not None:
                    self.on_done(resource_id)
                return {
                    "job_id": job_id,
                    "action_id": action_id,
                    "state": outcome.state,
                    "error_category": outcome.error_category,
                }
            with self.service.catalog_connection() as cc:
                queue = JobQueue(cc, PolicyEngine(self.service.policy))
                queue.release(job_id, self.owner)
                if outcome.state == "completed":
                    final_action_state = (
                        "partial" if _has_asr_partial_missing(outcome.missing) else "completed"
                    )
                    _mark_grant(cc, grant_id, "consumed")
                    _update_action(
                        cc,
                        action_id,
                        final_action_state,
                        event_type=final_action_state,
                        detail={
                            "documents_n": outcome.documents_n,
                            "missing": list(outcome.missing),
                            "keep_audio": keep_audio,
                        },
                        allowed_from=active_states,
                    )
                    include_summary, summary_perms = _asr_summary_scope(
                        cc, job_id, self.service.policy
                    )
                    finalize_content_ready(
                        cc,
                        self.service.cfg.library_root,
                        resource_id,
                        capture_id,
                        policy=self.service.policy,
                        include_summary=include_summary,
                        summary_permissions_json=summary_perms,
                    )
                    if self.on_done is not None:
                        self.on_done(resource_id)
                elif outcome.state == "cancelled":
                    _mark_grant(cc, grant_id, "revoked")
                    _update_action(
                        cc,
                        action_id,
                        "cancelled",
                        error_category=outcome.error_category or "cancelled",
                        event_type="cancelled",
                        detail={"reason": outcome.error_category or "cancelled"},
                        allowed_from=active_states,
                    )
                else:
                    if outcome.documents_n > 0:
                        _mark_grant(cc, grant_id, "consumed")
                        _update_action(
                            cc,
                            action_id,
                            "partial",
                            error_category=outcome.error_category or outcome.state,
                            event_type="partial",
                            detail={
                                "job_state": outcome.state,
                                "error_category": outcome.error_category,
                                "transcript_saved": True,
                            },
                            allowed_from=active_states,
                        )
                    else:
                        _mark_grant(cc, grant_id, "revoked")
                        _update_action(
                            cc,
                            action_id,
                            "failed",
                            error_category=outcome.error_category or outcome.state,
                            event_type="failed",
                            detail={
                                "job_state": outcome.state,
                                "error_category": outcome.error_category,
                            },
                            allowed_from=active_states,
                        )
            return {
                "job_id": job_id,
                "action_id": action_id,
                "state": outcome.state,
                "error_category": outcome.error_category,
            }
        except AsrAborted as exc:
            with suppress(Exception), self.service.catalog_connection() as cc:
                queue = JobQueue(cc, PolicyEngine(self.service.policy))
                cur = queue.get(job_id)
                if cur is not None and cur.state is not JobState.CANCELLED:
                    with suppress(Exception):
                        queue.transition(job_id, JobState.CANCELLED)
                queue.release(job_id, self.owner)
                _mark_grant(cc, grant_id, "revoked")
                _update_action(
                    cc,
                    action_id,
                    "cancelled",
                    error_category=exc.reason,
                    event_type="cancelled",
                    detail={"reason": exc.reason},
                    allowed_from=active_states,
                )
            return {
                "job_id": job_id,
                "action_id": action_id,
                "state": "cancelled",
                "reason": exc.reason,
            }
        except Exception as exc:
            log.warning("asr worker failed (%s)", type(exc).__name__)
            with suppress(Exception), self.service.catalog_connection() as cc:
                queue = JobQueue(cc, PolicyEngine(self.service.policy))
                cur = queue.get(job_id)
                if cur is not None and cur.state not in (
                    JobState.CANCELLED,
                    JobState.COMPLETED,
                ):
                    with suppress(Exception):
                        queue.transition(
                            job_id, JobState.RETRYABLE_FAILURE, error_category="internal_error"
                        )
                queue.release(job_id, self.owner)
                if _has_committed_transcript(cc, action_id, capture_id):
                    _mark_grant(cc, grant_id, "consumed")
                    _update_action(
                        cc,
                        action_id,
                        "partial",
                        error_category="internal_error",
                        event_type="partial",
                        detail={"error_category": "internal_error", "transcript_committed": True},
                        allowed_from=active_states,
                    )
                else:
                    _mark_grant(cc, grant_id, "revoked")
                    _update_action(
                        cc,
                        action_id,
                        "failed",
                        error_category="internal_error",
                        event_type="failed",
                        detail={"error_category": "internal_error"},
                        allowed_from=active_states,
                    )
            return {
                "job_id": job_id,
                "action_id": action_id,
                "state": "failed",
                "reason": "internal_error",
            }
        finally:
            stop_renew.set()
            renewer.join(timeout=2.0)


class DesktopAsrLoop:
    """Single-concurrency background loop for local ASR jobs."""

    def __init__(
        self,
        service: Any,
        *,
        on_done: Callable[[str | None], None] | None = None,
        is_paused: Callable[[], bool] | None = None,
        poll_interval: float = 5.0,
    ) -> None:
        self.service = service
        self.worker = AsrWorker(service, on_done=on_done)
        self._is_paused = is_paused
        self._poll_interval = poll_interval
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._paused = False
        self._busy = False
        self._thread: threading.Thread | None = None

    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def paused(self) -> bool:
        with self._lock:
            return self._paused or bool(self._is_paused is not None and self._is_paused())

    def pause_and_drain(self, timeout: float = 30.0) -> bool:
        """Pause new ASR iterations and wait for any active ASR iteration to drain."""
        with self._cond:
            self._paused = True
            deadline = time.monotonic() + max(0.0, float(timeout))
            while self._busy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def resume(self) -> None:
        """Resume ASR loop iterations after ``pause_and_drain``."""
        with self._cond:
            self._paused = False
            self._cond.notify_all()
        self._wake.set()

    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def start(self) -> None:
        with self._lock:
            if self.running():
                return
            self._stop.clear()
            self.worker = AsrWorker(self.service, on_done=self.worker.on_done)
            self._thread = threading.Thread(target=self._loop, name="clip-desktop-asr", daemon=True)
            self._thread.start()
        self.kick()

    def kick(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self.worker.stop()
        with self._cond:
            self._cond.notify_all()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    def _loop(self) -> None:
        with suppress(Exception):
            self.worker.recover_interrupted()
        while not self._stop.is_set():
            self._wake.wait(self._poll_interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            with self._cond:
                if self._paused or (self._is_paused is not None and self._is_paused()):
                    continue
                self._busy = True
            try:
                with suppress(Exception):
                    self.worker.recover_interrupted()
                ran = self.worker.run_once()
                if ran is not None and not self._stop.is_set():
                    self._wake.set()
            except Exception as exc:
                log.warning("desktop asr loop failed (%s)", type(exc).__name__)
            finally:
                with self._cond:
                    self._busy = False
                    self._cond.notify_all()
