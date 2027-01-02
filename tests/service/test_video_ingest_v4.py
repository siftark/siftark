"""Tests for Native Messaging v4, video metadata, capture queue, ranking, and ASR readiness."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from siftark.adapters.youtube.extract import parse_dump_json
from siftark.application.capabilities.actions import start_local_transcription
from siftark.application.capabilities.context import InteractionContext
from siftark.application.collection import check_links
from siftark.application.workspace import Workspace
from siftark.asr.destination import is_local_asr_ready, probe_local_asr
from siftark.desktop.native_host import HEADER, ORIGIN, serve
from siftark.identity import IdentityError
from siftark.jobs import JobQueue, JobState, new_ulid
from siftark.jobs.asr_worker import _asr_allows_auto_summary, _asr_summary_scope
from siftark.objects.writer import CaptureWriter
from siftark.plugins import PlatformPlugin, Plugin, register_plugin, reset_plugins
from siftark.policy import Policy, PolicyEngine
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.service import ClipService, default_config, init_library
from siftark.service.actions import retry_stage
from siftark.service.backup import restore_check, snapshot_library
from siftark.service.browser_clips import save_clip
from siftark.service.browser_pages import save_rich_page_clip
from siftark.service.browser_records import CLIPS, Clip, RichPageClip
from siftark.service.capture_select import select_capture
from siftark.service.resource_state import ACTION_TRANSCRIBE, inspect_resource_state
from siftark.service.stages import finalize_content_ready
from siftark.service.video_experience import content_sources, makeup_status, vision_summary
from siftark.service.video_intake import (
    BG_CAPTURE_JOB_PREFIX,
    BROWSER_DELIVERY_PREFIX,
    claim_bg_capture_job,
    enqueue_video_reparse,
    is_bg_capture_job,
    list_bg_capture_job_ids,
    run_bg_capture_job,
)
from siftark.service.video_metadata import (
    MAX_DESCRIPTION_CHARS,
    VIDEO_META_SUPPLEMENT_PREFIX,
    VIDEO_METADATA_ARTIFACT_KIND,
    VIDEO_METADATA_SCHEMA,
    clean_video_title,
    normalize_video_metadata,
    read_video_metadata,
    write_video_metadata_artifact,
    write_video_metadata_supplement,
)


def _frame(obj: dict) -> bytes:
    payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return HEADER.pack(len(payload)) + payload


def _decode_one(raw: bytes) -> dict:
    assert HEADER.unpack(raw[:4])[0] == len(raw) - 4
    return json.loads(raw[4:])


def _send(cfg, obj: dict) -> dict:
    out = BytesIO()
    serve(BytesIO(_frame(obj)), out, ORIGIN, cfg)
    return _decode_one(out.getvalue())


@pytest.fixture
def cfg(tmp_path: Path):
    c = default_config(tmp_path / "vault")
    init_library(c)
    return c


class _FakeYtRunner:
    def __init__(self, payload: dict, vtt: str | None = None) -> None:
        self._payload = payload
        self._vtt = vtt

    def dump_single_json(self, _url: str) -> dict:
        return self._payload

    def download_subtitle(self, _url: str, lang_key: str, *, auto: bool, dest: Path) -> Path:
        assert self._vtt is not None
        out = dest.parent / f"{dest.name}.{lang_key}.vtt"
        out.write_text(self._vtt, encoding="utf-8")
        return out

    def version(self) -> str:
        return "2026.12.01"


# ---------------------------------------------------------------------------
# 1. Native Messaging v4 probes, validation, receipt allowlist & compatibility
# ---------------------------------------------------------------------------


def test_v4_capabilities_and_receipt_isolation(cfg):
    assert _send(cfg, {"v": 1, "op": "capabilities", "target": "v4_video"}) == {
        "v": 1,
        "status": "v4_video",
    }
    assert _send(cfg, {"v": 1, "op": "capabilities", "target": "v4_receipt"}) == {
        "v": 1,
        "status": "v4_receipt",
    }

    # v1-v3 replies remain exact 2-field envelopes.
    v1_reply = _send(
        cfg, {"v": 1, "op": "save", "mode": "link", "url": "https://example.org/legacy"}
    )
    assert v1_reply == {"v": 1, "status": "linked"}

    # v4 video_ingest returns strict 6-field receipt with zero paths/titles/notes/ids.
    delivery = str(uuid.uuid4())
    v4_reply = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "video_ingest",
            "delivery_id": delivery,
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42",
            "title": "Sample Clip - YouTube",
            "cover_preview_url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
            "note": "private note text",
            "tags": ["research"],
        },
    )
    assert set(v4_reply) == {
        "v",
        "status",
        "saved_as",
        "queued_capture",
        "images_saved",
        "images_failed",
    }
    assert v4_reply == {
        "v": 4,
        "status": "saved",
        "saved_as": "video_ingest",
        "queued_capture": True,
        "images_saved": 0,
        "images_failed": 0,
    }

    # Replaying the exact delivery_id is idempotent and does not enqueue a second job.
    dup_reply = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "video_ingest",
            "delivery_id": delivery,
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "Sample Clip - YouTube",
            "note": "private note text",
            "tags": ["research"],
        },
    )
    assert dup_reply["status"] == "exists"
    assert dup_reply["queued_capture"] is False

    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.row_factory = sqlite3.Row
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE kind='capture'").fetchone()[0] == 1
        meta_keys = [r[0] for r in db.execute("SELECT key FROM catalog_meta").fetchall()]
        assert f"{BROWSER_DELIVERY_PREFIX}{delivery}" in meta_keys
        bg_keys = [k for k in meta_keys if k.startswith(BG_CAPTURE_JOB_PREFIX)]
        assert len(bg_keys) == 1
        # Raw request/note/title/url never written into catalog_meta.
        raw_vals = " ".join(
            str(r[0]) for r in db.execute("SELECT value FROM catalog_meta").fetchall()
        )
        assert "private note text" not in raw_vals
        assert "Sample Clip" not in raw_vals
        assert "hqdefault.jpg" not in raw_vals

        res = db.execute(
            "SELECT content_type, title FROM resources WHERE platform='youtube'"
        ).fetchone()
        assert res["content_type"] == "video"
        assert res["title"] == "Sample Clip"


@pytest.mark.parametrize(
    "extra",
    [
        {"text": "dom scrape"},
        {"blocks": []},
        {"media": []},
        {"comments": []},
        {"cookies": "session=abc"},
        {"path": "/etc/passwd"},
        {"permissions": {"asr": True}},
        {"delivery_id": "not-a-uuid"},
    ],
)
def test_v4_video_ingest_rejects_forbidden_fields(cfg, extra):
    req = {
        "v": 4,
        "op": "save",
        "mode": "video_ingest",
        "delivery_id": str(uuid.uuid4()),
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        **extra,
    }
    reply = _send(cfg, req)
    assert reply["v"] == 4
    assert reply["status"] == "blocked"
    assert reply["queued_capture"] is False
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM resources").fetchone()[0] == 0


@pytest.mark.parametrize(
    "bad_cover",
    [
        "http://127.0.0.1/cover.jpg",
        "http://example.org/cover.jpg",
        "https://example.org:8443/cover.jpg",
        "https://user:pass@example.org/cover.jpg",
    ],
)
def test_v4_video_ingest_drops_invalid_cover_preview_url(cfg, bad_cover):
    reply = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "video_ingest",
            "delivery_id": str(uuid.uuid4()),
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "Valid Video",
            "cover_preview_url": bad_cover,
        },
    )
    assert reply["v"] == 4
    assert reply["status"] == "saved"
    assert reply["queued_capture"] is True
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        meta_vals = " ".join(
            str(r[0]) for r in db.execute("SELECT value FROM catalog_meta").fetchall()
        )
        assert bad_cover not in meta_vals
        assert '"has_cover_preview":false' in meta_vals


def test_v4_rich_page_accepts_has_video_with_title_only():
    clip = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/empty-caption-video",
            "title": "Empty Caption Video",
            "has_video": True,
        }
    )
    assert clip.has_video is True and clip.title == "Empty Caption Video"
    with pytest.raises(ValueError):
        RichPageClip.model_validate(
            {
                "v": 3,
                "op": "save",
                "mode": "page_rich",
                "url": "https://example.org/empty-no-title",
                "title": "",
                "has_video": True,
            }
        )


def test_v4_wrapper_around_v1_and_v2_and_v3_reports_exact_receipt(cfg):
    # Minimal 1x1 PNG encoded as base64 chart.
    png_b64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    reply = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/article-with-chart",
            "title": "Chart Article",
            "blocks": [{"type": "paragraph", "text": "Hello world"}],
            "media": [{"ordinal": 1, "role": "chart", "png_b64": png_b64}],
        },
    )
    assert reply == {
        "v": 4,
        "status": "saved",
        "saved_as": "page_rich",
        "queued_capture": False,
        "images_saved": 1,
        "images_failed": 0,
    }
    link_reply = _send(
        cfg,
        {"v": 4, "op": "save", "mode": "link", "url": "https://example.org/v4-link"},
    )
    assert link_reply == {
        "v": 4,
        "status": "linked",
        "saved_as": "link",
        "queued_capture": False,
        "images_saved": 0,
        "images_failed": 0,
    }
    sel_reply = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "selection",
            "url": "https://example.org/v4-sel",
            "title": "Selection Page",
            "text": "Selected passage",
        },
    )
    assert sel_reply == {
        "v": 4,
        "status": "excerpt",
        "saved_as": "selection",
        "queued_capture": False,
        "images_saved": 0,
        "images_failed": 0,
    }
    post_reply = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "post_rich",
            "scope": "detail",
            "url": "https://x.com/alice/status/1234567890",
            "main": {"id": "1234567890", "handle": "alice", "text": "Post body"},
        },
    )
    assert post_reply == {
        "v": 4,
        "status": "saved",
        "saved_as": "post_rich",
        "queued_capture": False,
        "images_saved": 0,
        "images_failed": 0,
    }


def test_clips_sql_uses_generic_bookmark_adapter_matching():
    import re

    assert "social_bookmark" in CLIPS
    assert "LIKE '%_bookmark'" in CLIPS
    in_clause = re.search(r"c\.adapter\s+IN\s*\(([^)]+)\)", CLIPS)
    assert in_clause is not None
    literals = {m.group(1) for m in re.finditer(r"'([^']+)'", in_clause.group(1))}
    assert literals == {"browser_clip", "social_bookmark"}


def test_r2_b5_v4_needs_content_preserved_not_retry(cfg):
    empty_video_page = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/empty-video-only",
            "title": "Video With No Captions",
            "has_video": True,
        },
    )
    assert empty_video_page == {
        "v": 4,
        "status": "needs_content",
        "saved_as": "page_rich",
        "queued_capture": False,
        "images_saved": 0,
        "images_failed": 0,
    }
    empty_bm = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "bookmark_visible",
            "url": "https://x.com/bob/status/9876543210",
        },
    )
    assert empty_bm == {
        "v": 4,
        "status": "needs_content",
        "saved_as": "post_rich",
        "queued_capture": False,
        "images_saved": 0,
        "images_failed": 0,
    }


# ---------------------------------------------------------------------------
# 2. Schema v9 video_metadata & title cleaning
# ---------------------------------------------------------------------------


def test_video_metadata_normalize_artifact_and_supplement_fallback(cfg):
    payload = normalize_video_metadata(
        duration_s=125.5,
        duration_estimated=False,
        upload_date="20261205",
        description="Line 1 https://example.org/a?sig=secret&token=xyz " + ("x" * 20_000),
        chapters=[
            {"start_time": 60.0, "end_time": 120.0, "title": "Part Two"},
            {"start_time": 0.0, "end_time": 60.0, "title": "Intro"},
        ],
    )
    assert payload["schema"] == VIDEO_METADATA_SCHEMA
    assert payload["duration_s"] == 125.5
    assert payload["duration_estimated"] is False
    # Date-only upload_date must NOT fabricate UTC midnight.
    assert payload["published_at"] == "2026-12-05"
    assert len(payload["description"]) <= MAX_DESCRIPTION_CHARS
    assert "secret" not in payload["description"]
    assert [c["title"] for c in payload["chapters"]] == ["Intro", "Part Two"]
    assert payload["chapters"][0]["start_ms"] == 0

    rid_meta = new_ulid()
    cid_meta = new_ulid()
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES (?, 'youtube', 'dQw4w9WgXcQ', NULL, 'video')",
            (rid_meta,),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,coverage_mode,dir) VALUES "
            "(?, ?, 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',"
            "'2026-12-05T00:00:00Z','public','metadata_only',?)",
            (cid_meta, rid_meta, f"objects/{rid_meta}/captures/{cid_meta}"),
        )
        db.commit()

        write_video_metadata_supplement(
            db, cid_meta, {"duration_s": 10, "description": "from supplement"}
        )
        fallback = read_video_metadata(db, cfg.library_root, cid_meta)
        assert fallback is not None and fallback["description"] == "from supplement"

        writer = CaptureWriter(cfg.library_root, rid_meta, cid_meta)
        rec = write_video_metadata_artifact(writer, payload, library_root=cfg.library_root)
        db.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (new_ulid(), cid_meta, VIDEO_METADATA_ARTIFACT_KIND, rec.path, rec.mime, rec.bytes, rec.sha256),  # noqa: E501
        )
        db.commit()

        preferred = read_video_metadata(db, cfg.library_root, cid_meta)
        assert preferred is not None
        assert preferred["published_at"] == "2026-12-05"
        assert preferred["chapters"][0]["title"] == "Intro"


def test_clean_video_title_uses_builtin_and_plugin_hook():
    assert clean_video_title("Demo Video - YouTube", platform="youtube") == "Demo Video"
    try:
        register_plugin(
            Plugin(
                name="test-video-title-plugin",
                platforms=(
                    PlatformPlugin(
                        id="demo_vid",
                        label="Demo Video",
                        source_kind="demo_vid",
                        is_video=True,
                        clean_title=lambda t: t.removesuffix(" _DemoSuffix"),
                    ),
                ),
            )
        )
        assert clean_video_title("Hello World _DemoSuffix", platform="demo_vid") == "Hello World"
    finally:
        reset_plugins()


# ---------------------------------------------------------------------------
# 3. Scoped bg capture lane, prepare_refetch guard, and end-to-end YouTube run
# ---------------------------------------------------------------------------


def test_bg_capture_lane_isolation_and_prepare_refetch_safety(cfg):
    service = ClipService(cfg)
    ws = Workspace(service)
    try:
        # Insert one unscoped manual capture job and one bg_capture_job.
        with service.catalog_connection() as conn:
            queue = JobQueue(conn, PolicyEngine(service.policy))
            conn.execute(
                "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
                "VALUES ('r-manual','web','https://example.org/manual',NULL,'article')"
            )
            conn.commit()
            manual_job = queue.new_job("r-manual")

        reply = _send(
            cfg,
            {
                "v": 4,
                "op": "save",
                "mode": "video_ingest",
                "delivery_id": str(uuid.uuid4()),
                "url": "https://www.youtube.com/watch?v=abcdefghijk",
                "title": "Test YT - YouTube",
            },
        )
        assert reply["queued_capture"] is True

        with service.catalog_connection() as conn:
            bg_ids = list_bg_capture_job_ids(conn)
            assert len(bg_ids) == 1
            bg_id = bg_ids[0]
            assert is_bg_capture_job(conn, bg_id) is True
            assert is_bg_capture_job(conn, manual_job) is False
            bg_rid = conn.execute(
                "SELECT resource_id FROM jobs WHERE job_id=?", (bg_id,)
            ).fetchone()[0]
            # Age updated_at past CAPTURE_CONNECT_SECONDS; prepare_refetch must NOT cancel it.
            conn.execute(
                "UPDATE jobs SET updated_at='2020-01-01T00:00:00.000Z' WHERE job_id=?",
                (bg_id,),
            )
            conn.commit()

        assert ws.prepare_refetch(bg_rid) is True

        with service.catalog_connection() as conn:
            state = conn.execute("SELECT state FROM jobs WHERE job_id=?", (bg_id,)).fetchone()[0]
            assert state == "queued"
            q = JobQueue(conn, PolicyEngine(service.policy))
            claimed = claim_bg_capture_job(conn, q, "worker-1")
            assert claimed is not None and claimed.job_id == bg_id
            # Second claim returns None — never grabs manual_job!
            assert claim_bg_capture_job(conn, q, "worker-2") is None
            q.release(bg_id, "worker-1")
    finally:
        ws.close()


def test_run_bg_capture_job_youtube_persists_metadata_and_enqueues_stages(cfg):
    # Seed a legacy browser_page clip with a dirty suffix title so v4 + capture upgrades it.
    save_rich_page_clip(
        cfg,
        RichPageClip(
            v=3,
            op="save",
            mode="page_rich",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            title="Dirty Browser Title - YouTube",
            blocks=[{"type": "paragraph", "text": "scraped chrome"}],
        ),
    )
    _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "video_ingest",
            "delivery_id": str(uuid.uuid4()),
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "",
        },
    )
    runner = _FakeYtRunner(
        {
            "id": "dQw4w9WgXcQ",
            "title": "Clean YT Title - YouTube",
            "uploader": "Channel Name",
            "duration": 120,
            "upload_date": "20261102",
            "description": "Video overview text",
            "chapters": [{"start_time": 0, "end_time": 60, "title": "Opening"}],
            "subtitles": {"zh-Hans": [{"ext": "vtt", "name": "Chinese"}]},
        },
        vtt="WEBVTT\n\n00:00:00.000 --> 00:00:10.000\n你好世界\n",
    )
    service = ClipService(cfg, youtube_runner=runner)
    res = run_bg_capture_job(service, owner="cap-worker")
    assert res is not None and res["state"] == "completed"
    cid = res["capture_id"]
    rid = res["resource_id"]
    assert cid is not None

    with service.catalog_connection() as conn:
        assert list_bg_capture_job_ids(conn) == []
        cap = conn.execute(
            "SELECT published_at FROM captures WHERE capture_id=?", (cid,)
        ).fetchone()
        assert cap["published_at"] == "2026-11-02"
        title = conn.execute(
            "SELECT title FROM resources WHERE resource_id=?", (rid,)
        ).fetchone()[0]
        assert title == "Clean YT Title"
        meta = read_video_metadata(conn, cfg.library_root, cid)
        assert meta is not None
        assert meta["description"] == "Video overview text"
        assert meta["chapters"][0]["title"] == "Opening"
        stage_kinds = {
            r[0]
            for r in conn.execute(
                "SELECT kind FROM jobs WHERE capture_id=? AND state='queued'", (cid,)
            ).fetchall()
        }
        assert stage_kinds == {"summarize", "index"}

    # enqueue_video_reparse re-queues cleanly on a completed video resource.
    reparse = enqueue_video_reparse(service, rid)
    assert reparse["ok"] is True and reparse["status"] == "queued"
    assert reparse["queued_capture"] is True


# ---------------------------------------------------------------------------
# 4. Capture ranking, legacy browser video upgrade & YouTube default_ctype
# ---------------------------------------------------------------------------


def test_youtube_browser_clips_and_pages_use_video_content_type(cfg):
    save_clip(
        cfg,
        Clip(v=1, op="save", mode="link", url="https://www.youtube.com/watch?v=12345678901"),
    )
    save_rich_page_clip(
        cfg,
        RichPageClip(
            v=3,
            op="save",
            mode="page_rich",
            url="https://www.youtube.com/watch?v=abcdefghijk",
            title="YT Page - YouTube",
            blocks=[{"type": "paragraph", "text": "scraped ui chrome"}],
        ),
    )
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        ctypes = dict(db.execute("SELECT native_id, content_type FROM resources").fetchall())
    assert ctypes["12345678901"] == "video"
    assert ctypes["abcdefghijk"] == "video"


def test_capture_select_video_ranking_and_legacy_upgrade(cfg):
    save_rich_page_clip(
        cfg,
        RichPageClip(
            v=3,
            op="save",
            mode="page_rich",
            url="https://www.youtube.com/watch?v=abcdefghijk",
            title="Scraped - YouTube",
            blocks=[{"type": "paragraph", "text": "chrome block"}],
        ),
    )
    service = ClipService(cfg)
    ws = Workspace(service)
    try:
        checked = check_links(ws, ["https://www.youtube.com/watch?v=abcdefghijk"])
        assert checked[0]["status"] == "new"
        assert checked[0]["upgrade"] is True

        with service.catalog_connection() as conn:
            rid = checked[0]["id"]
            legacy_cid = conn.execute(
                "SELECT capture_id FROM captures WHERE resource_id=?", (rid,)
            ).fetchone()[0]
            # Standard video metadata_only must outrank legacy browser_page text.
            conn.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
                "('c-std-meta',?,'https://www.youtube.com/watch?v=abcdefghijk',"
                "'2026-01-01T00:00:00Z','public','youtube','metadata_only',0,'')",
                (rid,),
            )
            conn.commit()
            sel_meta = select_capture(conn, rid, library_root=cfg.library_root)
            assert sel_meta.capture_id == "c-std-meta"
            # Explicit capture_id remains authoritative.
            assert (
                select_capture(conn, rid, legacy_cid, library_root=cfg.library_root).capture_id
                == legacy_cid
            )
            # Standard video with subtitle span beats metadata_only even if older.
            conn.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
                "('c-std-sub',?,'https://www.youtube.com/watch?v=abcdefghijk',"
                "'2025-01-01T00:00:00Z','public','youtube','platform_subtitle',1,'')",
                (rid,),
            )
            conn.execute(
                "INSERT INTO documents(doc_id,capture_id,ord,start_ms,end_ms,text,origin) "
                "VALUES ('d-sub','c-std-sub',0,0,1000,'字幕内容','ai_subtitle')"
            )
            conn.commit()
            sel_sub = select_capture(conn, rid, library_root=cfg.library_root)
            assert sel_sub.capture_id == "c-std-sub"

        # JobQueue.submit upgrades legacy-only video resource instead of returning duplicate.
        with service.catalog_connection() as conn:
            conn.execute("DELETE FROM documents WHERE capture_id='c-std-sub'")
            conn.execute("DELETE FROM captures WHERE capture_id IN ('c-std-meta','c-std-sub')")
            conn.commit()
            from siftark.identity import parse

            res = JobQueue(conn, PolicyEngine(service.policy)).submit(
                parse("https://www.youtube.com/watch?v=abcdefghijk")
            )
            assert res.duplicate is False
            assert res.created_resource is False
    finally:
        ws.close()


# ---------------------------------------------------------------------------
# 5. Legacy origin=NULL, capture-scoped makeup/vision, local ASR & backup
# ---------------------------------------------------------------------------


def test_legacy_null_origin_recognized_conservatively(cfg):
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES ('r-old','youtube','oldvid12345',NULL,'video')"
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
            "('c-old-ok','r-old','https://www.youtube.com/watch?v=oldvid12345',"
            "'2026-10-05T00:00:00Z','public','youtube','platform_subtitle',1,'')"
        )
        db.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,start_ms,end_ms,text,origin) "
            "VALUES ('d-old-1','c-old-ok',0,0,5000,'old cue text',NULL)"
        )
        db.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES ('a-old-1','c-old-ok','transcript_readable','t.md','text/markdown',1,'aa')"
        )
        db.commit()

        cs = content_sources(db, "c-old-ok")
        assert cs.has_subtitle is True
        st = inspect_resource_state(db, cfg.library_root, None, resource_id="r-old")
        assert st["transcription"]["state"] == "has_platform_subtitle"
        ms = makeup_status(db, "r-old")
        assert ms.reasons == ()

        # Historical failed job on an older capture must not taint the newer healthy capture.
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
            "('c-old-prev','r-old','https://www.youtube.com/watch?v=oldvid12345',"
            "'2026-10-04T00:00:00Z','public','youtube','metadata_only',0,'')"
        )
        db.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,last_error,permissions) "
            "VALUES ('j-old','r-old','c-old-prev','capture','awaiting_deep_read',NULL,'{}')"
        )
        db.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES ('a-frm','c-old-prev','frame','f.png','image/png',1,'bb')"
        )
        db.commit()
        assert makeup_status(db, "r-old").reasons == ()
        vs = vision_summary(db, "r-old")
        assert vs is not None
        assert vs.frames == 0
        assert vs.frames_note is not None and "历史版本" in vs.frames_note


def test_local_asr_ready_and_one_click_start_local_transcription(cfg):
    pol_dict = json.loads(json.dumps(DEFAULT_POLICY_DICT))
    pol_dict["asr"] = {
        **DEFAULT_POLICY_DICT["asr"],
        "endpoint": "http://127.0.0.1:8000/v1/audio/transcriptions",
    }
    policy = Policy.from_dict(pol_dict)
    ok_transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, json={"data": [{"id": "whisper-local"}]})
    )
    empty_model_transport = httpx.MockTransport(lambda _r: httpx.Response(200, json={"data": []}))
    unauth_transport = httpx.MockTransport(lambda _r: httpx.Response(401))

    assert is_local_asr_ready(policy, transport=ok_transport)["ready"] is True
    assert is_local_asr_ready(policy, transport=unauth_transport)["ready"] is False
    assert is_local_asr_ready(policy, transport=empty_model_transport)["reason"] == "model_missing"

    cfg.policy_path.write_text(json.dumps(pol_dict), encoding="utf-8")
    try:
        register_plugin(
            Plugin(
                name="test-asr-video-plugin",
                platforms=(
                    PlatformPlugin(
                        id="demo_asr",
                        label="Demo ASR Video",
                        source_kind="demo_asr",
                        is_video=True,
                        supports_local_asr=True,
                    ),
                ),
            )
        )
        service = ClipService(cfg)
        with service.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type,title) "
                "VALUES ('r-asr','demo_asr','v1',NULL,'video','Demo Video')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
                "('c-asr','r-asr','https://demo.example/v1','2026-12-01T00:00:00Z',"
                "'public','demo_asr','metadata_only',0,'')"
            )
            conn.commit()

        # Untrusted or omitted caller is always blocked (B1).
        with pytest.raises(PermissionError):
            start_local_transcription(service, "r-asr", probe_transport=ok_transport)
        with pytest.raises(PermissionError):
            start_local_transcription(
                service,
                "r-asr",
                ctx=InteractionContext(caller="mcp"),
                probe_transport=ok_transport,
            )

        human = InteractionContext(caller="desktop_human")
        # Unverified 401 probe falls back to 2-step confirmation (no grant/job created).
        blocked = start_local_transcription(
            service, "r-asr", ctx=human, probe_transport=unauth_transport
        )
        assert blocked["ok"] is False and blocked["requires_confirmation"] is True

        # Verified loopback + model + 200 creates grant + queued asr job in one click.
        kicked: list[bool] = []
        started = start_local_transcription(
            service,
            "r-asr",
            ctx=human,
            on_kick=lambda: kicked.append(True),
            probe_transport=ok_transport,
        )
        assert started["ok"] is True and started["status"] == "queued"
        assert kicked == [True]

        with service.catalog_connection() as conn:
            req_row = conn.execute(
                "SELECT summary_text, params_json FROM action_requests WHERE action_id=?",
                (started["action_id"],),
            ).fetchone()
            job_perms = json.loads(
                conn.execute(
                    "SELECT permissions FROM jobs WHERE job_id=?",
                    (started["execution_job_id"],),
                ).fetchone()[0]
            )
            assert job_perms["cloud_processing"] == bool(
                service.policy.permissions_default.cloud_processing
            )
            if not job_perms["cloud_processing"]:
                assert "不自动发给云端摘要模型" in req_row["summary_text"]
                assert _asr_allows_auto_summary(conn, started["execution_job_id"], policy) is False
            else:
                assert "自动生成摘要" in req_row["summary_text"]
                assert _asr_allows_auto_summary(conn, started["execution_job_id"], policy) is True

        # Second click reuses active action idempotently.
        again = start_local_transcription(
            service, "r-asr", ctx=human, probe_transport=ok_transport
        )
        assert again["ok"] is True and again["status"] == "already_queued"
        assert again["action_id"] == started["action_id"]

        # Verify explicit cloud_processing=False ASR snapshot + non-local LLM queues index only.
        cloud_off_dict = json.loads(json.dumps(pol_dict))
        cloud_off_dict["permissions_default"]["cloud_processing"] = False
        cloud_off_dict["llm"] = {
            "provider": "openai",
            "base_url": "https://api.example.invalid/v1",
            "model": "cloud-model",
            "key_ref": "~/.secrets/no-key",
        }
        cloud_off_policy = Policy.from_dict(cloud_off_dict)
        cfg.policy_path.write_text(json.dumps(cloud_off_dict), encoding="utf-8")
        svc_off = ClipService(cfg)
        with svc_off.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type,title) "
                "VALUES ('r-asr-off','demo_asr','v2',NULL,'video','Cloud Off Video')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
                "('c-asr-off','r-asr-off','https://demo.example/v2','2026-12-01T00:00:00Z',"
                "'public','demo_asr','metadata_only',0,'')"
            )
            conn.commit()
        off_res = start_local_transcription(
            svc_off, "r-asr-off", ctx=human, probe_transport=ok_transport
        )
        assert off_res["ok"] is True
        with svc_off.catalog_connection() as conn:
            off_req = conn.execute(
                "SELECT summary_text, params_json FROM action_requests WHERE action_id=?",
                (off_res["action_id"],),
            ).fetchone()
            off_perms = json.loads(
                conn.execute(
                    "SELECT permissions FROM jobs WHERE job_id=?",
                    (off_res["execution_job_id"],),
                ).fetchone()[0]
            )
            assert off_perms["cloud_processing"] is False
            assert json.loads(off_req["params_json"])["auto_summary_scope"] == "none"
            assert "不自动发给云端摘要模型" in off_req["summary_text"]
            assert (
                _asr_allows_auto_summary(conn, off_res["execution_job_id"], cloud_off_policy)
                is False
            )
            conn.execute(
                "INSERT INTO documents(doc_id,capture_id,ord,text,origin) "
                "VALUES ('d-asr-off','c-asr-off',0,'transcript text','asr')"
            )
            conn.commit()
            created_off = finalize_content_ready(
                conn,
                cfg.library_root,
                "r-asr-off",
                "c-asr-off",
                policy=cloud_off_policy,
                include_summary=_asr_allows_auto_summary(
                    conn, off_res["execution_job_id"], cloud_off_policy
                ),
            )
            assert len(created_off) == 1
            kinds_off = [
                r[0]
                for r in conn.execute(
                    "SELECT kind FROM jobs WHERE capture_id='c-asr-off' AND kind IN ('index','summarize')"  # noqa: E501
                ).fetchall()
            ]
            assert kinds_off == ["index"]

        # Reusing an agent pending_confirmation card without cloud scope keeps cloud off.
        pol_on_dict = json.loads(json.dumps(pol_dict))
        pol_on_dict["permissions_default"]["cloud_processing"] = True
        cfg.policy_path.write_text(json.dumps(pol_on_dict), encoding="utf-8")
        svc_on = ClipService(cfg)
        with svc_on.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type,title) "
                "VALUES ('r-asr-card','demo_asr','v3',NULL,'video','Agent Card Video')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
                "('c-asr-card','r-asr-card','https://demo.example/v3','2026-12-01T00:00:00Z',"
                "'public','demo_asr','metadata_only',0,'')"
            )
            conn.execute(
                "INSERT INTO action_requests("
                "action_id, action_kind, resource_id, capture_id, caller, state, params_json, "
                "summary_text) VALUES ("
                "'a-card',?,'r-asr-card','c-asr-card','agent',"
                "'pending_confirmation','{}','不自动发给云端摘要模型')",
                (ACTION_TRANSCRIBE,),
            )
            conn.commit()
        reused = start_local_transcription(
            svc_on, "r-asr-card", ctx=human, probe_transport=ok_transport
        )
        assert reused["ok"] is True and reused["action_id"] == "a-card"
        with svc_on.catalog_connection() as conn:
            card_perms = json.loads(
                conn.execute(
                    "SELECT permissions FROM jobs WHERE job_id=?",
                    (reused["execution_job_id"],),
                ).fetchone()[0]
            )
            assert card_perms["cloud_processing"] is False
    finally:
        reset_plugins()


def test_finalize_content_ready_and_backup_manifest_omits_library_root(cfg, tmp_path: Path):
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES ('r-fin','web','https://example.org/fin',NULL,'article')"
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,coverage_mode,dir) VALUES "
            "('c-fin','r-fin','https://example.org/fin','2026-12-01T00:00:00Z',"
            "'public','full_text','')"
        )
        db.commit()
        # No readable doc/artifact yet -> enqueues nothing.
        assert finalize_content_ready(db, cfg.library_root, "r-fin", "c-fin") == []
        db.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,text,origin) "
            "VALUES ('d-fin','c-fin',0,'Ready body text','source')"
        )
        db.commit()
        created = finalize_content_ready(db, cfg.library_root, "r-fin", "c-fin")
        assert len(created) == 2

    # Backup manifest must omit host library_root while still passing restore_check.
    dest = tmp_path / "backup-out"
    res = snapshot_library(cfg.library_root, dest)
    assert res.ok is True
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert "library_root" not in manifest
    assert restore_check(dest).ok is True

    # Legacy manifest containing library_root still validates cleanly.
    manifest["library_root"] = str(cfg.library_root)
    (dest / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert restore_check(dest).ok is True


def test_parse_dump_json_captures_upload_date_timestamp_and_chapters():
    probe = parse_dump_json(
        {
            "id": "dQw4w9WgXcQ",
            "title": "Demo - YouTube",
            "uploader": "Creator",
            "duration": 90,
            "upload_date": "20260915",
            "timestamp": 1789430400,
            "chapters": [{"start_time": 0, "end_time": 45, "title": "Ch1"}],
        }
    )
    assert probe.upload_date == "20260915"
    assert probe.timestamp == 1789430400
    assert probe.chapters == ({"start_time": 0, "end_time": 45, "title": "Ch1"},)
    assert SimpleNamespace(ok=True).ok


# ---------------------------------------------------------------------------
# 6. Wave 2 Codex review regressions (B5, B5-overlay, B6, S1, S2, S3, S4, S10)
# ---------------------------------------------------------------------------


def test_b5_stale_bg_capture_recovery_and_expected_owner(cfg):
    service = ClipService(cfg)
    _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "video_ingest",
            "delivery_id": str(uuid.uuid4()),
            "url": "https://www.youtube.com/watch?v=stale123456",
            "title": "Stale Recovery",
        },
    )
    with service.catalog_connection() as conn:
        bg_id = list_bg_capture_job_ids(conn)[0]
        for state in ("probing", "metadata_saved", "content_saved", "processing"):
            conn.execute(
                "UPDATE jobs SET state=?, owner='dead-worker', "
                "lease_expires_at='2020-01-01T00:00:00.000Z', attempts=0 WHERE job_id=?",
                (state, bg_id),
            )
            conn.commit()
            assert bg_id in list_bg_capture_job_ids(conn)
            q = JobQueue(conn, PolicyEngine(service.policy))
            claimed = claim_bg_capture_job(conn, q, "new-worker")
            assert claimed is not None and claimed.job_id == bg_id
            assert claimed.state is JobState.QUEUED
            assert is_bg_capture_job(conn, bg_id) is True

        # Exhausted attempts terminate cleanly and drop the bg marker.
        conn.execute(
            "UPDATE jobs SET state='processing', owner='dead-worker', "
            "lease_expires_at='2020-01-01T00:00:00.000Z', attempts=2, max_attempts=3 "
            "WHERE job_id=?",
            (bg_id,),
        )
        conn.commit()
        q = JobQueue(conn, PolicyEngine(service.policy))
        assert claim_bg_capture_job(conn, q, "final-worker") is None
        assert conn.execute("SELECT state FROM jobs WHERE job_id=?", (bg_id,)).fetchone()[0] == (
            "unavailable"
        )
        assert is_bg_capture_job(conn, bg_id) is False


def test_r2_b1_local_only_asr_summarize_refuses_later_cloud_switch(cfg):
    from siftark.service.stages import run_due_stages

    local_llm_dict = json.loads(json.dumps(DEFAULT_POLICY_DICT))
    local_llm_dict["permissions_default"]["cloud_processing"] = False
    local_llm_dict["llm"] = {
        "provider": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "local-model",
        "key_ref": "~/.secrets/no-key",
        "allow_local_http": True,
    }
    local_policy = Policy.from_dict(local_llm_dict)
    cfg.policy_path.write_text(json.dumps(local_llm_dict), encoding="utf-8")
    rid, cid, asr_jid = new_ulid(), new_ulid(), new_ulid()
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type,title) "
            "VALUES (?,'youtube','r2b1vid1234',NULL,'video','Local Only Video')",
            (rid,),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
            "(?,?,'https://www.youtube.com/watch?v=r2b1vid1234','2026-12-01T00:00:00Z',"
            "'public','youtube','local_transcript',1,'')",
            (cid, rid),
        )
        db.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,text,origin) "
            "VALUES (?, ?, 0, 'local transcript content', 'asr')",
            (new_ulid(), cid),
        )
        db.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES (?, ?, ?, 'asr', 'completed', ?)",
            (asr_jid, rid, cid, json.dumps({"asr": True, "cloud_processing": False})),
        )
        db.commit()
        allow, summary_perms = _asr_summary_scope(db, asr_jid, local_policy)
        assert allow is True
        assert json.loads(summary_perms) == {"cloud_processing": False}
        finalize_content_ready(
            db,
            cfg.library_root,
            rid,
            cid,
            policy=local_policy,
            include_summary=allow,
            summary_permissions_json=summary_perms,
        )
        rows = {
            r["kind"]: (r["job_id"], r["permissions"])
            for r in db.execute(
                "SELECT job_id, kind, permissions FROM jobs "
                "WHERE capture_id=? AND kind IN ('summarize','index')",
                (cid,),
            ).fetchall()
        }
        assert set(rows) == {"summarize", "index"}
        summ_jid, summ_perms = rows["summarize"]
        assert json.loads(summ_perms) == {"cloud_processing": False}

    # Switch to cloud LLM + enable global cloud_processing before summarize executes.
    cloud_llm_dict = json.loads(json.dumps(DEFAULT_POLICY_DICT))
    cloud_llm_dict["permissions_default"]["cloud_processing"] = True
    cloud_llm_dict["llm"] = {
        "provider": "openai",
        "base_url": "https://api.example.invalid/v1",
        "model": "cloud-model",
        "key_ref": "~/.secrets/no-key",
    }
    cfg.policy_path.write_text(json.dumps(cloud_llm_dict), encoding="utf-8")
    calls: list[httpx.Request] = []

    def _fail_if_called(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, text="should never be called")

    cloud_svc = ClipService(cfg, transport=httpx.MockTransport(_fail_if_called))
    events = run_due_stages(cloud_svc, limit=1)
    assert calls == []
    assert any(e.job_id == summ_jid and e.outcome == "failed" for e in events)
    with cloud_svc.catalog_connection() as conn:
        row = conn.execute(
            "SELECT state, last_error FROM jobs WHERE job_id=?", (summ_jid,)
        ).fetchone()
        assert row["state"] == "unavailable"
        assert row["last_error"] == "cloud_not_allowed"

    # R2-B1a: retry_stage on summarize preserves {"cloud_processing": false}.
    retried = retry_stage(cloud_svc, rid, "summarize", cid)
    assert retried["ok"] is True and retried["status"] == "queued"
    retried_jid = retried["job_id"]
    assert retried_jid != summ_jid
    with cloud_svc.catalog_connection() as conn:
        r_row_p = conn.execute(
            "SELECT permissions FROM jobs WHERE job_id=?", (retried_jid,)
        ).fetchone()
        r_perms = json.loads(r_row_p[0])
        assert r_perms == {"cloud_processing": False}
    events_retry = run_due_stages(cloud_svc, limit=1)
    assert calls == []
    assert any(e.job_id == retried_jid and e.outcome == "failed" for e in events_retry)
    with cloud_svc.catalog_connection() as conn:
        r_row = conn.execute(
            "SELECT state, last_error FROM jobs WHERE job_id=?", (retried_jid,)
        ).fetchone()
        assert r_row["state"] == "unavailable"
        assert r_row["last_error"] == "cloud_not_allowed"

    # R2-B1b: approve_deep_read must not overwrite queued summarize job permissions.
    queued_summ = new_ulid()
    with cloud_svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES (?, ?, ?, 'summarize', 'queued', ?)",
            (queued_summ, rid, cid, json.dumps({"cloud_processing": False})),
        )
        conn.commit()
    cloud_svc.approve(rid, scopes=("asr",), capture_id=cid, channel="ui")
    with cloud_svc.catalog_connection() as conn:
        a_row_p = conn.execute(
            "SELECT permissions FROM jobs WHERE job_id=?", (queued_summ,)
        ).fetchone()
        after_perms = json.loads(a_row_p[0])
        assert after_perms == {"cloud_processing": False}


def test_r2_b2_null_lease_and_mid_publish_expiry_rollback(cfg, monkeypatch):
    import siftark.adapters.video_catalog as vc_mod
    from siftark.adapters.video_catalog import register_video_capture
    from siftark.jobs.queue import LeaseLostError

    service = ClipService(cfg)
    rid, cid, jid = new_ulid(), new_ulid(), new_ulid()
    manifest = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid,
        "submitted_url": "https://www.youtube.com/watch?v=r2b2vid1234",
        "resolved_page_url": "https://www.youtube.com/watch?v=r2b2vid1234",
        "canonical_identity": {"platform": "youtube", "native_id": "r2b2vid1234", "part_id": None},
        "captured_at": "2026-12-01T00:00:00Z",
        "access_state": "public",
        "published_at": None,
        "provenance": {"adapter": "youtube", "adapter_revision": "1"},
        "coverage": {"mode": "platform_subtitle", "complete": True, "missing": []},
        "artifacts": [],
    }
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES (?,'youtube','r2b2vid1234',NULL,'video')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,kind,state,owner,lease_expires_at,permissions) "
            "VALUES (?,?,'capture','probing','worker-a',NULL,'{}')",
            (jid, rid),
        )
        conn.commit()
        q = JobQueue(conn, PolicyEngine(service.policy))

        # (c) owner matches but lease_expires_at is NULL -> LeaseLostError, zero DB mutation.
        with pytest.raises(LeaseLostError):
            q.transition(jid, JobState.METADATA_SAVED, expected_owner="worker-a")
        with pytest.raises(LeaseLostError):
            register_video_capture(
                conn,
                job_id=jid,
                manifest=manifest,
                title="Should Not Commit",
                author="Chan",
                subtitle_spans=((0, 1000, "cue text"),),
                origin="manual_subtitle",
                expected_owner="worker-a",
            )
        assert conn.execute("SELECT state, capture_id FROM jobs WHERE job_id=?", (jid,)).fetchone()[
            0:2
        ] == ("probing", None)
        assert conn.execute("SELECT COUNT(*) FROM captures WHERE resource_id=?", (rid,)).fetchone()[
            0
        ] == 0

        # (d) Lease valid at BEGIN IMMEDIATE, expires before final UPDATE jobs -> full rollback.
        conn.execute(
            "UPDATE jobs SET lease_expires_at='2026-12-01T00:01:00.000Z' WHERE job_id=?",
            (jid,),
        )
        conn.commit()
        ticks = iter(["2026-12-01T00:00:30.000Z", "2026-12-01T00:02:00.000Z"])
        monkeypatch.setattr(vc_mod, "utc_now_iso", lambda: next(ticks))
        with pytest.raises(LeaseLostError):
            register_video_capture(
                conn,
                job_id=jid,
                manifest=manifest,
                title="Expired Mid Publish",
                author="Chan",
                subtitle_spans=((0, 1000, "cue text"),),
                origin="manual_subtitle",
                expected_owner="worker-a",
            )
        assert conn.execute("SELECT COUNT(*) FROM captures WHERE capture_id=?", (cid,)).fetchone()[
            0
        ] == 0
        assert conn.execute("SELECT COUNT(*) FROM documents WHERE capture_id=?", (cid,)).fetchone()[
            0
        ] == 0
        assert conn.execute("SELECT capture_id FROM jobs WHERE job_id=?", (jid,)).fetchone()[0] is (
            None
        )


def test_b5_expected_owner_mismatch_blocks_youtube_publish(cfg):
    from siftark.adapters.youtube.pipeline import capture_youtube_video
    from siftark.identity import parse

    service = ClipService(cfg)
    payload = {
        "id": "ownerchk123",
        "title": "Owner Test",
        "uploader": "Channel",
        "duration": 60,
        "subtitles": {"en": [{"ext": "vtt", "name": "English"}]},
    }
    vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:05.000\nhello\n"
    runner = _FakeYtRunner(payload, vtt=vtt)

    # (a) Active new owner: state, owner, capture_id, attempts stay untouched.
    with service.catalog_connection() as conn:
        q = JobQueue(conn, PolicyEngine(service.policy))
        sub = q.submit(parse("https://www.youtube.com/watch?v=ownerchk123"))
        for dummy_cid in ("c-existing", "c-done", "c-b-live"):
            conn.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,coverage_mode,dir) VALUES "
                "(?,?,'https://www.youtube.com/watch?v=ownerchk123','2026-12-01T00:00:00Z',"
                "'public','metadata_only','')",
                (dummy_cid, sub.resource_id),
            )
        conn.execute(
            "UPDATE jobs SET state='probing', owner='other-worker', attempts=1, "
            "capture_id='c-existing', lease_expires_at='2099-01-01T00:00:00.000Z' "
            "WHERE job_id=?",
            (sub.job_id,),
        )
        conn.commit()
        outcome = capture_youtube_video(
            conn,
            q,
            sub.job_id,
            library_root=cfg.library_root,
            runner=runner,
            submitted_url="https://www.youtube.com/watch?v=ownerchk123",
            policy=service.policy,
            expected_owner="stale-worker",
        )
        assert outcome.next_action == "lease_lost"
        row = conn.execute(
            "SELECT state, owner, capture_id, attempts, last_error FROM jobs WHERE job_id=?",
            (sub.job_id,),
        ).fetchone()
        assert tuple(row) == ("probing", "other-worker", "c-existing", 1, None)
        assert conn.execute(
            "SELECT COUNT(*) FROM captures WHERE resource_id=?", (sub.resource_id,)
        ).fetchone()[0] == 3

    # (b) Completed/released owner=NULL row stays untouched.
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='completed', owner=NULL, capture_id='c-done', "
            "attempts=0, lease_expires_at=NULL WHERE job_id=?",
            (sub.job_id,),
        )
        conn.commit()
        q = JobQueue(conn, PolicyEngine(service.policy))
        outcome_done = capture_youtube_video(
            conn,
            q,
            sub.job_id,
            library_root=cfg.library_root,
            runner=runner,
            submitted_url="https://www.youtube.com/watch?v=ownerchk123",
            policy=service.policy,
            expected_owner="stale-worker",
        )
        assert outcome_done.next_action == "lease_lost"
        row_done = conn.execute(
            "SELECT state, owner, capture_id, attempts, last_error FROM jobs WHERE job_id=?",
            (sub.job_id,),
        ).fetchone()
        assert tuple(row_done) == ("completed", None, "c-done", 0, None)

    # (c) Mid-pipeline lease takeover during publish leaves new owner untouched (no failure write).
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='queued', owner='worker-a', capture_id=NULL, "
            "attempts=0, lease_expires_at='2099-01-01T00:00:00.000Z' WHERE job_id=?",
            (sub.job_id,),
        )
        conn.commit()

        class _TakeoverRunner(_FakeYtRunner):
            def dump_single_json(self, _url: str) -> dict:
                conn.execute(
                    "UPDATE jobs SET owner='worker-b', attempts=0, "
                    "capture_id='c-b-live', lease_expires_at='2099-01-01T00:00:00.000Z' "
                    "WHERE job_id=?",
                    (sub.job_id,),
                )
                conn.commit()
                return payload

        q = JobQueue(conn, PolicyEngine(service.policy))
        outcome_mid = capture_youtube_video(
            conn,
            q,
            sub.job_id,
            library_root=cfg.library_root,
            runner=_TakeoverRunner(payload, vtt=vtt),
            submitted_url="https://www.youtube.com/watch?v=ownerchk123",
            policy=service.policy,
            expected_owner="worker-a",
        )
        assert outcome_mid.next_action == "lease_lost"
        row_mid = conn.execute(
            "SELECT state, owner, capture_id, attempts, last_error FROM jobs WHERE job_id=?",
            (sub.job_id,),
        ).fetchone()
        assert tuple(row_mid) == ("probing", "worker-b", "c-b-live", 0, None)
        assert conn.execute(
            "SELECT COUNT(*) FROM captures WHERE resource_id=?", (sub.resource_id,)
        ).fetchone()[0] == 3


def test_b5_overlay_link_mode_falls_back_on_identity_error(cfg):
    def _reject_demo(_url: str):
        raise IdentityError("non-entity page")

    try:
        register_plugin(
            Plugin(
                name="test-link-fallback-plugin",
                platforms=(
                    PlatformPlugin(
                        id="demo_fallback",
                        label="Demo Fallback",
                        source_kind="demo_fallback",
                        is_video=True,
                        hosts=("demo-fallback.example",),
                        parse_url=_reject_demo,
                    ),
                ),
            )
        )
        status = save_clip(
            cfg,
            Clip(
                v=1,
                op="save",
                mode="link",
                url="https://demo-fallback.example/channel/about",
                title="Channel About",
            ),
        )
        assert status == "linked"
        with closing(sqlite3.connect(cfg.catalog_path)) as db:
            row = db.execute("SELECT platform, native_id FROM resources").fetchone()
            assert row == ("web", "https://demo-fallback.example/channel/about")

        # Credentialed URL must remain blocked even in link fallback.
        with pytest.raises(ValueError):
            save_clip(
                cfg,
                Clip(
                    v=1,
                    op="save",
                    mode="link",
                    url="https://demo-fallback.example/channel/about?token=secret123456",
                ),
            )
    finally:
        reset_plugins()


def test_b6_retry_stage_isolates_non_capture_stages(cfg):
    service = ClipService(cfg)
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES ('r-stage','web','https://example.org/stage',NULL,'article')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,coverage_mode,dir) VALUES "
            "('c-stage','r-stage','https://example.org/stage','2026-12-01T00:00:00Z',"
            "'public','full_text','')"
        )
        conn.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,text,origin) "
            "VALUES ('d-stage','c-stage',0,'Body text for stage retry','source')"
        )
        conn.commit()

    idx = retry_stage(service, "r-stage", "index", "c-stage")
    assert idx["ok"] is True and idx["status"] == "queued"
    summ = retry_stage(service, "r-stage", "summarize", "c-stage")
    assert summ["ok"] is True and summ["status"] == "queued"
    asr = retry_stage(service, "r-stage", "asr", "c-stage")
    assert asr["ok"] is False and asr["status"] == "requires_authorization"
    bad = retry_stage(service, "r-stage", "bogus", "c-stage")
    assert bad["ok"] is False and bad["status"] == "invalid_stage"

    with service.catalog_connection() as conn:
        cap_jobs = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE resource_id='r-stage' AND kind='capture'"
        ).fetchone()[0]
        assert cap_jobs == 0


def test_s1_video_ingest_web_url_lands_needs_client(cfg):
    reply = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "video_ingest",
            "delivery_id": str(uuid.uuid4()),
            "url": "https://example.org/generic-video-page",
            "title": "Generic Video",
        },
    )
    assert reply["status"] == "saved"
    assert reply["queued_capture"] is False
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        row = db.execute("SELECT state, last_error FROM jobs WHERE kind='capture'").fetchone()
        assert row == ("needs_client", "needs_client")
        assert list_bg_capture_job_ids(db) == []


def test_s2_legacy_article_youtube_clip_upgrades_across_entry_points(cfg):
    service = ClipService(cfg)
    ws = Workspace(service)
    try:
        with service.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type,title) "
                "VALUES ('r-yt-art','youtube','artyt123456',NULL,'article','Legacy YT - YouTube')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
                "('c-yt-art','r-yt-art','https://www.youtube.com/watch?v=artyt123456',"
                "'2026-10-01T00:00:00Z','authenticated','browser_page','full_text',0,'')"
            )
            conn.commit()
        checked = check_links(ws, ["https://www.youtube.com/watch?v=artyt123456"])
        assert checked[0]["status"] == "new" and checked[0]["upgrade"] is True

        reply = _send(
            cfg,
            {
                "v": 4,
                "op": "save",
                "mode": "video_ingest",
                "delivery_id": str(uuid.uuid4()),
                "url": "https://www.youtube.com/watch?v=artyt123456",
                "title": "Clean YT - YouTube",
            },
        )
        assert reply["queued_capture"] is True
        with service.catalog_connection() as conn:
            row = conn.execute(
                "SELECT content_type, title FROM resources WHERE resource_id='r-yt-art'"
            ).fetchone()
            assert row["content_type"] == "video"
            assert row["title"] == "Clean YT"
            # Also confirm JobQueue.submit treats legacy article on YouTube as upgradeable.
            conn.execute("DELETE FROM jobs WHERE resource_id='r-yt-art'")
            conn.execute("UPDATE resources SET content_type='article' WHERE resource_id='r-yt-art'")
            conn.commit()
            from siftark.identity import parse

            sub = JobQueue(conn, PolicyEngine(service.policy)).submit(
                parse("https://www.youtube.com/watch?v=artyt123456")
            )
            assert sub.duplicate is False
    finally:
        ws.close()


def test_s3_real_transcript_outranks_metadata_only_and_blocks_dup_ingest(cfg):
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES ('r-s3','youtube','s3vid123456',NULL,'video')"
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
            "('c-legacy-asr','r-s3','https://www.youtube.com/watch?v=s3vid123456',"
            "'2026-01-01T00:00:00Z','authenticated','browser_page','local_transcript',1,'')"
        )
        db.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,start_ms,end_ms,text,origin) "
            "VALUES ('d-s3-asr','c-legacy-asr',0,0,5000,'real transcript span','asr')"
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,coverage_mode,coverage_complete,dir) VALUES "
            "('c-new-meta','r-s3','https://www.youtube.com/watch?v=s3vid123456',"
            "'2026-12-01T00:00:00Z','public','youtube','metadata_only',0,'')"
        )
        db.commit()
        sel = select_capture(db, "r-s3", library_root=cfg.library_root)
        assert sel.capture_id == "c-legacy-asr"

    reply = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "video_ingest",
            "delivery_id": str(uuid.uuid4()),
            "url": "https://www.youtube.com/watch?v=s3vid123456",
        },
    )
    assert reply["status"] == "exists"
    assert reply["queued_capture"] is False


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json={}),
        httpx.Response(204),
    ],
)
def test_s4_probe_local_asr_rejects_non_model_2xx(response):
    res = probe_local_asr(
        "http://127.0.0.1:8000/v1/audio/transcriptions",
        transport=httpx.MockTransport(lambda _r: response),
    )
    assert res["reachable"] is True
    assert res["local_asr_ready"] is False
    assert res["reason"] == "model_missing"


def test_s10_video_metadata_bounds_chapters_and_validates_supplement(cfg):
    payload = normalize_video_metadata(
        chapters=[
            {"start_ms": -10, "title": "negative"},
            {"start_ms": 10**15, "title": "overflow"},
            {"start_ms": 1000, "end_ms": 2000, "title": "ok"},
        ]
    )
    assert payload["chapters"] == [{"start_ms": 1000, "end_ms": 2000, "title": "ok"}]

    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.row_factory = sqlite3.Row
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES ('r-s10','youtube','s10vid12345',NULL,'video')"
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,coverage_mode,dir) VALUES "
            "('c-s10','r-s10','https://www.youtube.com/watch?v=s10vid12345',"
            "'2026-12-01T00:00:00Z','public','metadata_only','')"
        )
        # Missing schema rejected.
        db.execute(
            "INSERT INTO catalog_meta(key, value) VALUES (?, ?)",
            (f"{VIDEO_META_SUPPLEMENT_PREFIX}c-s10", json.dumps({"description": "no schema"})),
        )
        db.commit()
        assert read_video_metadata(db, cfg.library_root, "c-s10") is None

        # Oversized supplement rejected.
        huge = json.dumps({"schema": VIDEO_METADATA_SCHEMA, "description": "x" * (600 * 1024)})
        db.execute(
            "UPDATE catalog_meta SET value=? WHERE key=?",
            (huge, f"{VIDEO_META_SUPPLEMENT_PREFIX}c-s10"),
        )
        db.commit()
        assert read_video_metadata(db, cfg.library_root, "c-s10") is None
