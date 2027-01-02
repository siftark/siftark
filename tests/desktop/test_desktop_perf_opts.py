"""Regression tests for desktop UI, media preview, view, and bridge optimizations."""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from siftark.application import experience
from siftark.application.workspace import Workspace
from siftark.desktop import bridge, browser, illustrations, media_preview, study, views
from siftark.jobs import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.service import ClipService, LibraryConfig


def _make_workspace(tmp_path: Path) -> Workspace:
    return Workspace(ClipService(LibraryConfig(tmp_path / "library")))


def _save_png(path: Path, size: tuple[int, int], color=(40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    data = buf.getvalue()
    path.write_bytes(data)
    return data


def _insert_capture_with_image(
    w: Workspace,
    *,
    platform: str = "web",
    url: str = "https://example.org/post",
    image_size: tuple[int, int] = (1440, 900),
    kind: str = "image",
    missing: list[str] | None = None,
    with_html: bool = False,
) -> tuple[str, str, Path]:
    rid = new_ulid()
    cid = new_ulid()
    writer = CaptureWriter(w.service.cfg.library_root, rid, cid)
    buf = io.BytesIO()
    Image.new("RGB", image_size, (30, 100, 180)).save(buf, format="PNG")
    raw = buf.getvalue()
    art = writer.write_artifact("image", "pic.png", raw, mime="image/png", subdir="assets")
    html_art = None
    if with_html:
        html_bytes = b'<html><body><img src="https://example.org/lazy.png"></body></html>'
        html_art = writer.write_artifact(
            "source_html", "page.html", html_bytes, mime="text/html"
        )
    with w.service.catalog_connection() as db, db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (rid, platform, url, "article", "Test Post", "2026-12-28T10:00:00Z"),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "coverage_mode,coverage_complete,missing,dir) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                url,
                "2026-12-28T10:00:00Z",
                "ok",
                "full_text",
                1,
                json.dumps(missing or []),
                f"objects/{rid}/captures/{cid}",
            ),
        )
        db.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES(?,?,?,?,?,?,?)",
            (new_ulid(), cid, kind, art.path, "image/png", art.bytes, art.sha256),
        )
        if html_art is not None:
            db.execute(
                "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    new_ulid(),
                    cid,
                    "source_html",
                    html_art.path,
                    "text/html",
                    html_art.bytes,
                    html_art.sha256,
                ),
            )
    return rid, cid, w.service.cfg.library_root / "objects" / rid / art.path


def test_activity_skips_image_admission(tmp_path):
    w = _make_workspace(tmp_path)
    try:
        rid, cid, _ = _insert_capture_with_image(w)
        with patch(
            "siftark.service.image_admission.capture_display_images",
            side_effect=AssertionError("activity must not query display images"),
        ):
            res = views.activity(w, page=1, filter="all")
        assert res["total"] == 1
        assert res["counts"] == {"active": 0, "completed": 1, "all": 1}
        assert res["items"][0]["resource_id"] == rid
        with w.service.catalog_connection() as db:
            with patch(
                "siftark.service.image_admission.capture_display_images",
                side_effect=AssertionError("include_image=False must skip lookup"),
            ):
                exp = experience.resource_experience(db, w.service, rid, include_image=False)
            assert "image" not in exp
            exp_with = experience.resource_experience(db, w.service, rid, include_image=True)
            assert exp_with["image"]["capture_id"] == cid
    finally:
        w.close()


def test_study_batch_reading_minutes_single_query_and_cache(tmp_path):
    w = _make_workspace(tmp_path)
    try:
        cids: list[str] = []
        rows: list[dict] = []
        with w.service.catalog_connection() as db, db:
            for idx in range(5):
                rid = new_ulid()
                cid = new_ulid()
                cids.append(cid)
                text = "这是一段中文测试正文。" * 40
                db.execute(
                    "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                    "created_at) VALUES(?,?,?,?,?,?)",
                    (rid, "web", f"https://example.org/{idx}", "article", f"Art {idx}",
                     "2026-12-28T10:00:00Z"),
                )
                db.execute(
                    "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                    "access_state,coverage_mode,coverage_complete,missing,dir) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (cid, rid, f"https://example.org/{idx}", "2026-12-28T10:00:00Z", "ok",
                     "full_text", 1, "[]", f"objects/{rid}/captures/{cid}"),
                )
                db.execute(
                    "INSERT INTO documents(doc_id,capture_id,ord,kind,text,origin) "
                    "VALUES(?,?,?,?,?,?)",
                    (new_ulid(), cid, 0, "paragraph", text, "source"),
                )
                rows.append({"rid": rid, "cid": cid, "chars": len(text) + idx * 400})

        class CountingConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self.inner = inner
                self.calls = 0

            def execute(self, sql: str, params=()):
                self.calls += 1
                return self.inner.execute(sql, params)

        with study._READING_MINUTES_LOCK:
            study._READING_MINUTES_CACHE.clear()
        with w.service.catalog_connection() as db:
            counter = CountingConn(db)
            first = study._batch_reading_minutes(counter, rows)  # type: ignore[arg-type]
            assert counter.calls == 1
            assert len(first) == 5
            assert all(v >= 1 for v in first.values())
            second = study._batch_reading_minutes(counter, rows)  # type: ignore[arg-type]
            assert counter.calls == 1
            assert second == first
    finally:
        w.close()


