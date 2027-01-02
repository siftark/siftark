"""Wave 2 desktop Python contract tests (strictly OSS-hygienic)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from PIL import Image

from siftark.application import experience
from siftark.application.agent_router import route_local_turn
from siftark.application.workspace import Workspace
from siftark.desktop import bridge, browser, media_preview, views
from siftark.jobs import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.plugins import PlatformPlugin, Plugin, register_plugin, reset_plugins
from siftark.service import ClipService, LibraryConfig, organize
from siftark.service.video_intake import BG_CAPTURE_JOB_PREFIX
from siftark.service.video_metadata import write_video_metadata_artifact


def _make_ws(tmp_path: Path, *, asr_endpoint: str = "") -> Workspace:
    root = tmp_path / "vault"
    root.mkdir(parents=True, exist_ok=True)
    ws = Workspace(ClipService(LibraryConfig(root)))
    if asr_endpoint:
        from urllib.parse import urlsplit

        pol_path = ws.service.cfg.policy_path
        data = json.loads(pol_path.read_text(encoding="utf-8"))
        data.setdefault("asr", {})["endpoint"] = asr_endpoint
        parts = urlsplit(asr_endpoint)
        if parts.scheme and parts.netloc:
            allow = data.setdefault("network", {}).setdefault("local_service_allowlist", [])
            origin = f"{parts.scheme}://{parts.netloc}"
            if origin not in allow:
                allow.append(origin)
        pol_path.write_text(json.dumps(data), encoding="utf-8")
        ws.close()
        ws = Workspace(ClipService(LibraryConfig(root)))
    return ws


def _png_bytes(size: tuple[int, int], *, noisy: bool = False) -> bytes:
    img = Image.new("RGB", size, (40, 110, 190))
    if noisy:
        px = img.load()
        assert px is not None
        for y in range(0, size[1], 2):
            for x in range(0, size[0], 2):
                px[x, y] = ((x * 37 + y * 13) % 255, (x * 19 + y * 29) % 255, (x * 53) % 255)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _insert_resource(
    ws: Workspace,
    *,
    platform: str = "youtube",
    native_id: str | None = None,
    content_type: str = "video",
    title: str = "Demo Video",
    adapter: str = "youtube",
    coverage_mode: str = "metadata_only",
    captured_at: str = "2026-12-20T10:00:00Z",
    created_at: str = "2026-12-20T10:00:00Z",
    docs: list[tuple[str, str | None, int | None]] | None = None,
    missing: list[str] | None = None,
    tag: str | None = None,
    tag_created_at: str | None = None,
    video_meta: dict | None = None,
    artifacts: list[tuple[str, str, bytes, str]] | None = None,
) -> tuple[str, str]:
    rid = new_ulid()
    cid = new_ulid()
    nid = native_id or f"vid_{rid[-8:]}"
    writer = CaptureWriter(ws.service.cfg.library_root, rid, cid)
    art_rows: list[tuple[str, str, str, int, str]] = []
    for kind, fname, data, mime in artifacts or ():
        rec = writer.write_artifact(kind, fname, data, mime=mime, subdir="assets")
        art_rows.append((kind, rec.path, mime, rec.bytes, rec.sha256))
    if video_meta is not None:
        meta_rec = write_video_metadata_artifact(
            writer, video_meta, library_root=ws.service.cfg.library_root
        )
        art_rows.append(
            ("video_metadata", meta_rec.path, "application/json", meta_rec.bytes, meta_rec.sha256)
        )
    with ws.service.catalog_connection() as db, db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (rid, platform, nid, content_type, title, created_at),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,adapter_revision,coverage_mode,coverage_complete,missing,dir) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                f"https://www.youtube.com/watch?v={nid}" if platform == "youtube" else nid,
                captured_at,
                "ok",
                adapter,
                "1",
                coverage_mode,
                1 if coverage_mode in ("full_text", "platform_subtitle", "local_transcript") else 0,
                json.dumps(missing or []),
                f"objects/{rid}/captures/{cid}",
            ),
        )
        for idx, (text, origin, start_ms) in enumerate(docs or ()):
            db.execute(
                "INSERT INTO documents(doc_id,capture_id,ord,kind,text,origin,start_ms) "
                "VALUES(?,?,?,?,?,?,?)",
                (new_ulid(), cid, idx, "paragraph", text, origin, start_ms),
            )
        for kind, path, mime, nbytes, sha in art_rows:
            db.execute(
                "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                "VALUES(?,?,?,?,?,?,?)",
                (new_ulid(), cid, kind, path, mime, nbytes, sha),
            )
        if tag is not None:
            db.execute(
                "INSERT INTO user_notes(note_id,resource_id,capture_id,kind,body,author,status,"
                "created_at) VALUES(?,?,NULL,'tag',?,'user','active',?)",
                (new_ulid(), rid, tag, tag_created_at or created_at),
            )
    return rid, cid


def _insert_job(
    ws: Workspace,
    rid: str,
    cid: str | None,
    *,
    kind: str,
    state: str,
    created_at: str = "2026-12-20T10:01:00Z",
    updated_at: str | None = None,
    last_error: str | None = None,
    bg: bool = False,
) -> str:
    jid = new_ulid()
    with ws.service.catalog_connection() as db, db:
        db.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions,"
            "created_at,updated_at,last_error) VALUES(?,?,?,?,?,?,?,?,?)",
            (jid, rid, cid, kind, state, "{}", created_at, updated_at or created_at, last_error),
        )
        if bg:
            db.execute(
                "INSERT INTO catalog_meta(key,value) VALUES(?,?)",
                (f"{BG_CAPTURE_JOB_PREFIX}{jid}", '{"source":"browser"}'),
            )
    return jid


def test_navigation_active_tasks_count_dedup_and_supersede(tmp_path):
    ws = _make_ws(tmp_path)
    try:
        # 1. Resource with both running job and pending action -> counted ONCE.
        r1, c1 = _insert_resource(ws, title="Active + Action")
        _insert_job(ws, r1, c1, kind="capture", state="processing")
        with ws.service.catalog_connection() as db, db:
            db.execute(
                "INSERT INTO action_requests(action_id,action_kind,resource_id,capture_id,"
                "caller,state,params_json,summary_text) VALUES(?,?,?,?,?,?,?,?)",
                (
                    new_ulid(),
                    "video.transcription.request",
                    r1,
                    c1,
                    "agent",
                    "pending_confirmation",
                    "{}",
                    "confirm me",
                ),
            )
        # 2. Resource with old superseded failure replaced by newer standard capture -> 0.
        r2, old_c2 = _insert_resource(
            ws,
            title="Recovered",
            adapter="youtube",
            coverage_mode="metadata_only",
            captured_at="2026-12-20T09:00:00Z",
        )
        _insert_job(
            ws,
            r2,
            old_c2,
            kind="capture",
            state="retryable_failure",
            created_at="2026-12-20T09:01:00Z",
        )
        new_c2 = new_ulid()
        with ws.service.catalog_connection() as db, db:
            db.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,adapter_revision,coverage_mode,coverage_complete,dir) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    new_c2,
                    r2,
                    "https://www.youtube.com/watch?v=recovered",
                    "2026-12-20T12:00:00Z",
                    "ok",
                    "youtube",
                    "1",
                    "platform_subtitle",
                    1,
                    f"objects/{r2}/captures/{new_c2}",
                ),
            )
        # 3. Soft-removed resource with queued job -> excluded.
        r3, c3 = _insert_resource(ws, title="Removed")
        _insert_job(ws, r3, c3, kind="summarize", state="queued")
        with ws.service.catalog_connection() as db:
            organize.soft_remove(db, r3)

        # 4. Awaiting deep read video -> counted.
        r4, c4 = _insert_resource(ws, title="Awaiting ASR")
        _insert_job(ws, r4, c4, kind="capture", state="awaiting_deep_read")

        # 5. Settled article with completed job -> excluded.
        r5, c5 = _insert_resource(
            ws,
            platform="web",
            native_id="https://example.org/done",
            content_type="article",
            adapter="web",
            coverage_mode="full_text",
            docs=[("Long readable body text.", "source", None)],
        )
        _insert_job(ws, r5, c5, kind="capture", state="completed")

        nav = views.navigation(ws)
        assert nav["pending_actions_count"] == 1
        assert nav["active_tasks_count"] == 2
    finally:
        ws.close()


def test_media_preview_prefers_video_cover_and_rejects_stickers(tmp_path):
    media_preview.clear_media_caches()
    ws = _make_ws(tmp_path)
    try:
        sticker = _png_bytes((576, 96), noisy=True)
        tiny_scraped = _png_bytes((120, 120), noisy=False)  # < 4096 bytes
        cover = _png_bytes((320, 180), noisy=False)  # verified video_cover stays even if small
        real_chart = _png_bytes((600, 400), noisy=True)
        assert len(tiny_scraped) < 4096
        assert len(real_chart) > 4096

        r_vid, c_vid = _insert_resource(
            ws,
            title="Video with sticker and cover",
            adapter="browser_page",
            coverage_mode="full_text",
            artifacts=[
                ("image", "sticker.png", sticker, "image/png"),
                ("image", "icon.png", tiny_scraped, "image/png"),
                ("video_cover", "cover.png", cover, "image/png"),
                ("image", "chart.png", real_chart, "image/png"),
            ],
        )
        r_sticker_only, c_sticker_only = _insert_resource(
            ws,
            title="Sticker only video",
            adapter="browser_page",
            coverage_mode="full_text",
            artifacts=[
                ("image", "sticker.png", sticker, "image/png"),
                ("image", "icon.png", tiny_scraped, "image/png"),
            ],
        )
        root = ws.service.cfg.library_root
        with ws.service.catalog_connection() as db:
            thumb, _, count = media_preview.resolve_card_media(
                db, root, r_vid, c_vid, sample=True, is_video=True, adapter="browser_page"
            )
            assert thumb is not None and thumb.endswith("cover.png")
            assert count == 2  # cover + real_chart (sticker & tiny scraped icon excluded)

            s_thumb, _, s_count = media_preview.resolve_card_media(
                db,
                root,
                r_sticker_only,
                c_sticker_only,
                sample=True,
                is_video=True,
                adapter="browser_page",
            )
            assert s_thumb is None
            assert s_count == 0
    finally:
        ws.close()


def test_activity_filters_before_pagination_and_reports_chunks_and_truthful_status(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(views, "PAGE_SIZE", 2)
    experience.invalidate_local_asr_cache()
    ws = _make_ws(tmp_path)
    try:
        # 3 completed articles (newest timestamps)
        for i in range(3):
            _insert_resource(
                ws,
                platform="web",
                native_id=f"https://example.org/done-{i}",
                content_type="article",
                title=f"Done {i}",
                adapter="web",
                coverage_mode="full_text",
                created_at=f"2026-12-25T10:0{i}:00Z",
                captured_at=f"2026-12-25T10:0{i}:00Z",
                docs=[("Finished readable article text.", "source", None)],
            )
        # 3 active resources:
        # (a) running ASR with chunk progress 3/8
        r_asr, c_asr = _insert_resource(
            ws,
            title="ASR Running",
            created_at="2026-12-24T10:03:00Z",
            captured_at="2026-12-24T10:03:00Z",
        )
        aid = new_ulid()
        with ws.service.catalog_connection() as db, db:
            db.execute(
                "INSERT INTO action_requests(action_id,action_kind,resource_id,capture_id,"
                "caller,state,params_json,summary_text) VALUES(?,?,?,?,?,?,?,?)",
                (
                    aid,
                    "video.transcription.request",
                    r_asr,
                    c_asr,
                    "desktop_human",
                    "running",
                    "{}",
                    "asr",
                ),
            )
            db.execute(
                "INSERT INTO action_events(event_id,action_id,event_type,actor,detail_json) "
                "VALUES(?,?,?,?,?)",
                (
                    new_ulid(),
                    aid,
                    "chunk",
                    "system",
                    json.dumps({"segment": 3, "total_segments": 8}),
                ),
            )
        # (b) legacy browser_page video scrape (must NOT show green "已可阅读")
        r_leg, _ = _insert_resource(
            ws,
            title="Legacy Video Scrape",
            adapter="browser_page",
            coverage_mode="full_text",
            created_at="2026-12-24T10:02:00Z",
            captured_at="2026-12-24T10:02:00Z",
            docs=[("UI menu chrome text repeated across the page.", "source", None)],
        )
        # (c) awaiting_deep_read video
        r_wait, c_wait = _insert_resource(
            ws,
            title="Awaiting Deep Read",
            created_at="2026-12-24T10:01:00Z",
            captured_at="2026-12-24T10:01:00Z",
            docs=[("Short description only.", "source", None)],
        )
        _insert_job(ws, r_wait, c_wait, kind="capture", state="awaiting_deep_read")

        # Default filter omits filter -> "active"
        active_p1 = bridge.respond(
            ws, bridge.Request(id=1, op="activity", args={"page": 1})
        )["data"]
        assert active_p1["counts"] == {"active": 3, "completed": 3, "all": 6}
        assert (active_p1["total"], active_p1["pages"], len(active_p1["items"])) == (3, 2, 2)
        first = active_p1["items"][0]
        assert first["resource_id"] == r_asr
        assert first["stage_label"] == "转写中 3/8"
        assert first["progress"] == pytest.approx(0.375)
        assert first["stage_step"] == 2 and first["stage_total"] == 4
        assert first["capture_id"] == c_asr

        second = active_p1["items"][1]
        assert second["resource_id"] == r_leg
        assert second["status"] == "waiting"
        assert second["action_kind"] == "reparse_video"
        assert second["label"] != "已可阅读" and second["tone"] != "green"

        completed_p1 = views.activity(ws, page=1, filter="completed")
        assert completed_p1["total"] == 3 and len(completed_p1["items"]) == 2
        assert all(it["status"] == "ready" for it in completed_p1["items"])

        all_p1 = views.activity(ws, page=1, filter="all")
        assert all_p1["total"] == 6 and all_p1["pages"] == 3

        monkeypatch.setattr(views, "PAGE_SIZE", 40)
        shelf_items = {it["id"]: it for it in views.shelf(ws, page=1)["items"]}
        assert shelf_items[r_asr]["status"] == "working"
        assert shelf_items[r_asr]["status_label"] == "转写中 3/8"
        assert shelf_items[r_asr]["progress"] == pytest.approx(0.375)
        assert shelf_items[r_leg]["status_label"] == "待重新解析"
        assert shelf_items[r_wait]["status_label"] == "待转写"
    finally:
        ws.close()


def test_article_video_metadata_needs_reparse_and_transcription_flags(tmp_path):
    experience.invalidate_local_asr_cache()
    reset_plugins()
    register_plugin(
        Plugin(
            name="demo-video-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    hosts=("demo-vid.example",),
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    ws = _make_ws(tmp_path, asr_endpoint="http://127.0.0.1:18999/v1")
    try:
        r_leg, c_leg = _insert_resource(
            ws,
            platform="demo_vid",
            native_id="demo_1",
            title="Legacy Clip",
            adapter="browser_page",
            coverage_mode="full_text",
            docs=[("Visible webpage chrome.", "source", None)],
            video_meta={
                "duration_s": 742,
                "duration_estimated": True,
                "published_at": "2026-12-10",
                "description": "Intro text for video.",
                "chapters": [
                    {"start_ms": 0, "end_ms": 120000, "title": "Opening"},
                    {"start_ms": 120000, "end_ms": None, "title": "Deep Dive"},
                ],
            },
        )
        ok_transport = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"data": [{"id": "whisper-local"}]})
        )
        orig_client = httpx.Client

        def fake_client(*args, **kwargs):
            kwargs["transport"] = ok_transport
            return orig_client(*args, **kwargs)

        with patch("siftark.asr.destination.httpx.Client", side_effect=fake_client):
            experience.invalidate_local_asr_cache()
            art = views.article(ws, r_leg, c_leg, None, None)

        assert art["needs_reparse"] is True
        assert art["video_metadata"] == {
            "duration_s": 742,
            "duration_estimated": True,
            "published_at": "2026-12-10",
            "description": "Intro text for video.",
            "chapters": [
                {"start_ms": 0, "end_ms": 120000, "title": "Opening"},
                {"start_ms": 120000, "end_ms": None, "title": "Deep Dive"},
            ],
        }
        assert art["stage_progress"]["status"] == "waiting"
        assert art["transcription"]["local_ready"] is True
        assert art["transcription"]["can_start_local"] is True
        assert art["transcription"]["chunk_done"] == 0
        assert art["transcription"]["chunk_total"] == 0
        # Never misleading green ready on a legacy video scrape
        assert art["status"] == "needs_reparse"
    finally:
        reset_plugins()
        experience.invalidate_local_asr_cache()
        ws.close()


def test_browser_inbox_labels_and_anchored_received_date(tmp_path):
    ws = _make_ws(tmp_path)
    try:
        # Old video clip tagged on 2026-12-01, later re-parsed into standard capture on 2026-12-30
        r_vid, _ = _insert_resource(
            ws,
            platform="youtube",
            native_id="abc12345678",
            title="Reparsed Video",
            adapter="browser_page",
            coverage_mode="full_text",
            created_at="2026-12-01T10:00:00Z",
            captured_at="2026-12-01T10:00:00Z",
            tag="浏览器剪藏",
            tag_created_at="2026-12-01T10:00:00Z",
            docs=[("Old scraped text.", "source", None)],
        )
        new_cid = new_ulid()
        with ws.service.catalog_connection() as db, db:
            db.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,adapter_revision,coverage_mode,coverage_complete,dir) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    new_cid,
                    r_vid,
                    "https://www.youtube.com/watch?v=abc12345678",
                    "2026-12-30T10:00:00Z",
                    "ok",
                    "youtube",
                    "1",
                    "platform_subtitle",
                    1,
                    f"objects/{r_vid}/captures/{new_cid}",
                ),
            )
            db.execute(
                "INSERT INTO documents(doc_id,capture_id,ord,kind,text,origin,start_ms) "
                "VALUES(?,?,?,?,?,?,?)",
                (new_ulid(), new_cid, 0, "paragraph", "Real subtitle line.", "manual_subtitle", 0),
            )
        # Newer web page clipped on 2026-12-15
        r_page, _ = _insert_resource(
            ws,
            platform="web",
            native_id="https://example.org/article",
            content_type="article",
            title="Web Article",
            adapter="browser_page",
            coverage_mode="full_text",
            created_at="2026-12-15T10:00:00Z",
            captured_at="2026-12-15T10:00:00Z",
            tag="浏览器剪藏",
            tag_created_at="2026-12-15T10:00:00Z",
            docs=[("Article body text.", "source", None)],
        )
        inbox = browser.browser_inbox(ws, section="all", page=1)
        items = inbox["list"]["items"]
        assert [it["target"]["id"] for it in items] == [r_page, r_vid]
        assert items[0]["label"] == "网页正文"
        assert items[1]["label"] == "视频"
        assert items[1]["date"] == "2026-12-01"
        assert items[1]["target"]["capture"] == new_cid
    finally:
        ws.close()


def test_bridge_ops_start_local_tx_reparse_check_updates_and_capture_kick(tmp_path):
    experience.invalidate_local_asr_cache()
    reset_plugins()
    register_plugin(
        Plugin(
            name="demo-bridge-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    hosts=("demo-vid.example",),
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    ws = _make_ws(tmp_path, asr_endpoint="http://127.0.0.1:18999/v1")
    try:
        r_vid, c_vid = _insert_resource(
            ws,
            platform="demo_vid",
            native_id="dv_101",
            title="Bridge Video",
            adapter="browser_page",
            coverage_mode="full_text",
            docs=[("Page chrome.", "source", None)],
        )
        c0 = bridge.respond(ws, bridge.Request(id=1, op="check_updates", args={"cursor": None}))[
            "data"
        ]
        assert c0["changed"] is False
        assert c0["active_tasks_count"] == 0
        assert c0["pending_actions_count"] == 0

        # reparse_video queues bg capture job and kicks capture lane
        with patch.object(ws.stages, "kick_capture") as kick_cap:
            rep = bridge.respond(ws, bridge.Request(id=2, op="reparse_video", args={"rid": r_vid}))[
                "data"
            ]
        assert rep["ok"] is True and rep["queued"] is True and rep["job_id"]
        kick_cap.assert_called_once()

        c1 = bridge.respond(
            ws, bridge.Request(id=3, op="check_updates", args={"cursor": c0["cursor"]})
        )["data"]
        assert c1["changed"] is True
        assert c1["active_tasks_count"] == 1

        # start_local_transcription returns structured error when local ASR unreachable
        with patch("siftark.asr.destination.httpx.Client", side_effect=httpx.ConnectError("down")):
            bad_tx = bridge.respond(
                ws,
                bridge.Request(
                    id=4, op="start_local_transcription", args={"rid": r_vid, "capture": c_vid}
                ),
            )["data"]
        assert bad_tx["ok"] is False and bad_tx["requires_confirmation"] is True

        # start_local_transcription succeeds when loopback ASR reports ready model
        ok_transport = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"data": [{"id": "whisper-local"}]})
        )
        orig_client = httpx.Client

        def fake_client(*args, **kwargs):
            kwargs["transport"] = ok_transport
            return orig_client(*args, **kwargs)

        with (
            patch("siftark.asr.destination.httpx.Client", side_effect=fake_client),
            patch.object(ws.asr_loop, "kick") as kick_asr,
        ):
            good_tx = bridge.respond(
                ws,
                bridge.Request(
                    id=5, op="start_local_transcription", args={"rid": r_vid, "capture": c_vid}
                ),
            )["data"]
        assert good_tx["ok"] is True and good_tx["state"] == "queued"
        assert good_tx["action"] is not None
        kick_asr.assert_called_once()

        # capture surfaces bg_capture_job: queued state immediately and kicks capture lane
        bg_jid = new_ulid()
        with ws.service.catalog_connection() as db, db:
            db.execute(
                "INSERT INTO jobs(job_id,resource_id,kind,state,permissions) "
                "VALUES(?,?,'capture','queued','{}')",
                (bg_jid, r_vid),
            )
            db.execute(
                "INSERT INTO catalog_meta(key,value) VALUES(?,?)",
                (f"{BG_CAPTURE_JOB_PREFIX}{bg_jid}", '{"source":"browser"}'),
            )
        with (
            patch(
                "siftark.desktop.bridge.intake.capture_payload",
                return_value=(
                    202,
                    {
                        "resource_id": r_vid,
                        "capture_id": c_vid,
                        "job_id": bg_jid,
                        "state": "queued",
                    },
                ),
            ),
            patch.object(ws.stages, "kick_capture") as kick_cap2,
        ):
            cap_res = bridge.respond(
                ws,
                bridge.Request(
                    id=6,
                    op="capture",
                    args={
                        "url": "https://demo-vid.example/v/101",
                        "note": "",
                        "intent": "page",
                        "file": None,
                    },
                ),
            )["data"]
        assert cap_res["queued_capture"] is True
        kick_cap2.assert_called_once()
    finally:
        reset_plugins()
        experience.invalidate_local_asr_cache()
        ws.close()


def test_agent_router_honest_legacy_video_and_non_metadata_wording(tmp_path):
    reset_plugins()
    register_plugin(
        Plugin(
            name="demo-router-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    hosts=("demo-vid.example",),
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    ws = _make_ws(tmp_path, asr_endpoint="http://127.0.0.1:18999/v1")
    try:
        r_leg, c_leg = _insert_resource(
            ws,
            platform="demo_vid",
            native_id="dv_chrome",
            title="Legacy Scraped Video",
            adapter="browser_page",
            coverage_mode="full_text",
            docs=[("Navigation bar footer cookie banner " * 10, "source", None)],
        )
        r_meta, c_meta = _insert_resource(
            ws,
            platform="demo_vid",
            native_id="dv_std_partial",
            title="Partial Non-Metadata Video",
            adapter="demo_vid",
            coverage_mode="partial",
            docs=[("Some saved text without subtitle.", "source", None)],
        )
        # Asking about content of a pinned legacy browser_page video must NOT defer to cloud LLM.
        content_reply = route_local_turn(
            ws.service,
            question="这个视频讲了什么？",
            scope={"capture": c_leg},
            focus={"resource_id": r_leg, "capture_id": c_leg},
        )
        assert content_reply is not None
        assert content_reply["intent"] == "video_needs_reparse"
        assert "网页可见文字" in content_reply["text"]
        assert "重新解析为标准视频" in content_reply["text"]

        # Status on legacy video clip also explains it honestly.
        status_leg = route_local_turn(
            ws.service,
            question="这条视频转写了吗？",
            scope={"capture": c_leg},
            focus={"resource_id": r_leg, "capture_id": c_leg},
        )
        assert status_leg is not None
        assert "目前只保存了基本信息" not in status_leg["text"]
        assert "重新解析为标准视频" in status_leg["text"]

        # Status on non-metadata_only standard video must NOT hardcode "目前只保存了基本信息".
        status_non_meta = route_local_turn(
            ws.service,
            question="这条视频有没有字幕？",
            scope={"capture": c_meta},
            focus={"resource_id": r_meta, "capture_id": c_meta},
        )
        assert status_non_meta is not None
        assert "目前只保存了基本信息" not in status_non_meta["text"]

        # Generic library-scope content question must still return None (never hijacked).
        assert (
            route_local_turn(
                ws.service,
                question="总结一下这篇文章讲了什么",
                scope={},
                focus=None,
            )
            is None
        )
    finally:
        reset_plugins()
        ws.close()


def test_r2_fixes_index_ready_retry_stage_stale_action_ro_cursor_and_router(tmp_path):
    from siftark.application.experience import resource_experience

    experience.invalidate_local_asr_cache()
    reset_plugins()
    register_plugin(
        Plugin(
            name="demo-r2-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    hosts=("demo-vid.example",),
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    ws = _make_ws(tmp_path, asr_endpoint="http://127.0.0.1:18999/v1")
    try:
        # 1. Queued index job keeps already-readable article at status="ready"
        r_art, c_art = _insert_resource(
            ws,
            platform="web",
            native_id="https://example.org/readable",
            content_type="article",
            title="Readable Art",
            adapter="web",
            coverage_mode="full_text",
            docs=[("Long readable article body.", "source", None)],
        )
        _insert_job(ws, r_art, c_art, kind="index", state="queued")
        with ws.service.catalog_connection() as db:
            exp = resource_experience(db, ws.service, r_art, capture_id=c_art)
            assert exp["status"] == "ready"
            assert exp["label"] == "已可阅读"
            assert experience.count_active_tasks(db) == 1

        # 2. Failed non-capture stage emits action_kind="retry_stage" + retry_stage
        r_idx_fail, c_idx_fail = _insert_resource(
            ws,
            platform="web",
            native_id="https://example.org/idx-fail",
            content_type="article",
            title="Index Failed",
            adapter="web",
            coverage_mode="full_text",
            docs=[("Text awaiting index retry.", "source", None)],
        )
        _insert_job(ws, r_idx_fail, c_idx_fail, kind="index", state="retryable_failure")
        act = views.activity(ws, page=1, filter="active")
        by_rid = {it["resource_id"]: it for it in act["items"]}
        assert by_rid[r_idx_fail]["action_kind"] == "retry_stage"
        assert by_rid[r_idx_fail]["retry_stage"] == "index"

        # bridge.retry_stage dispatches without refetching
        with patch(
            "siftark.service.actions.retry_stage",
            return_value={"ok": True, "message": "已重新加入索引队列。"},
            create=True,
        ) as mock_rs:
            rs_res = bridge.respond(
                ws,
                bridge.Request(
                    id=10,
                    op="retry_stage",
                    args={"rid": r_idx_fail, "stage": "index", "capture": c_idx_fail},
                ),
            )["data"]
        assert rs_res["stage"] == "index"
        mock_rs.assert_called_once_with(ws.service, r_idx_fail, "index", capture_id=c_idx_fail)

        # 3. Stale failed action suppressed after re-transcription (and legacy NULL origin)
        r_tx, c_tx = _insert_resource(
            ws,
            platform="demo_vid",
            native_id="dv_retrans",
            title="Retranscribed",
            adapter="demo_vid",
            coverage_mode="local_transcript",
            docs=[("Legacy NULL transcript line.", None, 0)],
        )
        _insert_job(ws, r_tx, c_tx, kind="capture", state="awaiting_deep_read")
        with ws.service.catalog_connection() as db, db:
            db.execute(
                "INSERT INTO action_requests(action_id,action_kind,resource_id,capture_id,"
                "caller,state,params_json,summary_text,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    new_ulid(),
                    "video.transcription.request",
                    r_tx,
                    c_tx,
                    "desktop_human",
                    "failed",
                    "{}",
                    "old failed",
                    "2026-12-20T10:05:00Z",
                ),
            )
            db.execute(
                "INSERT INTO action_requests(action_id,action_kind,resource_id,capture_id,"
                "caller,state,params_json,summary_text,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    new_ulid(),
                    "video.transcription.request",
                    r_tx,
                    c_tx,
                    "desktop_human",
                    "completed",
                    "{}",
                    "later ok",
                    "2026-12-20T10:10:00Z",
                ),
            )
        assert r_tx not in {
            it["resource_id"] for it in views.activity(ws, page=1, filter="active")["items"]
        }
        with ws.service.catalog_connection() as db:
            assert not any(
                a["state"] == "failed" and a["resource_id"] == r_tx
                for a in views._pending_action_views(db, ws)
            )
            # count_active_tasks recognizes legacy origin=NULL + start_ms under local_transcript
            assert experience.count_active_tasks(db) == 2  # only r_art + r_idx_fail

        # 4. reparse_video includes "id"
        with patch.object(ws.stages, "kick_capture"):
            rep = bridge.respond(ws, bridge.Request(id=11, op="reparse_video", args={"rid": r_tx}))[
                "data"
            ]
        assert rep["id"] == r_tx

        # 5. check_updates is strictly read-only and tracks resource_user_state + user_notes
        from types import SimpleNamespace

        missing_path = tmp_path / "missing_vault" / "catalog.sqlite"
        missing_ws = SimpleNamespace(
            sample=False, service=SimpleNamespace(cfg=SimpleNamespace(catalog_path=missing_path))
        )
        empty_cur = bridge.check_updates(missing_ws, None)
        assert empty_cur["cursor"] == "empty"
        assert not missing_path.exists()
        cur0 = bridge.check_updates(ws, None)["cursor"]
        with ws.service.catalog_connection() as db:
            organize.set_title_override(db, r_art, "Renamed Title")
        cur1 = bridge.check_updates(ws, cur0)
        assert cur1["changed"] is True

        # 6. browser_clip with partial/full_text labels "网页正文" (not "链接") & exports CLIPS
        assert browser.CLIPS is browser._CLIPS
        r_bc, _ = _insert_resource(
            ws,
            platform="web",
            native_id="https://example.org/browser-clip-page",
            content_type="article",
            title="Clipped Page",
            adapter="browser_clip",
            coverage_mode="full_text",
            tag="浏览器剪藏",
            docs=[("Visible article body clipped by browser.", "source", None)],
        )
        bc_items = {it["target"]["id"]: it for it in browser.browser_inbox(ws)["list"]["items"]}
        assert bc_items[r_bc]["label"] == "网页正文"

        # 7. agent_router handles "这篇文章的主要观点是什么？" with source="reader"
        r_leg, c_leg = _insert_resource(
            ws,
            platform="demo_vid",
            native_id="dv_reader_guard",
            title="Reader Legacy Video",
            adapter="browser_page",
            coverage_mode="full_text",
            docs=[("Scraped menu chrome.", "source", None)],
        )
        reply = route_local_turn(
            ws.service,
            question="这篇文章的主要观点是什么？",
            scope={},
            focus={"resource_id": r_leg, "capture_id": c_leg, "source": "reader"},
        )
        assert reply is not None and reply["intent"] == "video_needs_reparse"

        # 8. agent_router B2 truthful wording when cloud_processing + cloud LLM enabled
        cloud_ws = _make_ws(tmp_path / "cloud", asr_endpoint="http://127.0.0.1:18999/v1")
        try:
            pol_path = cloud_ws.service.cfg.policy_path
            pol_data = json.loads(pol_path.read_text(encoding="utf-8"))
            pol_data["llm"] = {
                "provider": "openai",
                "base_url": "https://api.example/v1",
                "model": "demo-cloud",
                "key_ref": "DEMO_KEY",
            }
            pol_data["permissions_default"]["cloud_processing"] = True
            pol_path.write_text(json.dumps(pol_data), encoding="utf-8")
            r_c, c_c = _insert_resource(
                cloud_ws,
                platform="demo_vid",
                native_id="dv_cloud_msg",
                title="Cloud Summary Video",
                adapter="demo_vid",
                coverage_mode="metadata_only",
            )
        finally:
            cloud_ws.close()
        fresh_cloud = Workspace(ClipService(LibraryConfig(tmp_path / "cloud" / "vault")))
        try:
            status_cloud2 = route_local_turn(
                fresh_cloud.service,
                question="这条视频转写了吗？转写后总结一下",
                scope={"capture": c_c},
                focus={"resource_id": r_c, "capture_id": c_c},
            )
            assert status_cloud2 is not None
            assert "不会自动发给云端摘要模型" not in status_cloud2["text"]
            assert "如已开启云端处理" in status_cloud2["text"]
            assert "已开启云端处理权限" in status_cloud2["text"]
        finally:
            fresh_cloud.close()
    finally:
        reset_plugins()
        experience.invalidate_local_asr_cache()
        ws.close()


def test_r2_b3_asr_failure_never_emits_refetch_retry(tmp_path):
    experience.invalidate_local_asr_cache()
    reset_plugins()
    register_plugin(
        Plugin(
            name="demo-r2b3-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    hosts=("demo-vid.example",),
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    ws = _make_ws(tmp_path, asr_endpoint="http://127.0.0.1:18999/v1")
    try:
        r_asr_fail, c_asr_fail = _insert_resource(
            ws,
            platform="demo_vid",
            native_id="dv_asr_fail",
            title="ASR Failed Local Off",
            adapter="demo_vid",
            coverage_mode="metadata_only",
        )
        _insert_job(ws, r_asr_fail, c_asr_fail, kind="asr", state="retryable_failure")

        r_no_asr, c_no_asr = _insert_resource(
            ws,
            platform="youtube",
            native_id="yt_asr_fail",
            title="ASR Failed Unsupported",
            adapter="youtube",
            coverage_mode="metadata_only",
        )
        _insert_job(ws, r_no_asr, c_no_asr, kind="asr", state="retryable_failure")

        r_stale_cap, c_stale_cap = _insert_resource(
            ws,
            platform="web",
            native_id="https://example.org/stale-q",
            content_type="article",
            title="Stale Queued Capture",
            adapter="web",
            coverage_mode="metadata_only",
        )
        _insert_job(
            ws,
            r_stale_cap,
            c_stale_cap,
            kind="capture",
            state="queued",
            created_at="2026-12-01T00:00:00Z",
            updated_at="2026-12-01T00:00:00Z",
        )

        # local_ready=False -> must emit "configure", NEVER "retry" or retry_stage="capture"
        with ws.service.catalog_connection() as db:
            sp_off = experience.batch_stage_progress(
                db,
                ws.service,
                [r_asr_fail, r_no_asr, r_stale_cap],
                local_ready=False,
            )
        assert sp_off[r_asr_fail]["action_kind"] == "configure"
        assert sp_off[r_asr_fail]["retry_stage"] == ""
        assert sp_off[r_no_asr]["action_kind"] == "configure"
        assert sp_off[r_no_asr]["retry_stage"] == ""
        assert sp_off[r_stale_cap]["action_kind"] == "retry_stage"
        assert sp_off[r_stale_cap]["retry_stage"] == "capture"

        # local_ready=True -> supported platform offers one-click local transcription
        with ws.service.catalog_connection() as db:
            sp_on = experience.batch_stage_progress(
                db, ws.service, [r_asr_fail, r_no_asr], local_ready=True
            )
        assert sp_on[r_asr_fail]["action_kind"] == "start_local_transcription"
        assert sp_on[r_asr_fail]["retry_stage"] == ""
        assert sp_on[r_no_asr]["action_kind"] == "configure"
        assert sp_on[r_no_asr]["retry_stage"] == ""

        # Activity API surfaces the same safe action_kind (with unreachable loopback)
        with patch("siftark.asr.destination.httpx.Client", side_effect=httpx.ConnectError("down")):
            experience.invalidate_local_asr_cache()
            act = views.activity(ws, page=1, filter="active")
        by_rid = {it["resource_id"]: it for it in act["items"]}
        assert by_rid[r_asr_fail]["action_kind"] == "configure"
        assert by_rid[r_asr_fail]["retry_stage"] == ""
        assert by_rid[r_no_asr]["action_kind"] == "configure"
        assert by_rid[r_no_asr]["retry_stage"] == ""
        assert by_rid[r_stale_cap]["action_kind"] == "retry_stage"
        assert by_rid[r_stale_cap]["retry_stage"] == "capture"
    finally:
        reset_plugins()
        experience.invalidate_local_asr_cache()
        ws.close()

