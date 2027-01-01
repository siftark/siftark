"""Catalog publication for videos captured with platform metadata and optional subtitle cues."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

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
) -> None:
    """Register the validated manifest, its cues and the job link in one transaction."""
    resource_id = manifest["resource_id"]
    capture_id = manifest["capture_id"]
    provenance = manifest["provenance"]
    coverage = manifest["coverage"]
    try:
        conn.execute("BEGIN")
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
                manifest["published_at"],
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
        conn.execute(
            "UPDATE resources SET title=COALESCE(title, ?), author=COALESCE(author, ?), "
            "content_type=CASE WHEN content_type='unknown' THEN 'video' "
            "ELSE content_type END WHERE resource_id=?",
            (title or None, author or None, resource_id),
        )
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
