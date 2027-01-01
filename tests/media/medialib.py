"""tests/media 公共基建：tmp 库根播种（资源+capture+cache 媒体+job），全离线。

播种形态对齐 WX-3 register_media_import / bilibili ensure_audio_media 的
落库形态：媒体文件在 ``cache/media/<rid>/``，artifacts 行 kind=
video_cache|audio（path 相对库根），manifest artifacts 恒空（cache 不进
manifest）。job 停靠 awaiting_deep_read（供 persist_media_choice 有目标行）。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

from siftark.catalog import init_db
from siftark.jobs import JobQueue, JobState
from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy, PolicyEngine


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def seed_media_library(
    tmp_path: Path,
    *,
    media_name: str = "source-video.mp4",
    media_kind: str = "video_cache",
    with_media: bool = True,
    media_bytes: bytes = b"FAKE-MEDIA-BYTES-FOR-RETENTION",
) -> SimpleNamespace:
    """播种一个带 cache 媒体的资源（形态同 WX-3 文件导入）。

    返回命名空间：conn / queue / library_root / resource_id / capture_id /
    job_id / media_path（cache 内绝对路径）/ media_rel（库根相对）。
    """
    policy = Policy.from_dict(DEFAULT_POLICY_DICT)
    library_root = tmp_path / "lib"
    library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(library_root / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(policy))

    resource_id = new_ulid()
    capture_id = new_ulid()
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, ?, ?, NULL, 'video')",
        (resource_id, "weixin_channels", "finder-share-ret"),
    )
    writer = CaptureWriter(library_root, resource_id, capture_id)
    writer.write_manifest(
        {
            "schema_version": 1,
            "resource_id": resource_id,
            "capture_id": capture_id,
            "submitted_url": "https://channels.weixin.qq.com/share/finder-share-ret",
            "resolved_page_url": None,
            "canonical_identity": {
                "platform": "weixin_channels",
                "native_id": "finder-share-ret",
                "part_id": None,
            },
            "content_type": "video",
            "access_state": "client_required",
            "captured_at": "2026-10-06T00:00:00Z",
            "published_at": None,
            "provenance": {
                "adapter": "manual_import",
                "adapter_revision": "manual",
                "method": "file_import",
            },
            "coverage": {"mode": "metadata_only", "complete": False, "missing": ["transcript"]},
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [],
            "relations": [],
        }
    )
    writer.finish()

    media_rel = f"cache/media/{resource_id}/{media_name}"
    media_path = library_root / media_rel
    if with_media:
        media_path.parent.mkdir(parents=True, exist_ok=True)
        media_path.write_bytes(media_bytes)

    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            capture_id,
            resource_id,
            "https://channels.weixin.qq.com/share/finder-share-ret",
            None,
            "2026-10-06T00:00:00Z",
            "client_required",
            "manual_import",
            "manual",
            "metadata_only",
            0,
            '["transcript"]',
            None,
            f"objects/{resource_id}/captures/{capture_id}",
        ),
    )
    conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            new_ulid(),
            capture_id,
            media_kind,
            media_rel,
            "video/mp4" if media_kind == "video_cache" else "audio/mp4",
            len(media_bytes) if with_media else 0,
            sha256_bytes(media_bytes) if with_media else sha256_bytes(b""),
        ),
    )
    conn.commit()

    job_id = queue.new_job(resource_id)
    queue.transition(job_id, JobState.PROBING)
    queue.transition(job_id, JobState.METADATA_SAVED)
    queue.transition(job_id, JobState.AWAITING_DEEP_READ)

    return SimpleNamespace(
        conn=conn,
        queue=queue,
        policy=policy,
        library_root=library_root,
        resource_id=resource_id,
        capture_id=capture_id,
        job_id=job_id,
        media_path=media_path,
        media_rel=media_rel,
    )


def artifact_rows(conn, capture_id: str | None = None):
    """artifacts 全行（或单 capture），按 path 排序，便于断言。"""
    if capture_id is None:
        return conn.execute(
            "SELECT capture_id, kind, path, mime, bytes, sha256 FROM artifacts ORDER BY path"
        ).fetchall()
    return conn.execute(
        "SELECT capture_id, kind, path, mime, bytes, sha256 FROM artifacts "
        "WHERE capture_id=? ORDER BY path",
        (capture_id,),
    ).fetchall()
