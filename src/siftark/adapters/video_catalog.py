"""Catalog publication for videos captured with platform metadata and optional subtitle cues."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from siftark.jobs.queue import LeaseLostError, utc_now_iso
from siftark.jobs.ulid import new_ulid
from siftark.objects.layout import capture_dir
from siftark.search.vecindex import record_deleted_doc_ids


def register_video_capture(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    manifest: Mapping[str, Any],
    title: str | None,
    author: str | None,
    subtitle_spans: tuple[tuple[int, int, str], ...] = (),
    origin: str | None = None,
    published_at: str | None = None,
    expected_owner: str | None = None,
    expected_states: tuple[str, ...] | None = None,
) -> None:
    """Register the validated manifest, its cues and the job link in one transaction."""
    from siftark.service.video_metadata import clean_video_title, is_dirty_video_title

    resource_id = manifest["resource_id"]
    capture_id = manifest["capture_id"]
    provenance = manifest["provenance"]
    coverage = manifest["coverage"]
    platform = str(manifest.get("canonical_identity", {}).get("platform") or provenance["adapter"])
    cleaned_title = clean_video_title(
        title,
        platform=platform,
        url=str(manifest.get("resolved_page_url") or manifest.get("submitted_url") or ""),
    )
    allowed_states = (
        expected_states
        if expected_states is not None
        else ("probing", "metadata_saved", "content_saved")
    )
    try:
        conn.execute("BEGIN IMMEDIATE")
        if expected_owner is not None:
            owner_row = conn.execute(
                "SELECT owner, state, lease_expires_at FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            now_iso = utc_now_iso()
            if (
                owner_row is None
                or owner_row["owner"] != expected_owner
                or not owner_row["lease_expires_at"]
                or owner_row["lease_expires_at"] < now_iso
                or owner_row["state"] not in allowed_states
            ):
                raise LeaseLostError("capture job lease lost before publish")
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
            "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
            "coverage_complete, missing, published_at, dir) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                capture_id,
                resource_id,
                manifest["submitted_url"],
                manifest["resolved_page_url"],
                manifest["captured_at"],
                manifest["access_state"],
                provenance["adapter"],
                provenance["adapter_revision"],
                coverage["mode"],
                int(coverage["complete"]),
                json.dumps(coverage["missing"], ensure_ascii=False),
                published_at if published_at is not None else manifest["published_at"],
                capture_dir(".", resource_id, capture_id).as_posix(),
            ),
        )
        removed_ids = [
            row[0]
            for row in conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id = ?", (capture_id,)
            ).fetchall()
        ]
        conn.execute("DELETE FROM documents WHERE capture_id = ?", (capture_id,))
        if removed_ids:
            record_deleted_doc_ids(conn, capture_id, removed_ids)
        for order, (start_ms, end_ms, text) in enumerate(subtitle_spans):
            # 平台原字幕提供精确时间码，保留每个 cue 的范围及平台给出的来源。
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text, "
                "origin, meta) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_ulid(),
                    capture_id,
                    order,
                    start_ms,
                    end_ms,
                    text,
                    origin,
                    '{"timecode_precision": "exact"}',
                ),
            )
        for record in manifest["artifacts"]:
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    new_ulid(),
                    capture_id,
                    record["kind"],
                    record["path"],
                    record["mime"],
                    record["bytes"],
                    record["sha256"],
                ),
            )
        existing_res = conn.execute(
            "SELECT r.title, s.title_override FROM resources r "
            "LEFT JOIN resource_user_state s USING(resource_id) "
            "WHERE r.resource_id=?",
            (resource_id,),
        ).fetchone()
        next_title = cleaned_title
        if existing_res is not None:
            cur_title = existing_res[0]
            has_override = existing_res[1] is not None and bool(str(existing_res[1]).strip())
            url_for_clean = str(
                manifest.get("resolved_page_url") or manifest.get("submitted_url") or ""
            )
            if (
                not has_override
                and cleaned_title
                and is_dirty_video_title(
                    cur_title,
                    cleaned_title,
                    platform=platform,
                    url=url_for_clean,
                )
            ):
                next_title = cleaned_title
            else:
                next_title = cur_title if cur_title is not None else cleaned_title
        conn.execute(
            "UPDATE resources SET title=?, author=COALESCE(author, ?), "
            "content_type=CASE WHEN content_type='unknown' THEN 'video' "
            "ELSE content_type END WHERE resource_id=?",
            (next_title or None, author or None, resource_id),
        )
        if expected_owner is not None:
            state_marks = ",".join("?" for _ in allowed_states)
            commit_now = utc_now_iso()
            cur = conn.execute(
                "UPDATE jobs SET capture_id=?, "
                "permissions=CASE WHEN capture_id IS NOT NULL AND capture_id!=? "
                'THEN \'{"asr":false,"vision":false,"cloud_processing":false}\' '
                "ELSE permissions END, "
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE job_id=? AND owner=? "
                "AND lease_expires_at IS NOT NULL AND lease_expires_at != '' "
                "AND lease_expires_at >= ? "
                f"AND state IN ({state_marks})",
                (
                    capture_id,
                    capture_id,
                    job_id,
                    expected_owner,
                    commit_now,
                    *allowed_states,
                ),
            )
            if cur.rowcount != 1:
                raise LeaseLostError("capture job lease lost during publish")
        else:
            conn.execute(
                "UPDATE jobs SET capture_id=?, "
                "permissions=CASE WHEN capture_id IS NOT NULL AND capture_id!=? "
                'THEN \'{"asr":false,"vision":false,"cloud_processing":false}\' '
                "ELSE permissions END, "
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE job_id=?",
                (capture_id, capture_id, job_id),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
