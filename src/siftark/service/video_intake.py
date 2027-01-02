"""Lightweight video-ingest queue intake and scoped background capture execution.

Browser Native Messaging v4 ``video_ingest`` clips never run yt-dlp or download
covers synchronously on the stdio pipe, and never scrape visible DOM chrome.
Instead, ``save_video_ingest`` atomically registers or reuses the canonical
``(platform, native_id, part_id)`` resource on an existing v9 catalog, attaches
tags/notes, records non-PII delivery and background-job markers in
``catalog_meta``, and enqueues ``jobs(kind='capture', state='queued')`` for the
dedicated concurrency-1 capture lane in ``DesktopStages``.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing
from typing import Any

from siftark.adapters.capture import CaptureOutcome
from siftark.catalog import MIGRATIONS, current_version
from siftark.identity import CanonicalIdentity, UrlIdentity, parse
from siftark.identity.public import public_link
from siftark.jobs import JobQueue, JobRow, JobState, new_ulid
from siftark.jobs.queue import LeaseLostError, utc_now_iso
from siftark.jobs.states import RUNNING_STATES, is_duplicate_marker
from siftark.plugins import get_platform_plugin
from siftark.policy import PolicyEngine, load_policy
from siftark.service import notes, organize
from siftark.service.backup import browser_write_window
from siftark.service.browser_clips import _existing
from siftark.service.browser_records import CLIP_TAG, VideoIngestClip, canonicalize_clip_url
from siftark.service.config import LibraryConfig
from siftark.service.resource_state import is_video_resource
from siftark.service.stages import finalize_content_ready
from siftark.service.video_metadata import (
    canonical_source_url,
    clean_video_title,
    is_dirty_video_title,
)

__all__ = [
    "BG_CAPTURE_JOB_PREFIX",
    "BROWSER_DELIVERY_PREFIX",
    "claim_bg_capture_job",
    "clear_bg_capture_job",
    "enqueue_video_reparse",
    "is_bg_capture_job",
    "list_bg_capture_job_ids",
    "run_bg_capture_job",
    "save_video_ingest",
]

BG_CAPTURE_JOB_PREFIX = "bg_capture_job:"
BROWSER_DELIVERY_PREFIX = "browser_delivery:"

_STANDARD_TRANSCRIPT_ARTIFACTS = ("subtitle_raw", "transcript_raw", "transcript_readable")
_BG_INTERMEDIATE_STATES = ("probing", "metadata_saved", "content_saved", "processing")
_TRANSCRIPT_ORIGINS = ("manual_subtitle", "ai_subtitle", "asr")


def _canonical_source_url(raw_url: str, key: CanonicalIdentity) -> str:
    return canonical_source_url(raw_url, key)


def _capture_accepts_expected_owner(fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "expected_owner" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _has_standard_video_transcript(db: sqlite3.Connection, resource_id: str) -> bool:
    """Return True if any capture holds real subtitle/ASR transcript evidence."""
    art_marks = ",".join("?" for _ in _STANDARD_TRANSCRIPT_ARTIFACTS)
    orig_marks = ",".join("?" for _ in _TRANSCRIPT_ORIGINS)
    rows = db.execute(
        "SELECT capture_id, coverage_mode FROM captures "
        "WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC",
        (resource_id,),
    ).fetchall()
    for row in rows:
        cid = row["capture_id"]
        has_tx_doc = db.execute(
            f"SELECT 1 FROM documents WHERE capture_id=? AND origin IN ({orig_marks}) "
            "AND TRIM(text)<>'' LIMIT 1",
            (cid, *_TRANSCRIPT_ORIGINS),
        ).fetchone()
        if has_tx_doc is not None:
            return True
        if row["coverage_mode"] in ("platform_subtitle", "local_transcript"):
            has_doc = db.execute(
                "SELECT 1 FROM documents WHERE capture_id=? AND TRIM(text)<>'' LIMIT 1",
                (cid,),
            ).fetchone()
            if has_doc is not None:
                return True
        has_art = db.execute(
            f"SELECT 1 FROM artifacts WHERE capture_id=? AND kind IN ({art_marks}) LIMIT 1",
            (cid, *_STANDARD_TRANSCRIPT_ARTIFACTS),
        ).fetchone()
        if has_art is not None:
            return True
    return False


def _active_capture_job(db: sqlite3.Connection, resource_id: str) -> sqlite3.Row | None:
    running_vals = tuple(s.value for s in RUNNING_STATES)
    marks = ",".join("?" for _ in running_vals)
    return db.execute(
        f"SELECT job_id, state, owner, lease_expires_at FROM jobs "
        f"WHERE resource_id=? AND kind='capture' AND state IN ({marks}) "
        f"ORDER BY created_at DESC, job_id DESC LIMIT 1",
        (resource_id, *running_vals),
    ).fetchone()


def is_bg_capture_job(conn: sqlite3.Connection, job_id: str) -> bool:
    """Return True iff ``job_id`` carries a ``bg_capture_job:<job_id>`` catalog marker."""
    row = conn.execute(
        "SELECT 1 FROM catalog_meta WHERE key = ?",
        (f"{BG_CAPTURE_JOB_PREFIX}{job_id}",),
    ).fetchone()
    return row is not None


def list_bg_capture_job_ids(
    conn: sqlite3.Connection, *, limit: int = 50, now: str | None = None
) -> list[str]:
    """Return queued or stale-lease intermediate background capture job IDs in FIFO order."""
    cap = max(1, min(int(limit), 200))
    now_iso = now if now is not None else utc_now_iso()
    mid_marks = ",".join("?" for _ in _BG_INTERMEDIATE_STATES)
    rows = conn.execute(
        "SELECT j.job_id FROM jobs j "
        "JOIN catalog_meta m ON m.key = ? || j.job_id "
        "WHERE j.kind = 'capture' AND ("
        "  j.state = 'queued' "
        f"  OR (j.state IN ({mid_marks}) AND "
        "      (j.lease_expires_at IS NULL OR j.lease_expires_at < ?))"
        ") ORDER BY j.created_at, j.job_id LIMIT ?",
        (BG_CAPTURE_JOB_PREFIX, *_BG_INTERMEDIATE_STATES, now_iso, cap),
    ).fetchall()
    return [str(r["job_id"]) for r in rows]


def clear_bg_capture_job(conn: sqlite3.Connection, job_id: str) -> None:
    """Remove ``bg_capture_job:<job_id>`` once the job leaves active capture states."""
    conn.execute("DELETE FROM catalog_meta WHERE key = ?", (f"{BG_CAPTURE_JOB_PREFIX}{job_id}",))


def _recover_stale_bg_state_in_tx(
    conn: sqlite3.Connection, row: sqlite3.Row
) -> tuple[str, str | None] | None:
    """Transition a stale-lease intermediate bg capture job back to ``queued`` or terminal."""
    from siftark.jobs.states import transition as check_transition

    jid = str(row["job_id"])
    state = str(row["state"])
    attempts = int(row["attempts"] or 0)
    max_attempts = int(row["max_attempts"] or 3)
    if state == JobState.PROBING.value:
        check_transition(JobState.PROBING, JobState.QUEUED)
        conn.execute(
            "UPDATE jobs SET state='queued', owner=NULL, lease_expires_at=NULL, "
            "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
            (jid,),
        )
        return ("queued", None)
    if state in _BG_INTERMEDIATE_STATES:
        new_attempts = attempts + 1
        if new_attempts >= max_attempts:
            check_transition(state, JobState.UNAVAILABLE)
            conn.execute(
                "UPDATE jobs SET state='unavailable', last_error='internal_error', "
                "attempts=?, owner=NULL, lease_expires_at=NULL, "
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
                (new_attempts, jid),
            )
            clear_bg_capture_job(conn, jid)
            return None
        check_transition(state, JobState.RETRYABLE_FAILURE)
        check_transition(JobState.RETRYABLE_FAILURE, JobState.QUEUED)
        conn.execute(
            "UPDATE jobs SET state='queued', last_error='internal_error', "
            "attempts=?, owner=NULL, lease_expires_at=NULL, "
            "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
            (new_attempts, jid),
        )
        return ("queued", "internal_error")
    return None


def claim_bg_capture_job(
    conn: sqlite3.Connection,
    queue: JobQueue,
    owner: str,
    *,
    lease_seconds: float = 300.0,
    now: str | None = None,
) -> JobRow | None:
    """Atomically claim ONE queued (or stale-lease intermediate) ``bg_capture_job:`` job.

    Never performs an unscoped ``claim("capture")`` so foreground/manual capture
    jobs are untouched by the background capture lane.
    """
    from siftark.jobs.queue import _lease_expiry, _row_to_job

    if conn.in_transaction:
        raise RuntimeError("claim_bg_capture_job requires no active transaction")
    now_iso = now if now is not None else utc_now_iso()
    expires = _lease_expiry(now_iso, lease_seconds)
    mid_marks = ",".join("?" for _ in _BG_INTERMEDIATE_STATES)
    conn.execute("BEGIN IMMEDIATE")
    try:
        candidates = conn.execute(
            "SELECT j.job_id, j.state, j.attempts, j.max_attempts FROM jobs j "
            "JOIN catalog_meta m ON m.key = ? || j.job_id "
            "WHERE j.kind='capture' AND ("
            "  (j.state='queued' AND "
            "   (j.owner IS NULL OR j.owner=? OR j.lease_expires_at IS NULL "
            "    OR j.lease_expires_at < ?)) "
            f"  OR (j.state IN ({mid_marks}) AND "
            "      (j.lease_expires_at IS NULL OR j.lease_expires_at < ?))"
            ") ORDER BY j.created_at, j.job_id LIMIT 20",
            (BG_CAPTURE_JOB_PREFIX, owner, now_iso, *_BG_INTERMEDIATE_STATES, now_iso),
        ).fetchall()
        for cand in candidates:
            jid = str(cand["job_id"])
            if str(cand["state"]) in _BG_INTERMEDIATE_STATES:
                recovered = _recover_stale_bg_state_in_tx(conn, cand)
                if recovered is None:
                    continue
            cur = conn.execute(
                "UPDATE jobs SET owner=?, lease_expires_at=?, "
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE job_id=? AND state='queued' AND kind='capture' "
                "AND (owner IS NULL OR owner=? OR lease_expires_at IS NULL "
                "     OR lease_expires_at < ?)",
                (owner, expires, jid, owner, now_iso),
            )
            if cur.rowcount == 1:
                row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
                conn.commit()
                if row is not None:
                    return _row_to_job(row)
                return None
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    del queue  # kept for call-site parity with JobQueue.claim
    return None


def save_video_ingest(
    cfg: LibraryConfig,
    clip: VideoIngestClip,
) -> tuple[str, dict[str, Any]]:
    """Atomically enqueue a browser ``video_ingest`` clip on an existing v9 catalog.

    Never creates or migrates catalogs, never downloads video/cover bytes, and
    never persists the raw request payload.
    """
    policy = load_policy(cfg.policy_path)
    engine = PolicyEngine(policy)
    raw_url = canonicalize_clip_url(clip.url)
    identity = parse(raw_url)
    key = identity.identity
    source = _canonical_source_url(raw_url, key)
    if not public_link(source):
        raise ValueError("invalid source")
    cleaned_title = clean_video_title(clip.title, platform=key.platform, url=source)
    delivery_key = f"{BROWSER_DELIVERY_PREFIX}{clip.delivery_id}"

    uri = cfg.catalog_path.resolve().as_uri() + "?mode=rw"
    with browser_write_window(cfg.library_root, timeout=3), closing(
        sqlite3.connect(uri, uri=True, timeout=3)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if current_version(db) != max(MIGRATIONS):
            return "not_ready", {
                "saved_as": "video_ingest",
                "queued_capture": False,
                "images_saved": 0,
                "images_failed": 0,
            }
        db.execute("BEGIN IMMEDIATE")
        try:
            existing = _existing(db, identity)
            if existing and existing["removed_at"]:
                db.rollback()
                return "removed", {
                    "saved_as": "video_ingest",
                    "queued_capture": False,
                    "images_saved": 0,
                    "images_failed": 0,
                }
            delivery_row = db.execute(
                "SELECT value FROM catalog_meta WHERE key = ?", (delivery_key,)
            ).fetchone()
            if delivery_row is not None:
                note_created = False
                if existing is not None:
                    rid = str(existing["resource_id"])
                    organize.add_tag(db, rid, CLIP_TAG)
                    for tag in clip.tags:
                        if tag != CLIP_TAG:
                            organize.add_tag(db, rid, tag)
                    note = notes.attach_note(db, rid, clip.note)
                    note_created = bool(note and note.created)
                db.commit()
                return (
                    "annotated" if note_created else "exists",
                    {
                        "saved_as": "video_ingest",
                        "queued_capture": False,
                        "images_saved": 0,
                        "images_failed": 0,
                    },
                )

            created_resource = existing is None
            rid = str(existing["resource_id"]) if existing else new_ulid()
            if created_resource:
                db.execute(
                    """INSERT INTO resources
                       (resource_id,platform,native_id,part_id,content_type,title)
                       VALUES (?,?,?,?,?,?)""",
                    (rid, *key.dedup_key(), "video", cleaned_title),
                )
            else:
                res_row = db.execute(
                    "SELECT content_type, title FROM resources WHERE resource_id=?",
                    (rid,),
                ).fetchone()
                cur_ctype = res_row["content_type"] if res_row else "unknown"
                cur_title = res_row["title"] if res_row else None
                if cur_ctype != "video" and (
                    cur_ctype in (None, "", "unknown", "article")
                    and is_video_resource(None, key.platform)
                    or is_video_resource(cur_ctype, key.platform)
                ):
                    db.execute(
                        "UPDATE resources SET content_type='video' WHERE resource_id=?",
                        (rid,),
                    )
                if cleaned_title and is_dirty_video_title(
                    cur_title, cleaned_title, platform=key.platform, url=source
                ):
                    db.execute(
                        "UPDATE resources SET title=? WHERE resource_id=?",
                        (cleaned_title, rid),
                    )

            organize.add_tag(db, rid, CLIP_TAG)
            for tag in clip.tags:
                if tag != CLIP_TAG:
                    organize.add_tag(db, rid, tag)
            note = notes.attach_note(db, rid, clip.note)
            note_created = bool(note and note.created)

            active_job = _active_capture_job(db, rid)
            already_ready = not created_resource and _has_standard_video_transcript(db, rid)
            now_iso = utc_now_iso()

            if active_job is not None or already_ready:
                marker = {
                    "source": "browser",
                    "delivery_id": clip.delivery_id,
                    "queued_at": now_iso,
                    "status": "exists",
                }
                db.execute(
                    "INSERT INTO catalog_meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO NOTHING",
                    (delivery_key, json.dumps(marker, separators=(",", ":"))),
                )
                db.commit()
                return (
                    "annotated" if note_created else "exists",
                    {
                        "saved_as": "video_ingest",
                        "queued_capture": False,
                        "images_saved": 0,
                        "images_failed": 0,
                    },
                )

            # S1: Never enqueue generic webpage scraping when no video plugin matches.
            if key.platform == "web":
                queue = JobQueue(db, engine)
                perms_json = json.dumps(engine.effective_permissions(None).to_json())
                job_id = queue.enqueue_kind_in_tx(
                    rid,
                    kind="capture",
                    permissions_json=perms_json,
                    state=JobState.NEEDS_CLIENT,
                )
                db.execute(
                    "UPDATE jobs SET last_error='needs_client' WHERE job_id=?", (job_id,)
                )
                delivery_meta = {
                    "source": "browser",
                    "delivery_id": clip.delivery_id,
                    "queued_at": now_iso,
                    "job_id": job_id,
                    "status": "needs_client",
                }
                db.execute(
                    "INSERT INTO catalog_meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO NOTHING",
                    (delivery_key, json.dumps(delivery_meta, separators=(",", ":"))),
                )
                db.commit()
                return (
                    "saved",
                    {
                        "saved_as": "video_ingest",
                        "queued_capture": False,
                        "images_saved": 0,
                        "images_failed": 0,
                    },
                )

            queue = JobQueue(db, engine)
            perms_json = json.dumps(engine.effective_permissions(None).to_json())
            job_id = queue.enqueue_kind_in_tx(
                rid,
                kind="capture",
                permissions_json=perms_json,
                state=JobState.QUEUED,
            )
            bg_meta = {
                "source": "browser",
                "delivery_id": clip.delivery_id,
                "queued_at": now_iso,
                "has_cover_preview": bool(clip.cover_preview_url),
            }
            delivery_meta = {
                "source": "browser",
                "delivery_id": clip.delivery_id,
                "queued_at": now_iso,
                "job_id": job_id,
            }
            db.execute(
                "INSERT INTO catalog_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    f"{BG_CAPTURE_JOB_PREFIX}{job_id}",
                    json.dumps(bg_meta, separators=(",", ":")),
                ),
            )
            db.execute(
                "INSERT INTO catalog_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO NOTHING",
                (delivery_key, json.dumps(delivery_meta, separators=(",", ":"))),
            )
            db.commit()
            return (
                "saved",
                {
                    "saved_as": "video_ingest",
                    "queued_capture": True,
                    "images_saved": 0,
                    "images_failed": 0,
                },
            )
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise


def enqueue_video_reparse(
    service: Any,
    resource_id: str,
    *,
    kick: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Queue a background video capture upgrade/reparse for an existing video resource."""
    with service.catalog_connection() as conn:
        queue = JobQueue(conn, PolicyEngine(service.policy))
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT r.platform, r.native_id, r.part_id, r.content_type, s.removed_at "
                "FROM resources r LEFT JOIN resource_user_state s USING(resource_id) "
                "WHERE r.resource_id=?",
                (resource_id,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return {
                    "ok": False,
                    "status": "not_found",
                    "resource_id": resource_id,
                    "queued_capture": False,
                }
            if row["removed_at"]:
                conn.rollback()
                return {
                    "ok": False,
                    "status": "removed",
                    "resource_id": resource_id,
                    "queued_capture": False,
                }
            if not is_video_resource(row["content_type"], row["platform"]):
                conn.rollback()
                return {
                    "ok": False,
                    "status": "not_video",
                    "resource_id": resource_id,
                    "queued_capture": False,
                }
            active = _active_capture_job(conn, resource_id)
            if active is not None:
                conn.commit()
                return {
                    "ok": True,
                    "status": "already_queued",
                    "resource_id": resource_id,
                    "job_id": str(active["job_id"]),
                    "queued_capture": True,
                }
            perms_json = json.dumps(
                PolicyEngine(service.policy).effective_permissions(None).to_json()
            )
            job_id = queue.enqueue_kind_in_tx(
                resource_id,
                kind="capture",
                permissions_json=perms_json,
                state=JobState.QUEUED,
            )
            conn.execute(
                "INSERT INTO catalog_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    f"{BG_CAPTURE_JOB_PREFIX}{job_id}",
                    json.dumps(
                        {"source": "reparse", "queued_at": utc_now_iso()},
                        separators=(",", ":"),
                    ),
                ),
            )
            conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    if kick is not None:
        kick()
    return {
        "ok": True,
        "status": "queued",
        "resource_id": resource_id,
        "job_id": job_id,
        "queued_capture": True,
    }


