"""Regression tests for adapters/local_video.py (CDX-BUG-03, ADAPT-BUG-19/21/27)."""

from __future__ import annotations

import os
import time

import pytest

from siftark.adapters import local_video
from siftark.adapters.local_video import (
    register_media_import,
    resolve_import_identity,
    validate_media_file,
)
from siftark.catalog import init_db
from siftark.jobs import JobQueue, JobState
from siftark.plugins import PlatformPlugin, Plugin, register_plugin
from siftark.policy import PolicyEngine, load_policy
from siftark.policy.default import DEFAULT_POLICY_DICT

MP4_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
WEBM_BYTES = b"\x1a\x45\xdf\xa3" + b"\x00" * 32
OGG_BYTES = b"OggS" + b"\x00" * 32


def test_validate_media_file_rejects_symlink_corrupt_and_accepts_new_containers(tmp_path):
    real = tmp_path / "clip.mp4"
    real.write_bytes(MP4_BYTES)
    assert validate_media_file(real) is None

    sym = tmp_path / "link.mp4"
    sym.symlink_to(real)
    assert validate_media_file(sym) == "symlink_forbidden"

    corrupt = tmp_path / "bad.mp4"
    corrupt.write_bytes(b"<html>not a video</html>")
    assert validate_media_file(corrupt) == "corrupt_media"

    for name, payload in (
        ("a.webm", WEBM_BYTES),
        ("b.mkv", WEBM_BYTES),
        ("c.ogg", OGG_BYTES),
        ("d.opus", OGG_BYTES),
    ):
        p = tmp_path / name
        p.write_bytes(payload)
        assert validate_media_file(p) is None, name


def test_resolve_import_identity_query_disambiguation_and_no_hardcoded_literal():
    assert not hasattr(local_video, "PLATFORM_WEIXIN_CHANNELS")
    register_plugin(
        Plugin(
            name="test-local-video-platform",
            platforms=(
                PlatformPlugin(id="custom_video", label="Custom", source_kind="custom_video"),
            ),
        )
    )
    id1, fb1 = resolve_import_identity(
        "https://example.com/watch?foo=1", platform="custom_video"
    )
    id2, fb2 = resolve_import_identity(
        "https://example.com/watch?foo=2", platform="custom_video"
    )
    assert not fb1 and not fb2
    assert id1.identity.platform == "custom_video"
    assert id1.identity.native_id != id2.identity.native_id
    with pytest.raises(ValueError, match="unsupported platform override"):
        resolve_import_identity("https://example.com/watch", platform="nonexistent_plat")


def test_same_content_reimport_reuses_without_overwrite_and_avoids_same_file_error(tmp_path):
    import json

    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(DEFAULT_POLICY_DICT), encoding="utf-8")
    conn = init_db(tmp_path / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(load_policy(policy_path)))

    src = tmp_path / "recording.mp4"
    src.write_bytes(MP4_BYTES)
    ident, _ = resolve_import_identity("https://example.com/video/abc")
    sub1 = queue.submit(ident)
    queue.transition(sub1.job_id, JobState.PROBING)
    r1 = register_media_import(
        conn,
        sub1.job_id,
        library_root=tmp_path,
        file_path=src,
        identity=ident,
        title="First",
        permissions={"asr": False, "vision": False, "cloud_processing": False},
    )
    dest = tmp_path / r1.cache_rel_path
    old_stat = dest.stat()
    time.sleep(0.02)

    # Re-import identical bytes from source: must NOT overwrite (inode + mtime unchanged)
    j2 = queue.new_job(sub1.resource_id)
    queue.transition(j2, JobState.PROBING)
    r2 = register_media_import(
        conn,
        j2,
        library_root=tmp_path,
        file_path=src,
        identity=ident,
        title="Second",
        permissions={"asr": False, "vision": False, "cloud_processing": False},
    )
    assert r2.cache_rel_path == r1.cache_rel_path
    new_stat = dest.stat()
    assert new_stat.st_ino == old_stat.st_ino
    assert new_stat.st_mtime_ns == old_stat.st_mtime_ns

    # Re-import passing the destination path itself: must NOT raise shutil.SameFileError
    j3 = queue.new_job(sub1.resource_id)
    queue.transition(j3, JobState.PROBING)
    r3 = register_media_import(
        conn,
        j3,
        library_root=tmp_path,
        file_path=dest,
        identity=ident,
        title="Third",
        permissions={"asr": False, "vision": False, "cloud_processing": False},
    )
    assert r3.sha256 == r1.sha256
    assert os.path.isfile(dest)
    conn.close()
