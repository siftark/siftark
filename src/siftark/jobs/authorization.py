"""Capture-scoped authorization provenance checks (stdlib-only leaf module)."""

from __future__ import annotations

import json
import re
import sqlite3

_CAPTURE_TAG_RE = re.compile(r"\[capture:([^\]]+)\]")


def extract_capture_tag(note: str | None) -> str | None:
    """Extract legacy ``[capture:<id>]`` marker from approval request notes."""
    if not note:
        return None
    match = _CAPTURE_TAG_RE.search(note)
    return match.group(1) if match else None


def legacy_approval_matches_capture(
    conn: sqlite3.Connection,
    resource_id: str,
    scope: str,
    capture_id: str,
    approval_ts: str,
) -> bool:
    """Legacy approval rows without capture binding only cover the original capture."""
    target = conn.execute(
        "SELECT captured_at FROM captures WHERE resource_id=? AND capture_id=?",
        (resource_id, capture_id),
    ).fetchone()
    if target is None:
        return False
    other_jobs = conn.execute(
        "SELECT permissions FROM jobs WHERE resource_id=? AND capture_id IS NOT NULL "
        "AND capture_id!=?",
        (resource_id, capture_id),
    ).fetchall()
    for job in other_jobs:
        try:
            perms = json.loads(job["permissions"] or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(perms, dict) and perms.get(scope) is True:
            return False
    target_ts = str(target["captured_at"] or "")
    if approval_ts and target_ts > approval_ts:
        return False
    earlier = conn.execute(
        "SELECT 1 FROM captures WHERE resource_id=? AND capture_id!=? AND captured_at<? LIMIT 1",
        (resource_id, capture_id, target_ts),
    ).fetchone()
    return earlier is None


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)
        ).fetchone()
        is not None
    )


def has_capture_scoped_authorization(
    conn: sqlite3.Connection,
    resource_id: str,
    scope: str,
    capture_id: str | None,
    *,
    job_id: str | None = None,
) -> bool:
    """Verify capture-level authorization provenance on multi-capture resources.

    Single-capture resources cannot carry cross-capture v7 refetch inheritance and
    keep legacy compatibility. Multi-capture resources require an active
    capture-scoped grant bound to the exact ``execution_job_id`` (for ``asr``) or
    an approved ``approval_requests`` row bound to the exact target capture (or
    provably matching the original capture for untagged legacy rows).
    """
    cap_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM captures WHERE resource_id=?", (resource_id,)
        ).fetchone()[0]
    )
    if cap_count <= 1:
        return True

    target_cid = capture_id
    if target_cid is None:
        latest = conn.execute(
            "SELECT capture_id FROM captures WHERE resource_id=? "
            "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
            (resource_id,),
        ).fetchone()
        if latest is None:
            return False
        target_cid = str(latest["capture_id"])

    if (
        scope == "asr"
        and job_id is not None
        and _table_exists(conn, "action_grants")
        and _table_exists(conn, "action_requests")
    ):
        grant = conn.execute(
            "SELECT 1 FROM action_grants g "
            "JOIN action_requests r ON r.action_id = g.action_id "
            "WHERE g.resource_id=? AND g.capture_id=? "
            "AND g.action_kind='video.transcription.request' "
            "AND g.state='active' "
            "AND r.execution_job_id=? "
            "AND r.state IN ('confirmed', 'queued', 'running') "
            "LIMIT 1",
            (resource_id, target_cid, job_id),
        ).fetchone()
        if grant is not None:
            return True

    if not _table_exists(conn, "approval_requests"):
        return False

    has_col = "capture_id" in {
        row[1] for row in conn.execute("PRAGMA table_info(approval_requests)").fetchall()
    }
    select_cols = (
        "scopes, note, created_at, decided_at, capture_id"
        if has_col
        else "scopes, note, created_at, decided_at"
    )
    rows = conn.execute(
        f"SELECT {select_cols} FROM approval_requests "
        "WHERE resource_id=? AND status='approved' "
        "ORDER BY decided_at DESC, created_at DESC",
        (resource_id,),
    ).fetchall()
    for row in rows:
        try:
            scopes = json.loads(row["scopes"])
        except (TypeError, ValueError):
            continue
        if not isinstance(scopes, list) or scope not in scopes:
            continue
        bound = row["capture_id"] if has_col else extract_capture_tag(row["note"])
        if bound is not None:
            if bound == target_cid:
                return True
            continue
        ts = str(row["decided_at"] or row["created_at"] or "")
        if legacy_approval_matches_capture(conn, resource_id, scope, target_cid, ts):
            return True
    return False
