"""Offline tests for Wave-1 storage, performance, and concurrency fixes."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path

from PIL import Image

from siftark.adapters.capture import CaptureOutcome
from siftark.asr.provider import TranscriptResult, TranscriptSegment
from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db
from siftark.catalog.indexes import ensure_perf_indexes
from siftark.jobs import JobState, new_ulid
from siftark.plugins import PlatformPlugin, Plugin, register_plugin, reset_plugins
from siftark.service import ClipService, LibraryConfig, organize
from siftark.service.backup import WriteCoordinator
from siftark.service.browser_records import register_social_bookmark
from siftark.service.capture_select import select_capture
from siftark.service.image_admission import (
    _source_ref_entries,
    batch_capture_display_images,
    capture_display_images,
)
from siftark.service.reading_index import ReadingIndex
from siftark.service.video_intake import (
    BG_CAPTURE_JOB_PREFIX,
    run_bg_capture_job,
)
from siftark.service.video_metadata import is_dirty_video_title
from siftark.summarize.llm import LlmCaps


def _png_bytes(color=(10, 20, 30), size=(8, 8)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# organize.list_resources parity & scale
# ---------------------------------------------------------------------------


def test_organize_list_resources_two_phase_parity_all_sorts(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "org.sqlite")
    ensure_perf_indexes(conn)
    try:
        conn.execute("BEGIN")
        for i in range(60):
            rid = f"r{i:03d}"
            cid = f"c{i:03d}"
            created = f"2026-01-{(i % 28) + 1:02d}T{(i % 24):02d}:00:00.000Z"
            captured = f"2026-02-{(28 - (i % 28)):02d}T{(i % 24):02d}:00:00.000Z"
            title = None if i % 11 == 0 else f"Title-{i:03d}"
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, part_id, "
                "content_type, title, created_at) VALUES (?, 'web', ?, NULL, 'article', ?, ?)",
                (rid, f"https://example.com/{i}", title, created),
            )
            if i != 59:  # leave r059 without captures
                conn.execute(
                    "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
                    "access_state, coverage_mode, dir) "
                    "VALUES (?, ?, ?, ?, 'public', 'full_text', 'objects/x')",
                    (cid, rid, f"https://example.com/{i}", captured),
                )
                conn.execute(
                    "INSERT INTO documents(doc_id, capture_id, ord, text) VALUES (?, ?, 0, ?)",
                    (f"d{i:03d}", cid, f"Body {i}"),
                )
                if i % 4 == 0:
                    conn.execute(
                        "INSERT INTO artifacts(artifact_id, capture_id, kind, path) "
                        "VALUES (?, ?, 'summary', 'captures/s.md')",
                        (f"a{i:03d}", cid),
                    )
        conn.commit()
        organize.set_pinned(conn, "r005", True)
        organize.set_title_override(conn, "r003", "AAA-Override")
        organize.add_tag(conn, "r005", "featured")
        organize.add_tag(conn, "r003", "featured")

        for sort in ("created", "captured", "title"):
            for order in ("asc", "desc"):
                page = organize.list_resources(conn, sort=sort, order=order, page=1, page_size=20)
                assert page.total == 60
                assert page.pages == 3
                assert len(page.items) == 20
                assert page.items[0].resource_id == "r005"  # pinned floats first
                assert page.items[0].pinned is True
                assert page.items[0].tags == ("featured",)

        # captured_asc puts capture-less r059 last
        last_page = organize.list_resources(
            conn, sort="captured", order="asc", page=3, page_size=20
        )
        assert last_page.items[-1].resource_id == "r059"
        assert last_page.items[-1].latest_capture_id is None
        assert last_page.items[-1].has_summary is False

        # Beyond-range page short-circuits cleanly
        empty = organize.list_resources(conn, page=10, page_size=20)
        assert empty.items == ()
        assert empty.total == 60 and empty.pages == 3
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# image_admission early-return & batching
# ---------------------------------------------------------------------------


def test_image_admission_early_return_and_batch_parity(tmp_path: Path, monkeypatch) -> None:
    import siftark.service.image_admission as adm

    root = tmp_path / "imglib"
    (root / "articles").mkdir(parents=True)
    # Capture 1: 0-image card (no root assets/ and no capture assets/) -> must NOT read source-text!
    (root / "articles" / "zero.md").write_text("# No images\n" + ("hello " * 500), encoding="utf-8")
    conn = init_db(root / "catalog.sqlite")
    try:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type) "
            "VALUES ('r0', 'web', 'https://example.com/0', 'article')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c0', 'r0', 'https://example.com/0', '2026-01-01T00:00:00Z', "
            "'public', 'full_text', 'objects/r0/captures/c0')"
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path) "
            "VALUES ('a0', 'c0', 'source_text', 'articles/zero.md')"
        )
        conn.commit()

        read_calls = 0
        real_read = adm.read_limited

        def _counted_read(path: Path, limit: int) -> bytes:
            nonlocal read_calls
            read_calls += 1
            return real_read(path, limit)

        monkeypatch.setattr(adm, "read_limited", _counted_read)
        assert _source_ref_entries(conn, root, "r0", "c0") == []
        assert capture_display_images(conn, root, "r0", "c0") == []
        assert batch_capture_display_images(conn, root, ["c0"]) == {"c0": []}
        assert read_calls == 0

        # Capture 2: legacy source_text with 5 image refs + Capture 3: registered image + screenshot
        (root / "assets" / "slug").mkdir(parents=True)
        md_lines = ["# Legacy with 5 images"]
        for i in range(5):
            (root / "assets" / "slug" / f"p{i}.png").write_bytes(_png_bytes((i, i + 1, i + 2)))
            md_lines.append(f"![img{i}](../assets/slug/p{i}.png)")
        (root / "articles" / "legacy.md").write_text("\n".join(md_lines), encoding="utf-8")

        cap3_assets = root / "objects" / "r3" / "captures" / "c3" / "assets"
        cap3_assets.mkdir(parents=True)
        (cap3_assets / "photo.png").write_bytes(_png_bytes((9, 8, 7)))
        (cap3_assets / "shot.png").write_bytes(_png_bytes((6, 5, 4)))

        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type) VALUES "
            "('r2', 'web', 'https://example.com/2', 'article'), "
            "('r3', 'web', 'https://example.com/3', 'article')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) VALUES "
            "('c2', 'r2', 'https://example.com/2', '2026-01-02T00:00:00Z', "
            "'public', 'full_text', 'objects/r2/captures/c2'), "
            "('c3', 'r3', 'https://example.com/3', '2026-01-03T00:00:00Z', "
            "'public', 'full_text', 'objects/r3/captures/c3')"
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path) VALUES "
            "('a2_src', 'c2', 'source_text', 'articles/legacy.md'), "
            "('a3_img', 'c3', 'image', 'captures/c3/assets/photo.png'), "
            "('a3_shot', 'c3', 'screenshot', 'captures/c3/assets/shot.png')"
        )
        conn.commit()

        # capture_display_images reads legacy.md ONCE (no O(K^2) re-reads!)
        read_calls = 0
        single_c2 = capture_display_images(conn, root, "r2", "c2")
        assert len(single_c2) == 5
        assert read_calls == 1

        # batch_capture_display_images executes 1 SQL query total across all captures
        statements: list[str] = []
        read_calls = 0
        conn.set_trace_callback(statements.append)
        batched = batch_capture_display_images(conn, root, ["c0", "c2", "c3", "missing"])
        conn.set_trace_callback(None)
        assert len(statements) == 1
        assert read_calls == 2  # c0 & c2 each read once now that root/assets exists; c3 has no md
        assert batched["c0"] == []
        assert batched["missing"] == []
        assert batched["c2"] == single_c2
        assert batched["c3"] == capture_display_images(conn, root, "r3", "c3")

        # Banner mode (include_screenshots=False) matches single-capture parity
        batched_no_ss = batch_capture_display_images(
            conn, root, ["c3"], include_screenshots=False
        )
        assert batched_no_ss["c3"] == capture_display_images(
            conn, root, "r3", "c3", include_screenshots=False
        )
        assert [img.kind for img in batched_no_ss["c3"]] == ["image"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# ReadingIndex signature gating
# ---------------------------------------------------------------------------


def test_reading_index_ignores_unrelated_job_and_llm_commits(tmp_path: Path) -> None:
    db_path = tmp_path / "reading.sqlite"
    conn = init_db(db_path)
    try:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES ('r1', 'web', 'https://example.com/1', 'article', 'First')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, dir) "
            "VALUES ('c1', 'r1', 'https://example.com/1', '2026-01-01T00:00:00Z', "
            "'public', 'full_text', 'objects/r1/captures/c1')"
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES ('d1', 'c1', 0, 'Readable article paragraph content.')"
        )
        conn.commit()
    finally:
        conn.close()

    ri = ReadingIndex(db_path, WriteCoordinator())
    try:
        with ri.snapshot() as (_db, pool1):
            assert [r["rid"] for r in pool1] == ["r1"]
            assert pool1[0]["title"] == "First"
        assert ri._db is not None
        statements: list[str] = []
        ri._db.set_trace_callback(statements.append)

        # Unrelated commits to jobs and llm_requests bump data_version,
        # but ReadingIndex signature stays unchanged -> 0 _PICKS executions!
        wconn = catalog_connect(db_path)
        try:
            wconn.execute(
                "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
                "VALUES ('j1', 'r1', 'c1', 'index', 'queued', '{}')"
            )
            wconn.execute(
                "INSERT INTO llm_requests(request_id, started_at, purpose, provider, model, state) "
                "VALUES ('req1', '2026-01-01T00:00:00Z', 'qa', 'localhost', 'local', 'success')"
            )
            wconn.commit()
        finally:
            wconn.close()

        statements.clear()
        with ri.snapshot() as (_db, pool2):
            assert [r["rid"] for r in pool2] == ["r1"]
        assert not any("WITH blocks AS" in s for s in statements)

        # Real mutation to resource_user_state MUST invalidate and refresh!
        wconn = catalog_connect(db_path)
        try:
            organize.set_title_override(wconn, "r1", "Updated Title")
        finally:
            wconn.close()

        statements.clear()
        with ri.snapshot() as (_db, pool3):
            assert pool3[0]["title"] == "Updated Title"
        assert any("WITH blocks AS" in s for s in statements)
    finally:
        ri.close()


# ---------------------------------------------------------------------------
# capture_select social_bookmark vs rich browser_page upgrade
# ---------------------------------------------------------------------------


def test_capture_select_rich_browser_page_beats_social_bookmark_stub(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "select.sqlite")
    try:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES ('rv', 'douyin', '71234567890', 'video', 'Video Bookmark')"
        )
        bm_cid = register_social_bookmark(
            conn,
            "rv",
            "https://www.douyin.com/video/71234567890",
            platform="douyin",
            captured_at="2026-06-01T00:00:00.000Z",
        )
        conn.commit()

        # Before upgrade, bookmark stub is selected cleanly.
        sel_before = select_capture(conn, "rv", library_root=tmp_path)
        assert sel_before.capture_id == bm_cid
        assert sel_before.body_available is False

        # Upgrade with rich browser_page capture carrying body spans.
        rich_cid = "01RICHCAPTURE0000000000001"
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, 'rv', 'https://www.douyin.com/video/71234567890', "
            "'2026-06-02T00:00:00.000Z', 'authenticated', 'browser_page', 'full_text', 1, '[]', "
            "'objects/rv/captures/rich')",
            (rich_cid,),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES ('doc-rich-1', ?, 0, 'Rich visible body text clipped from page.')",
            (rich_cid,),
        )
        conn.commit()

        sel_after = select_capture(conn, "rv", library_root=tmp_path)
        assert sel_after.capture_id == rich_cid
        assert sel_after.body_available is True

        # Preserve S3: standard public video metadata_only still outranks legacy browser_page.
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES ('ryt', 'youtube', 'dQw4w9WgXcQ', 'video', 'YT Video')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, dir) VALUES "
            "('c_yt_meta', 'ryt', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', "
            "'2026-06-01T00:00:00.000Z', 'public', 'youtube', 'metadata_only', 'd1'), "
            "('c_yt_bp', 'ryt', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', "
            "'2026-06-02T00:00:00.000Z', 'public', 'browser_page', 'full_text', 'd2')"
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES ('doc-yt-bp', 'c_yt_bp', 0, 'Scraped chrome text')"
        )
        conn.commit()
        sel_yt = select_capture(conn, "ryt", library_root=tmp_path)
        assert sel_yt.capture_id == "c_yt_meta"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# orchestrator: pool size, ask search_connection, boot repair skip, WriteCoordinator release,
#               _fetch_executor canonical URL + expected_owner
# ---------------------------------------------------------------------------


def test_orchestrator_pool_size_ask_uses_search_conn_and_boot_skips_completed_images(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "orch")
    svc = ClipService(cfg)
    assert svc._search_ro_pool_max == 6

    # ask() must pass a persistent RO search_connection to ask_library.
    seen_flags: list[bool] = []

    def _fake_ask(conn, question, **kwargs):
        seen_flags.append(bool(getattr(conn, "_siftark_persistent_ro", False)))
        from siftark.qa import AskOutcome

        return AskOutcome(
            question=question,
            answer_md="ok",
            evidence=(),
            error_category=None,
            next_action="",
            mode="keyword",
        )

    monkeypatch.setattr("siftark.service.orchestrator.ask_library", _fake_ask)
    svc.ask("hello")
    assert seen_flags == [True]

    # Import a completed image; next ClipService boot MUST NOT read manifest.json for it!
    img_file = tmp_path / "pic.png"
    img_file.write_bytes(_png_bytes((11, 22, 33)))
    svc.import_image_file(img_file)

    from siftark.service.image_archive import ImageArchive

    read_manifests: list[str] = []
    orig_read = ImageArchive._read_existing_image_manifest

    def _spy_manifest(self, resource_id: str):
        read_manifests.append(resource_id)
        return orig_read(self, resource_id)

    monkeypatch.setattr(ImageArchive, "_read_existing_image_manifest", _spy_manifest)
    ClipService(cfg)
    assert read_manifests == []


def test_orchestrator_releases_write_coordinator_during_long_io(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "nonblock")
    svc = ClipService(cfg)
    rid, cid = new_ulid(), new_ulid()
    cap_dir = cfg.library_root / "objects" / rid / "captures" / cid
    cap_dir.mkdir(parents=True)
    # Write valid minimal manifest + valid WAV header + MP4 under cache/media.
    cache_dir = cfg.library_root / "cache" / "media" / rid
    cache_dir.mkdir(parents=True)
    audio_path = cache_dir / "clip.wav"
    audio_path.write_bytes(
        b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
        b"\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )
    import hashlib

    audio_sha = hashlib.sha256(audio_path.read_bytes()).hexdigest()
    manifest = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid,
        "submitted_url": "https://example.com/v",
        "resolved_page_url": "https://example.com/v",
        "canonical_identity": {"platform": "youtube", "native_id": "dQw4w9WgXcQ", "part_id": None},
        "content_type": "video",
        "access_state": "public",
        "captured_at": "2026-06-01T00:00:00Z",
        "published_at": None,
        "provenance": {"adapter": "youtube", "adapter_revision": "1", "method": "metadata_probe"},
        "coverage": {"mode": "metadata_only", "complete": False, "missing": ["subtitle"]},
        "permissions": {"asr": True, "vision": True, "cloud_processing": False},
        "artifacts": [],
        "relations": [],
    }
    (cfg.library_root / "objects" / rid / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'youtube', 'dQw4w9WgXcQ', 'video', 'Demo')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, dir) "
            "VALUES (?, ?, 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', "
            "'2026-06-01T00:00:00Z', 'public', 'youtube', 'metadata_only', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES ('art-audio', ?, 'audio', ?, 'audio/wav', ?, ?)",
            (cid, f"cache/media/{rid}/clip.wav", audio_path.stat().st_size, audio_sha),
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES ('j-asr', ?, ?, 'capture', 'awaiting_deep_read', "
            "'{\"asr\":true,\"vision\":true,\"cloud_processing\":false}')",
            (rid, cid),
        )
        conn.commit()

    def _assert_backup_window_unblocked() -> None:
        assert svc._write_coord.in_flight == 0
        svc.begin_backup_window(drain_timeout=0.3)
        svc.end_backup_window()

    # 1) deep_read: backup window opens cleanly during ASR transcription!
    monkeypatch.setattr("siftark.asr.longform.probe_duration", lambda _p: 10.0)
    monkeypatch.setattr("siftark.asr.longform.detect_pauses", lambda *_a, **_k: ())

    class _CheckingAsr:
        model_id = "fake-asr"
        provider_name = "fake"

        def transcribe(self, audio_path: Path, *, language: str | None = None):
            _assert_backup_window_unblocked()
            return TranscriptResult(
                segments=(TranscriptSegment(0, 5000, "这是一段完整的测试转写正文内容。"),),
                raw_text="这是一段完整的测试转写正文内容。",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-asr",
                error_category=None,
            )

    dr = svc.deep_read(rid, provider=_CheckingAsr(), allow_audio_fetch=False)
    assert dr.state == "completed"

    # 2) summarize: backup window opens cleanly during LLM completion!
    with svc.catalog_connection() as conn:
        doc_id = conn.execute(
            "SELECT doc_id FROM documents WHERE capture_id=? LIMIT 1", (cid,)
        ).fetchone()[0]

    class _CheckingLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake-local",
                endpoint="http://127.0.0.1:8000",
                model_id="fake-local-llm",
            )

        def complete(
            self,
            system: str,
            user: str,
            *,
            timeout_s: float = 600,
            max_tokens: int | None = None,
        ) -> str:
            _assert_backup_window_unblocked()
            return json.dumps(
                {
                    "one_line": "测试转写摘要。",
                    "points": [
                        {
                            "point": "包含完整测试转写正文。",
                            "doc_id": doc_id,
                            "quote": "这是一段完整的测试转写正文内容。",
                        }
                    ],
                },
                ensure_ascii=False,
            )

    sr = svc.summarize(rid, provider=_CheckingLlm())
    assert sr.outcome.ok is True

    # 3) vision_sample: backup window opens cleanly during VLM OCR!
    vid_path = cache_dir / "clip.mp4"
    vid_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)
    vid_sha = hashlib.sha256(vid_path.read_bytes()).hexdigest()
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES ('art-vid', ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (cid, f"cache/media/{rid}/clip.mp4", vid_path.stat().st_size, vid_sha),
        )
        conn.commit()

    from siftark.vision.sample import FrameSample

    frame_bytes = _png_bytes()
    frame_sha = hashlib.sha256(frame_bytes).hexdigest()
    monkeypatch.setattr("siftark.vision.sample.probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(
        "siftark.vision.sample.sample_frames",
        lambda *_a, **_k: [
            FrameSample(t_ms=1000, jpeg=frame_bytes, sha256=frame_sha),
        ],
    )

    class _CheckingVision:
        def caps(self) -> dict[str, str]:
            return {"model": "fake-vlm"}

        def describe(self, prompt: str, image: bytes, *, timeout_s: float = 120) -> str:
            _assert_backup_window_unblocked()
            return "画面文字"

    vr = svc.vision_sample(rid, provider=_CheckingVision())
    assert vr.state == "completed"
    assert svc._write_coord.in_flight == 0


def test_fetch_executor_and_bg_capture_canonical_url_expected_owner_and_nonblocking(
    tmp_path: Path,
) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "bgcap")
    svc = ClipService(cfg)

    seen_calls: list[dict[str, object]] = []
    renew_observed = threading.Event()

    def _plugin_capture(service, job_id, identity, *, expected_owner=None):
        # Must run outside WriteCoordinator.session_guard()!
        assert service._write_coord.in_flight == 0
        service.begin_backup_window(drain_timeout=0.3)
        service.end_backup_window()

        # Verify lease heartbeat renews while we run briefly (short lease=0.3s).
        with service.catalog_connection() as c:
            initial_exp = c.execute(
                "SELECT lease_expires_at FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()[0]
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            time.sleep(0.05)
            with service.catalog_connection() as c:
                cur_exp = c.execute(
                    "SELECT lease_expires_at FROM jobs WHERE job_id=?", (job_id,)
                ).fetchone()[0]
            if cur_exp and initial_exp and cur_exp > initial_exp:
                renew_observed.set()
                break

        seen_calls.append(
            {
                "submitted_url": identity.submitted_url,
                "platform": identity.identity.platform,
                "native_id": identity.identity.native_id,
                "expected_owner": expected_owner,
            }
        )
        with service._session() as (_conn, queue):
            queue.transition(job_id, JobState.PROBING, expected_owner=expected_owner)
            queue.transition(job_id, JobState.METADATA_SAVED, expected_owner=expected_owner)
            queue.transition(job_id, JobState.CONTENT_SAVED, expected_owner=expected_owner)
            queue.transition(job_id, JobState.COMPLETED, expected_owner=expected_owner)
        return CaptureOutcome(
            job_id=job_id,
            resource_id="rb1",
            capture_id=None,
            state=JobState.COMPLETED,
            coverage_mode="metadata_only",
            capture_dir=None,
            error_category=None,
        )

    plugin = Plugin(
        name="test-demo-vid",
        platforms=(
            PlatformPlugin(
                id="demo_vid",
                label="DemoVid",
                source_kind="demo_vid",
                is_video=True,
                build_playback=lambda nid, part_id=None, extra=None: {
                    "watch_url": f"https://demo.example.com/video/{nid}"
                },
                capture=_plugin_capture,
            ),
        ),
    )
    reset_plugins()
    register_plugin(plugin)
    try:
        # Resource with 0 captures (fresh video_ingest row): canonical URL must be resolved!
        jid = new_ulid()
        with svc.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
                "VALUES ('rb1', 'demo_vid', 'BV1demo123', 'video', 'Demo')"
            )
            conn.execute(
                "INSERT INTO jobs(job_id, resource_id, kind, state, permissions) "
                "VALUES (?, 'rb1', 'capture', 'queued', '{}')",
                (jid,),
            )
            conn.execute(
                "INSERT INTO catalog_meta(key, value) VALUES (?, '{}')",
                (f"{BG_CAPTURE_JOB_PREFIX}{jid}",),
            )
            conn.commit()

        result = run_bg_capture_job(svc, owner="bg-owner-1", lease_seconds=0.3)
        assert result is not None and result["state"] == "completed"
        assert renew_observed.is_set()
        assert seen_calls == [
            {
                "submitted_url": "https://demo.example.com/video/BV1demo123",
                "platform": "demo_vid",
                "native_id": "BV1demo123",
                "expected_owner": "bg-owner-1",
            }
        ]

        # Also test _fetch_executor directly with 0 captures + expected_owner forwarding.
        jid2 = new_ulid()
        with svc.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO jobs(job_id, resource_id, kind, state, permissions, owner, "
                "lease_expires_at) "
                "VALUES (?, 'rb1', 'capture', 'queued', '{}', 'exec-owner-2', "
                "'2099-01-01T00:00:00.000Z')",
                (jid2,),
            )
            conn.commit()
        seen_calls.clear()
        executor = svc._fetch_executor()
        with svc._short_session() as (sconn, squeue):
            out = executor(sconn, squeue, jid2, "rb1", expected_owner="exec-owner-2")
        assert out.state is JobState.COMPLETED
        assert seen_calls[0]["submitted_url"] == "https://demo.example.com/video/BV1demo123"
        assert seen_calls[0]["expected_owner"] == "exec-owner-2"
    finally:
        reset_plugins()


def test_is_dirty_video_title_fixes_tautology_and_placeholders() -> None:
    # Whitespace normalization tautology fixed!
    assert is_dirty_video_title("  My   Video  ", "My Video") is True
    assert is_dirty_video_title("My Video", "My Video") is False
    # Generic platform & raw URL placeholders replaced cleanly
    assert is_dirty_video_title("YouTube", "Actual Talk Title", platform="youtube") is True
    assert is_dirty_video_title("youtube", "Actual Talk Title", platform="youtube") is True
    assert (
        is_dirty_video_title(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "Actual Talk Title",
            platform="youtube",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        is True
    )
    assert (
        is_dirty_video_title(
            "www.youtube.com/watch?v=dQw4w9WgXcQ",
            "Actual Talk Title",
            platform="youtube",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )
        is True
    )
    assert is_dirty_video_title("My Talk - YouTube", "My Talk", platform="youtube") is True
    # Clean custom title is NOT clobbered
    assert (
        is_dirty_video_title("Custom Clean Title", "Different Title", platform="youtube")
        is False
    )
    # Placeholder is not replaced by the same placeholder
    assert is_dirty_video_title("YouTube", "YouTube", platform="youtube") is False