def run_bg_capture_job(
    service: Any,
    *,
    owner: str,
    lease_seconds: float = 300.0,
) -> dict[str, Any] | None:
    """Claim and execute ONE background-queued video capture job, if present."""
    with service.catalog_connection() as conn:
        queue = JobQueue(conn, PolicyEngine(service.policy))
        job = claim_bg_capture_job(conn, queue, owner, lease_seconds=lease_seconds)
    if job is None or job.resource_id is None:
        return None
    job_id = job.job_id
    resource_id = job.resource_id
    outcome_state: JobState | None = None
    capture_id: str | None = None
    error_category: str | None = None
    superseded = False
    try:
        with service.catalog_connection() as conn:
            res_row = conn.execute(
                "SELECT platform, native_id, part_id FROM resources WHERE resource_id=?",
                (resource_id,),
            ).fetchone()
            cap_row = conn.execute(
                "SELECT submitted_url FROM captures WHERE resource_id=? "
                "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                (resource_id,),
            ).fetchone()
        if res_row is None:
            with service.catalog_connection() as conn:
                q = JobQueue(conn, PolicyEngine(service.policy))
                cur = q.get(job_id)
                if cur is not None and cur.state is JobState.QUEUED and cur.owner == owner:
                    q.transition(
                        job_id,
                        JobState.UNAVAILABLE,
                        error_category="upstream_gone",
                        expected_owner=owner,
                    )
                    conn.execute("BEGIN IMMEDIATE")
                    clear_bg_capture_job(conn, job_id)
                    conn.commit()
                else:
                    superseded = True
            return {"job_id": job_id, "resource_id": resource_id, "state": "unavailable"}

        platform = str(res_row["platform"])
        native_id = str(res_row["native_id"])
        part_id = res_row["part_id"]
        submitted = (
            str(cap_row["submitted_url"])
            if cap_row is not None and cap_row["submitted_url"]
            else native_id
        )
        canonical = _canonical_source_url(
            submitted,
            CanonicalIdentity(platform=platform, native_id=native_id, part_id=part_id, extra={}),
        )
        identity = UrlIdentity(
            submitted_url=canonical,
            resolved_page_url=None,
            identity=CanonicalIdentity(
                platform=platform, native_id=native_id, part_id=part_id, extra={}
            ),
        )
        # S1: If no dedicated video adapter exists (generic web), keep needs_client
        # rather than scraping webpage HTML chrome.
        if platform == "web":
            with service.catalog_connection() as conn:
                q = JobQueue(conn, PolicyEngine(service.policy))
                cur = q.get(job_id)
                if cur is not None and cur.state is JobState.QUEUED and cur.owner == owner:
                    q.transition(
                        job_id,
                        JobState.NEEDS_CLIENT,
                        error_category="needs_client",
                        expected_owner=owner,
                    )
                    conn.execute("BEGIN IMMEDIATE")
                    clear_bg_capture_job(conn, job_id)
                    conn.commit()
                else:
                    superseded = True
            return {
                "job_id": job_id,
                "resource_id": resource_id,
                "state": "needs_client",
                "error_category": "needs_client",
            }
        # Preflight lease ownership in a short session, then release WriteCoordinator
        # BEFORE invoking external yt-dlp / plugin capture I/O.
        with service._session() as (_conn, queue):  # noqa: SLF001 — short preflight session
            cur_job = queue.get(job_id)
        if cur_job is None or cur_job.state is not JobState.QUEUED or cur_job.owner != owner:
            superseded = True
            return {"job_id": job_id, "resource_id": resource_id, "state": "superseded"}

        # Heartbeat lease renewal while long external video capture I/O runs.
        stop_renew = threading.Event()
        renew_interval = max(min(float(lease_seconds) / 3.0, 60.0), 0.05)

        def _renew_loop() -> None:
            while not stop_renew.wait(renew_interval):
                try:
                    with service.catalog_connection() as rc:
                        ok = JobQueue(rc, PolicyEngine(service.policy)).renew_lease(
                            job_id,
                            owner,
                            lease_seconds=lease_seconds,
                            require_state=None,
                        )
                    if not ok:
                        return
                except Exception:  # noqa: BLE001 — best-effort lease heartbeat
                    continue

        renewer = threading.Thread(
            target=_renew_loop,
            name=f"cap-lease-{job_id[-6:]}",
            daemon=True,
        )
        renewer.start()
        try:
            if platform == "youtube":
                outcome = service._run_youtube_capture(  # noqa: SLF001
                    job_id, identity, expected_owner=owner
                )
            else:
                plugin = get_platform_plugin(platform)
                if plugin is not None and plugin.capture is not None:
                    if _capture_accepts_expected_owner(plugin.capture):
                        outcome = plugin.capture(
                            service, job_id, identity, expected_owner=owner
                        )
                    else:
                        outcome = plugin.capture(service, job_id, identity)
                else:
                    try:
                        with service._session() as (_conn, queue):  # noqa: SLF001
                            queue.transition(
                                job_id,
                                JobState.NEEDS_CLIENT,
                                error_category="needs_client",
                                expected_owner=owner,
                            )
                    except LeaseLostError:
                        superseded = True
                        return {
                            "job_id": job_id,
                            "resource_id": resource_id,
                            "state": "superseded",
                        }
                    outcome = CaptureOutcome(
                        job_id=job_id,
                        resource_id=resource_id,
                        capture_id=None,
                        state=JobState.NEEDS_CLIENT,
                        coverage_mode=None,
                        capture_dir=None,
                        error_category="needs_client",
                    )
        finally:
            stop_renew.set()
            renewer.join(timeout=2.0)

        if getattr(outcome, "next_action", None) == "lease_lost":
            superseded = True
            return {"job_id": job_id, "resource_id": resource_id, "state": "superseded"}
        outcome_state = outcome.state
        capture_id = outcome.capture_id
        error_category = outcome.error_category
        if outcome_state is JobState.COMPLETED and capture_id:
            with service._session() as (conn, _queue):  # noqa: SLF001
                finalize_content_ready(
                    conn,
                    service.cfg.library_root,
                    resource_id,
                    capture_id,
                    policy=service.policy,
                )
    finally:
        with service.catalog_connection() as conn:
            row = conn.execute(
                "SELECT state, owner FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            keep_marker_states = (JobState.QUEUED.value, *_BG_INTERMEDIATE_STATES)
            if (
                not superseded
                and row is not None
                and row["owner"] == owner
                and not is_duplicate_marker(row["state"], None)
                and row["state"] not in keep_marker_states
            ):
                conn.execute("BEGIN IMMEDIATE")
                clear_bg_capture_job(conn, job_id)
                conn.commit()
            q = JobQueue(conn, PolicyEngine(service.policy))
            q.release(job_id, owner)
    return {
        "job_id": job_id,
        "resource_id": resource_id,
        "capture_id": capture_id,
        "state": outcome_state.value if outcome_state is not None else "unknown",
        "error_category": error_category,
    }