def test_prefers_contain_cache_and_thumbnail_lifecycle(tmp_path):
    media_preview.clear_media_caches()
    pic = tmp_path / "photo.png"
    _save_png(pic, (1000, 1000))
    orig_open = Image.open
    open_calls = 0

    def counting_open(*args, **kwargs):
        nonlocal open_calls
        open_calls += 1
        return orig_open(*args, **kwargs)

    with patch.object(Image, "open", side_effect=counting_open):
        assert media_preview._prefers_contain(pic, "image") is False
        assert media_preview._prefers_contain(pic, "image") is False
    assert open_calls == 1
    assert media_preview._prefers_contain(pic, "screenshot") is True

    # Replacing file with wide aspect ratio busts cache via (mtime_ns, size).
    _save_png(pic, (2400, 600))
    assert media_preview._prefers_contain(pic, "image") is True

    w = _make_workspace(tmp_path / "vault")
    try:
        rid, cid, src_path = _insert_capture_with_image(w, image_size=(1600, 900))
        root = w.service.cfg.library_root
        with w.service.catalog_connection() as db:
            # sample=True skips thumbnail generation.
            sample_thumb, _, count = media_preview.resolve_card_media(
                db, root, rid, cid, sample=True
            )
            assert sample_thumb == str(src_path)
            assert count == 1
            assert not (root / "cache" / "thumbs").exists()

            # Normal mode returns original immediately on first paint and builds <=720px WEBP
            # in the background, serving the cached WEBP on subsequent hits.
            first_thumb, contain, count = media_preview.resolve_card_media(db, root, rid, cid)
            assert count == 1
            assert contain is False
            assert first_thumb == str(src_path)
            assert media_preview.wait_for_thumbnails(timeout=5.0)
            thumb, contain2, count2 = media_preview.resolve_card_media(db, root, rid, cid)
            assert count2 == 1
            assert contain2 is False
            assert thumb is not None and thumb.endswith("_720.webp")
            thumb_path = Path(thumb)
            assert thumb_path.is_relative_to(root / "cache" / "thumbs")
            with Image.open(thumb_path) as im:
                assert max(im.size) == 720
                assert im.format == "WEBP"

            # Small image skips thumbnail write and returns original.
            s_rid, s_cid, s_path = _insert_capture_with_image(
                w, url="https://example.org/small", image_size=(400, 300)
            )
            small_thumb, _, _ = media_preview.resolve_card_media(db, root, s_rid, s_cid)
            assert small_thumb == str(s_path)
            assert media_preview.wait_for_thumbnails(timeout=5.0)
            small_thumb2, _, _ = media_preview.resolve_card_media(db, root, s_rid, s_cid)
            assert small_thumb2 == str(s_path)

            # Read-only / mkdir OSError falls back cleanly to original.
            r_rid, r_cid, r_path = _insert_capture_with_image(
                w, url="https://example.org/ro", image_size=(1500, 1000)
            )
            with patch.object(Path, "mkdir", side_effect=OSError("read-only")):
                ro_thumb, _, _ = media_preview.resolve_card_media(db, root, r_rid, r_cid)
                assert media_preview.wait_for_thumbnails(timeout=5.0)
                ro_thumb2, _, _ = media_preview.resolve_card_media(db, root, r_rid, r_cid)
            assert ro_thumb == str(r_path)
            assert ro_thumb2 == str(r_path)

        # Symlinked cache/thumbs dir is rejected cleanly.
        w_sym = _make_workspace(tmp_path / "symvault")
        try:
            sr, sc, sp = _insert_capture_with_image(w_sym, image_size=(1400, 800))
            outside = tmp_path / "outside_cache"
            outside.mkdir()
            cache_dir = w_sym.service.cfg.library_root / "cache"
            cache_dir.mkdir(exist_ok=True)
            (cache_dir / "thumbs").symlink_to(outside)
            with w_sym.service.catalog_connection() as db:
                sym_thumb, _, _ = media_preview.resolve_card_media(
                    db, w_sym.service.cfg.library_root, sr, sc
                )
            assert sym_thumb == str(sp)
            assert list(outside.rglob("*")) == []
        finally:
            w_sym.close()
    finally:
        w.close()


def test_illustrations_cache_hits_and_invalidates_on_change(tmp_path):
    illustrations.clear_illustrations_cache()
    w = _make_workspace(tmp_path)
    try:
        rid, cid, _ = _insert_capture_with_image(w)
        root = w.service.cfg.library_root
        calls = 0
        orig = illustrations.capture_display_images

        def counted(*args, **kwargs):
            nonlocal calls
            calls += 1
            return orig(*args, **kwargs)

        with (
            patch.object(illustrations, "capture_display_images", side_effect=counted),
            w.service.catalog_connection() as db,
        ):
            out1, _ = illustrations.illustrations(
                db, root, rid, cid, [], first=True, originals=None
            )
            out2, _ = illustrations.illustrations(
                db, root, rid, cid, [], first=True, originals=None
            )
            assert calls == 1
            assert len(out1) == len(out2) == 1
            # Mutating returned dict does not poison cache.
            out1[0]["caption"] = "mutated"
            out3, _ = illustrations.illustrations(
                db, root, rid, cid, [], first=True, originals=None
            )
            assert out3[0]["caption"] == ""
            assert calls == 1

            # Adding an artifact invalidates the cache via total_changes/artifact signature.
            writer = CaptureWriter(root, rid, cid)
            buf = io.BytesIO()
            Image.new("RGB", (200, 200), (10, 20, 30)).save(buf, format="PNG")
            extra = writer.write_artifact(
                "image", "pic2.png", buf.getvalue(), mime="image/png", subdir="assets"
            )
            with db:
                db.execute(
                    "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (new_ulid(), cid, "image", extra.path, "image/png", extra.bytes, extra.sha256),
                )
            out4, _ = illustrations.illustrations(
                db, root, rid, cid, [], first=True, originals=None
            )
            assert calls == 2
            assert len(out4) == 2
    finally:
        w.close()


def test_illustrations_cache_hit_rejects_symlinked_file_and_parent(tmp_path):
    illustrations.clear_illustrations_cache()
    outside = tmp_path / "outside.png"
    _save_png(outside, (120, 120), (200, 10, 10))
    outside_dir = tmp_path / "outside_assets"
    outside_dir.mkdir()
    _save_png(outside_dir / "pic.png", (120, 120), (10, 200, 10))

    # Case 1: cached illustration file replaced with a symlink while DB stays unchanged.
    w_file = _make_workspace(tmp_path / "file_sym")
    try:
        rid, cid, img_path = _insert_capture_with_image(w_file)
        root = w_file.service.cfg.library_root
        with w_file.service.catalog_connection() as db:
            primed, _ = illustrations.illustrations(
                db, root, rid, cid, [], first=True, originals=None
            )
            assert primed[0]["path"] == str(img_path)
            img_path.unlink()
            img_path.symlink_to(outside)
            rechecked, _ = illustrations.illustrations(
                db, root, rid, cid, [], first=True, originals=None
            )
            assert rechecked[0]["path"] is None
            assert rechecked[0]["status"] == "本机图片路径不可用"
    finally:
        w_file.close()

    # Case 2: cached illustration parent directory replaced with a symlink while DB unchanged.
    w_dir = _make_workspace(tmp_path / "dir_sym")
    try:
        rid, cid, img_path = _insert_capture_with_image(w_dir)
        root = w_dir.service.cfg.library_root
        with w_dir.service.catalog_connection() as db:
            primed, _ = illustrations.illustrations(
                db, root, rid, cid, [], first=True, originals=None
            )
            assert primed[0]["path"] == str(img_path)
            assets_dir = img_path.parent
            backup_dir = assets_dir.parent / "assets_backup"
            assets_dir.rename(backup_dir)
            assets_dir.symlink_to(outside_dir)
            rechecked, _ = illustrations.illustrations(
                db, root, rid, cid, [], first=True, originals=None
            )
            assert rechecked[0]["path"] is None
            assert rechecked[0]["status"] == "本机图片路径不可用"
    finally:
        w_dir.close()


def test_browser_inbox_batches_artifact_queries(tmp_path):
    w = _make_workspace(tmp_path)
    try:
        for i in range(4):
            _insert_capture_with_image(
                w,
                platform="web",
                url=f"https://x.com/user{i}/status/{100 + i}",
                missing=["x_browser_detail"],
            )
        with w.service.catalog_connection() as db, db:
            for row in db.execute("SELECT resource_id FROM resources").fetchall():
                db.execute(
                    "INSERT INTO user_notes"
                    "(note_id,resource_id,capture_id,kind,body,author,status) "
                    "VALUES(?,?,NULL,'tag','浏览器剪藏','user','active')",
                    (new_ulid(), row["resource_id"]),
                )
        orig_connect = w.service.catalog_connection
        artifact_queries = 0

        class WrapConn:
            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql: str, params=()):
                nonlocal artifact_queries
                if "FROM artifacts" in sql:
                    artifact_queries += 1
                return self._inner.execute(sql, params)

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        from contextlib import contextmanager

        @contextmanager
        def wrapped_conn():
            with orig_connect() as conn:
                yield WrapConn(conn)

        with patch.object(w.service, "catalog_connection", wrapped_conn):
            inbox = browser.browser_inbox(w, section="all", page=1)
        assert inbox["list"]["total"] == 4
        assert all(item["label"] == "图文" for item in inbox["list"]["items"])
        assert artifact_queries == 1
    finally:
        w.close()


def test_article_schedules_preview_image_repair_off_hot_path(tmp_path):
    w = _make_workspace(tmp_path)
    try:
        rid, cid, _ = _insert_capture_with_image(
            w,
            url="https://example.org/repairable",
            missing=["image_failed"],
            with_html=True,
        )
        with views._REPAIR_CACHE_LOCK:
            views._REPAIR_CACHE.clear()
            views._REPAIR_INFLIGHT.clear()
        called = threading.Event()
        caller_thread: list[str] = []

        class FakePreview:
            missing_images = 3
            can_repair = True

        def fake_preview(_conn, _root, _rid, _cid):
            caller_thread.append(threading.current_thread().name)
            called.set()
            return FakePreview()

        with patch("siftark.service.article_repair.preview_image_repair", side_effect=fake_preview):
            first = views.article(w, rid, cid, None, None)
            assert first["repairable_images"] == 0
            assert called.wait(timeout=3.0)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with views._REPAIR_CACHE_LOCK:
                    if views._REPAIR_CACHE:
                        break
                time.sleep(0.02)
            assert caller_thread and caller_thread[0].startswith("repair-preview-")
            second = views.article(w, rid, cid, None, None)
            assert second["repairable_images"] == 3
    finally:
        w.close()


def test_bridge_lazy_validation_and_parallel_reads_and_stale_search(tmp_path):
    # Fresh subprocess confirms validate_call wrappers are not compiled eagerly at import.
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import siftark.desktop.bridge as b; "
            "assert len(b._COMMANDS) == 0, len(b._COMMANDS); "
            "assert len(b._RAW_COMMANDS) > 50",
        ],
        check=True,
        timeout=15,
    )

    w = _make_workspace(tmp_path)
    try:
        # Strict validation semantics preserved lazily on first call.
        bad = bridge.respond(w, bridge.Request(id=1, op="activity", args={"page": 0}))
        assert "error" in bad

        gate = threading.Event()
        search_entered = threading.Event()
        search_queries: list[str] = []
        orig_respond = bridge.respond

        def hooked_respond(ws, req):
            if req.op == "search":
                search_queries.append(req.args["text"])
                search_entered.set()
                gate.wait(timeout=3.0)
            return orig_respond(ws, req)

        # Fill both slow workers, queue two more searches so the middle one is dropped.
        requests = [
            {"id": 1, "op": "search", "args": {"text": "q1", "topic": None, "cursor": None}},
            {"id": 2, "op": "search", "args": {"text": "q2", "topic": None, "cursor": None}},
            {"id": 3, "op": "search", "args": {"text": "q3", "topic": None, "cursor": None}},
            {"id": 4, "op": "search", "args": {"text": "q4", "topic": None, "cursor": None}},
            {"id": 5, "op": "navigation", "args": {}},
        ]

        class SyncOutput:
            def __init__(self) -> None:
                self.lines: list[str] = []
                self.nav_done = threading.Event()

            def write(self, s: str) -> int:
                self.lines.append(s)
                if '"id":5' in s:
                    self.nav_done.set()
                return len(s)

            def flush(self) -> None:
                pass

        out = SyncOutput()
        with patch.object(bridge, "respond", side_effect=hooked_respond):
            t = threading.Thread(
                target=bridge.serve,
                args=(
                    w,
                    io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n"),
                    out,
                ),
            )
            t.start()
            assert search_entered.wait(timeout=3.0)
            # Navigation read must finish on the views pool WITHOUT waiting for gate!
            assert out.nav_done.wait(timeout=3.0)
            gate.set()
            t.join(timeout=5.0)
            assert not t.is_alive()

        replies = {json.loads(line)["id"]: json.loads(line) for line in out.lines if line.strip()}
        assert set(replies) == {1, 2, 3, 4, 5}
        assert replies[5]["data"]["total"] == 0
        # q3 was superseded by q4 before executing, so it exited with cancelled.
        assert replies[3]["data"]["mode"] == "cancelled"
        assert "q3" not in search_queries
    finally:
        w.close()
