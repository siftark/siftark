"""Comprehensive v0.2.0 Wave-2A tests: bilingual i18n, Plugin API v2, concurrency & view perf."""

from __future__ import annotations

import copy
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from PIL import Image

from siftark.agent import store
from siftark.application import experience
from siftark.application.workspace import Workspace
from siftark.desktop import bridge, illustrations, media_preview, sample, views
from siftark.desktop.bridge import Request, respond
from siftark.i18n import current_locale, use_locale
from siftark.jobs import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.plugins import (
    EmbedRule,
    EntitlementProvider,
    LicenseContext,
    PlatformPlugin,
    Plugin,
    SyncProvider,
    VaultProvider,
    WorkbenchAction,
    register_plugin,
    reset_plugins,
)
from siftark.policy import network
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy
from siftark.service import ClipService, LibraryConfig, organize
from siftark.service.resource_state import inspect_resource_state

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


@pytest.fixture(autouse=True)
def _isolate_plugins_and_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SIFTARK_CONFIG_PATH", str(tmp_path / "user-config.json"))
    monkeypatch.delenv("SIFTARK_UI_LANGUAGE", raising=False)
    media_preview.clear_media_caches()
    illustrations.clear_illustrations_cache()
    experience.invalidate_local_asr_cache()
    yield
    reset_plugins()
    media_preview.clear_media_caches()
    illustrations.clear_illustrations_cache()
    experience.invalidate_local_asr_cache()


def _find_cjk(obj: object, path: str = "$") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, str):
        if _CJK_RE.search(obj):
            found.append((path, obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            found.extend(_find_cjk(v, f"{path}.{k}"))
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            found.extend(_find_cjk(item, f"{path}[{i}]"))
    return found


def _assert_no_cjk(obj: object, label: str = "") -> None:
    leaks = _find_cjk(obj)
    assert not leaks, f"CJK leakage in {label}: {leaks}"


def _png_bytes(size: tuple[int, int] = (320, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (48, 110, 180)).save(buf, format="PNG")
    return buf.getvalue()


def _register_mock_v2_plugin() -> None:
    def _mock_vault_page(_ws, **_kwargs):
        return {
            "locale_seen": current_locale(),
            "title": "Deep Archive" if current_locale() == "en-US" else "中文归档",
            "items": [],
        }

    def _mock_ro(_ws):
        return {"ok": True, "locale": current_locale()}

    def _mock_rw(_ws):
        return {"ok": True, "written": True}

    register_plugin(
        Plugin(
            name="mock-v2-overlay",
            version="2.0.0",
            api_version=2,
            platforms=(
                PlatformPlugin(
                    id="demovid",
                    label="演示视频",
                    label_en="Demo Video",
                    source_kind="demovid",
                    hosts=frozenset({"demovid.example"}),
                    is_video=True,
                    supports_local_asr=True,
                    embed_rule=EmbedRule(
                        provider="demovid",
                        host="player.demovid.example",
                        path="/embed/primary",
                    ),
                    embed_rules=(
                        EmbedRule(
                            provider="demovid",
                            host="player.demovid.example",
                            path="/embed/secondary",
                        ),
                    ),
                ),
            ),
            vault_provider=VaultProvider(
                id="mock_vault",
                display_name="中文归档",
                display_name_en="Deep Archive",
                is_configured=lambda: True,
                vault_page=_mock_vault_page,
            ),
            sync_provider=SyncProvider(
                id="mock_sync",
                display_name="云同步",
                display_name_en="Cloud Sync",
                is_configured=lambda: True,
                status=lambda: {"ok": True},
            ),
            entitlement_provider=EntitlementProvider(
                id="mock_license",
                display_name="Mock License",
                resolve=lambda: LicenseContext(
                    tier="pro",
                    edition="pro",
                    badge_labels={"zh-CN": "专业版", "en-US": "Pro"},
                ),
            ),
            workbench_actions=(
                WorkbenchAction(
                    id="sync_now",
                    bridge_op="mock_ro",
                    placement="sidebar",
                    label="立即同步",
                    labels={"zh-CN": "立即同步", "en-US": "Sync Now"},
                    icon_key="sync",
                    readonly=True,
                ),
            ),
            bridge_commands={
                "mock_ro": _mock_ro,
                "mock_rw": _mock_rw,
            },
            readonly_bridge_commands=frozenset({"mock_ro"}),
        )
    )


def _call(ws: Workspace, op: str, **args) -> dict:
    return respond(ws, Request(id=1, op=op, args=args))


def test_all_desktop_bridge_ops_zero_cjk_leakage_in_en_us(tmp_path: Path):
    _register_mock_v2_plugin()
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "vault")))
    try:
        # Switch live to en-US via bridge op.
        lang_reply = _call(ws, "set_language", language="en_US")
        assert lang_reply["data"] == {"ui_language": "en-US"}
        assert ws.locale == "en-US"
        cfg_data = json.loads(Path(os.environ["SIFTARK_CONFIG_PATH"]).read_text(encoding="utf-8"))
        assert cfg_data["ui_language"] == "en-US"

        # Seed English article with image + SVG + missing image ref.
        md = tmp_path / "essay.md"
        md.write_text(
            "# Quiet Tools\n\n"
            "Good software stays calm and legible when you come back to read.\n\n"
            "![Missing Fig](missing-figure.png)\n\n"
            "Second paragraph about local libraries and clear citations.",
            encoding="utf-8",
        )
        cap_art = _call(
            ws,
            "capture",
            url="https://notes.example/quiet-tools",
            note="English note",
            intent="page",
            file=str(md),
        )
        _assert_no_cjk(cap_art, "capture")
        rid = cap_art["data"]["id"]
        art0 = _call(ws, "article", rid=rid, capture=None, doc=None, cursor=None)
        _assert_no_cjk(art0, "article(initial)")
        cid = art0["data"]["capture"]
        doc_id = art0["data"]["docs"][0]["id"]

        # Seed English X post + comments + snapshot + English YouTube video + browser clip + chat.
        vid_rid = new_ulid()
        vid_cid = new_ulid()
        x_rid = new_ulid()
        x_cid = new_ulid()
        clip_rid = new_ulid()
        clip_cid = new_ulid()
        x_writer = CaptureWriter(ws.service.cfg.library_root, x_rid, x_cid)
        disc_art = x_writer.write_artifact(
            "x_discussion",
            "disc.json",
            json.dumps(
                {"comments": [{"id": "c1", "text": "Great point!", "handle": ""}]}
            ).encode("utf-8"),
            mime="application/json",
        )
        snap_art = x_writer.write_artifact(
            "x_snapshot",
            "snap.json",
            json.dumps({"main_chars": 40, "comment_count": 1}).encode("utf-8"),
            mime="application/json",
        )
        with ws.service.catalog_connection() as db, db:
            # X post
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title,author,"
                "created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    x_rid,
                    "web",
                    "https://x.com/builder/status/42001",
                    "article",
                    "Short thread on tools",
                    "Builder",
                    "2026-12-28T10:00:00Z",
                ),
            )
            db.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,missing,dir) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    x_cid,
                    x_rid,
                    "https://x.com/builder/status/42001",
                    "2026-12-28T10:00:00Z",
                    "ok",
                    "browser_x",
                    "full_text",
                    1,
                    json.dumps(["x_browser_detail", "x_video_not_downloaded"]),
                    f"objects/{x_rid}/captures/{x_cid}",
                ),
            )
            db.execute(
                "INSERT INTO documents(doc_id,capture_id,ord,kind,text,origin,meta) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    new_ulid(),
                    x_cid,
                    0,
                    "paragraph",
                    "Building calm local-first desktop software.",
                    "source",
                    json.dumps({"x_role": "main", "x_post": "42001"}),
                ),
            )
            for kind, art in (("x_discussion", disc_art), ("x_snapshot", snap_art)):
                db.execute(
                    "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (new_ulid(), x_cid, kind, art.path, art.mime, art.bytes, art.sha256),
                )

            # Video awaiting transcription
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                "created_at) VALUES(?,?,?,?,?,?)",
                (
                    vid_rid,
                    "demovid",
                    "https://demovid.example/v/1",
                    "video",
                    "Architecture Talk",
                    "2026-12-28T11:00:00Z",
                ),
            )
            db.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,missing,dir) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    vid_cid,
                    vid_rid,
                    "https://demovid.example/v/1",
                    "2026-12-28T11:00:00Z",
                    "ok",
                    "demovid",
                    "metadata_only",
                    0,
                    "[]",
                    f"objects/{vid_rid}/captures/{vid_cid}",
                ),
            )
            db.execute(
                "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
                "VALUES(?,?,?,?,?,?)",
                (new_ulid(), vid_rid, vid_cid, "capture", "awaiting_deep_read", "{}"),
            )

            # Browser clip item
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                "created_at) VALUES(?,?,?,?,?,?)",
                (
                    clip_rid,
                    "web",
                    "https://notes.example/clipped",
                    "article",
                    "Clipped Web Essay",
                    "2026-12-28T12:00:00Z",
                ),
            )
            db.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,missing,dir) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    clip_cid,
                    clip_rid,
                    "https://notes.example/clipped",
                    "2026-12-28T12:00:00Z",
                    "ok",
                    "browser_clip",
                    "full_text",
                    1,
                    "[]",
                    f"objects/{clip_rid}/captures/{clip_cid}",
                ),
            )
            db.execute(
                "INSERT INTO user_notes(note_id,resource_id,capture_id,kind,body,author,status) "
                "VALUES(?,?,NULL,'tag','浏览器剪藏','user','active')",
                (new_ulid(), clip_rid),
            )

        # English chat session (store.enqueue manages its own BEGIN IMMEDIATE transaction)
        with ws.service.catalog_connection() as db:
            run, _ = store.enqueue(
                db,
                question="What is the main theme?",
                request_id="en-chat-001",
                owner=ws.agent.owner,
                scope={"capture": cid},
                scope_label="Quiet Tools",
                web_research=False,
            )
            session_id = run["session_id"]
            store.finish(
                db,
                run["run_id"],
                state="completed",
                label="Done",
                text="Calm local-first tools stay legible over time.",
            )

        # Navigation + Plugin API v2 checks
        nav_reply = _call(ws, "navigation")
        _assert_no_cjk(nav_reply, "navigation")
        nav = nav_reply["data"]
        assert nav["ui_language"] == "en-US"
        feats = nav["features"]
        assert feats["vault_label"] == "Deep Archive"
        assert feats["asr_platforms"] == [{"id": "demovid", "title": "Demo Video", "count": 0}]
        assert feats["embed_rules"] == [
            {"provider": "demovid", "host": "player.demovid.example", "path": "/embed/primary"},
            {"provider": "demovid", "host": "player.demovid.example", "path": "/embed/secondary"},
        ]
        assert feats["sync_enabled"] is True
        assert feats["sync_label"] == "Cloud Sync"
        assert feats["edition_badge"] == "Pro"
        assert feats["workbench_actions"] == [
            {
                "id": "sync_now",
                "bridge_op": "mock_ro",
                "placement": "sidebar",
                "label": "Sync Now",
                "icon_key": "sync",
                "readonly": True,
                "requires_confirmation": False,
                "platforms": [],
            }
        ]

        # Plugin hook receives active locale via use_locale()
        vp = _call(ws, "vault_page")
        _assert_no_cjk(vp, "vault_page")
        assert vp["data"]["locale_seen"] == "en-US"
        assert vp["data"]["title"] == "Deep Archive"

        # Exercise read views & study ops
        for op, args in [
            ("shelf", {"section": "all", "page": 1, "topic": None}),
            ("article", {"rid": rid, "capture": cid, "doc": None, "cursor": None}),
            ("article", {"rid": x_rid, "capture": x_cid, "doc": None, "cursor": None}),
            ("article", {"rid": vid_rid, "capture": vid_cid, "doc": None, "cursor": None}),
            ("search", {"text": "Quiet", "topic": None, "cursor": None}),
            ("activity", {"page": 1, "filter": "active"}),
            ("activity", {"page": 1, "filter": "all"}),
            ("today", {"minutes": 0, "offset": 0}),
            ("notebook", {"text": "", "kind": "all", "page": 1}),
            ("browser_inbox", {"section": "all", "page": 1}),
            ("history", {"text": "", "page": 1}),
            ("conversation", {"session": session_id}),
            ("usage", {"days": 30}),
            ("capabilities", {"probe_asr": False}),
            ("inspect_resource", {"rid": vid_rid, "capture": vid_cid}),
            ("transcription_status", {"rid": vid_rid, "capture": vid_cid}),
            ("pending_actions", {}),
            ("transcription_settings", {}),
            ("search_settings", {}),
            ("mcp_config", {}),
            ("embedding_status", {}),
            ("subscriptions", {}),
            ("check_updates", {"cursor": None}),
            ("plan_links", {"text": "https://notes.example/quiet-tools\nhttps://new.example/1"}),
        ]:
            reply = _call(ws, op, **args)
            assert "data" in reply, (op, reply)
            _assert_no_cjk(reply, f"op:{op}")

        # Exercise write ops & study ops
        c_res = _call(ws, "collect_passage", rid=rid, capture=cid, doc=doc_id)
        _assert_no_cjk(c_res, "collect_passage")
        note_id = c_res["data"]["id"]
        _assert_no_cjk(_call(ws, "review", note=note_id), "review")
        _assert_no_cjk(
            _call(ws, "save_reflection", note=note_id, text="Short reflection."),
            "save_reflection",
        )
        _assert_no_cjk(_call(ws, "bookmark", capture=cid, doc=doc_id), "bookmark")
        _assert_no_cjk(
            _call(ws, "annotate", rid=rid, capture=cid, doc=doc_id, text="A second note"),
            "annotate",
        )
        _assert_no_cjk(_call(ws, "update_note", note_id=note_id, body="Edited note"), "update_note")
        _assert_no_cjk(_call(ws, "delete_note", note_id=note_id), "delete_note")
        t_res = _call(ws, "topic", rid=rid, title="Reading", topic=None)
        _assert_no_cjk(t_res, "topic")
        tid = t_res["data"]["id"]
        _assert_no_cjk(_call(ws, "rename_topic", topic_id=tid, title="Essays"), "rename_topic")
        _assert_no_cjk(
            _call(ws, "remove_topic_member", topic_id=tid, rid=rid), "remove_topic_member"
        )
        _assert_no_cjk(_call(ws, "delete_topic", topic_id=tid), "delete_topic")
        _assert_no_cjk(
            _call(ws, "organize_article", rid=rid, field="tag", text="essays"), "organize_tag"
        )
        _assert_no_cjk(_call(ws, "remove_tag", rid=rid, tag="essays"), "remove_tag")
        _assert_no_cjk(
            _call(ws, "organize_article", rid=rid, field="title", text="Calm Tools"),
            "organize_title",
        )
        _assert_no_cjk(_call(ws, "mark", rid=rid, field="pin", enabled=True), "mark")
        _assert_no_cjk(_call(ws, "remove_resource", rid=rid), "remove_resource")
        _assert_no_cjk(_call(ws, "restore_resource", rid=rid), "restore_resource")
        _assert_no_cjk(_call(ws, "export", capture=cid, topic=None), "export")
        _assert_no_cjk(_call(ws, "set_theme", theme="dark"), "set_theme")
        _assert_no_cjk(
            _call(
                ws,
                "save_model_price",
                provider="api.example",
                model="demo",
                currency="USD",
                input_per_million="1.0",
            ),
            "save_model_price",
        )
        _assert_no_cjk(_call(ws, "save_search_settings", provider=""), "save_search_settings")
        _assert_no_cjk(
            _call(ws, "save_asr_endpoint", endpoint="http://127.0.0.1:8000/v1/audio/transcriptions"),
            "save_asr_endpoint",
        )
        _assert_no_cjk(
            _call(
                ws,
                "save_transcription_settings",
                enabled=False,
                platforms=[],
                allow_audio_fetch=False,
                include_imports=False,
                keep_audio=False,
            ),
            "save_transcription_settings",
        )
        bkp_dir = tmp_path / "bkp-en"
        restore_dir = tmp_path / "restored-en"
        _assert_no_cjk(_call(ws, "create_backup", dest=str(bkp_dir)), "create_backup")
        _assert_no_cjk(_call(ws, "verify_backup", backup_dir=str(bkp_dir)), "verify_backup")
        _assert_no_cjk(
            _call(ws, "restore_backup_cmd", backup_dir=str(bkp_dir), target=str(restore_dir)),
            "restore_backup_cmd",
        )
        _assert_no_cjk(_call(ws, "reparse_video", rid=vid_rid), "reparse_video")
        _assert_no_cjk(_call(ws, "retry_stage", rid=rid, stage="index"), "retry_stage_ok")

        # Expected error responses in en-US must also contain ZERO CJK
        with patch.object(
            bridge, "embedding_cache_status", return_value={"installed": False, "size_mb": 0.0}
        ):
            for op, args in [
                ("unknown_op_v2", {}),
                ("activity", {"page": 0}),
                (
                    "ask",
                    {
                        "question": "Summarize this",
                        "request_id": "en-ask-0001",
                        "web": False,
                        "session": None,
                        "capture": None,
                        "topic": None,
                    },
                ),
                ("summarize", {"capture": cid, "fresh": False}),
                ("translate", {"capture": cid}),
                ("retry", {"rid": "nonexistent"}),
                ("retry_stage", {"rid": "nonexistent", "stage": "index"}),
                (
                    "save_limits",
                    {"max_model_calls": 4, "max_tool_calls": 4, "request_timeout_s": 30},
                ),
                ("download_embeddings", {"hf_endpoint": "https://127.0.0.1/mirror"}),
                ("reindex_embeddings", {}),
                ("set_library_root", {"path": "/"}),
                ("confirm_action", {"action_id": "missing"}),
                ("reject_action", {"action_id": "missing"}),
                ("cancel_action", {"action_id": "missing"}),
                ("register_browser", {"client": "chrome"}),
            ]:
                err_reply = _call(ws, op, **args)
                assert "error" in err_reply, (op, err_reply)
                _assert_no_cjk(err_reply, f"error:{op}")

        # Verify serve() thread pools (reads + slow) inherit workspace.locale via use_locale()
        stream = io.StringIO(
            json.dumps({"id": 1, "op": "navigation", "args": {}})
            + "\n"
            + json.dumps(
                {"id": 2, "op": "search", "args": {"text": "Quiet", "topic": None, "cursor": None}}
            )
            + "\n"
            + "bad-json\n"
        )
        out = io.StringIO()
        bridge.serve(ws, stream, out)
        replies = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        assert len(replies) == 3
        _assert_no_cjk(replies, "serve_pools")

        # Clean OSS mode (no commercial/v2 plugin): zero upsell defaults
        reset_plugins()
        oss_nav = _call(ws, "navigation")["data"]
        _assert_no_cjk(oss_nav, "oss_navigation")
        assert oss_nav["features"]["sync_enabled"] is False
        assert oss_nav["features"]["sync_label"] is None
        assert oss_nav["features"]["edition_badge"] is None
        assert oss_nav["features"]["workbench_actions"] == []
    finally:
        ws.close()


def test_live_set_language_in_sample_mode_and_readonly_plugin_commands(tmp_path: Path):
    _register_mock_v2_plugin()
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "sample-lib")), sample=True)
    try:
        assert _call(ws, "set_language", language="en")["data"] == {"ui_language": "en-US"}
        assert ws.locale == "en-US"
        nav = _call(ws, "navigation")["data"]
        assert nav["ui_language"] == "en-US"
        _assert_no_cjk(nav, "sample_nav_en")
        today_en = _call(ws, "today")["data"]
        _assert_no_cjk(today_en, "sample_today_en")

        # Switch back to zh-CN live
        assert _call(ws, "set_language", language="zh-CN")["data"] == {"ui_language": "zh-CN"}
        assert "周" in _call(ws, "today")["data"]["date"]

        # Formal Plugin.readonly_bridge_commands allows mock_ro and blocks mock_rw in sample mode
        assert _call(ws, "mock_ro")["data"]["ok"] is True
        assert "error" in _call(ws, "mock_rw")
    finally:
        ws.close()


def test_structured_error_flags_fatal_ai_unconfigured_sample_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    try:
        _call(ws, "set_language", language="en-US")
        # 1. code="ai_unconfigured" on ask with no AI configured
        ask_err = _call(
            ws,
            "ask",
            question="Hello",
            request_id="req-ai-0001",
            web=False,
            session=None,
            capture=None,
            topic=None,
        )
        assert ask_err["code"] == "ai_unconfigured"
        _assert_no_cjk(ask_err, "ask_ai_unconfigured")

        # 2. sample_partial=True on partial sample dir
        partial_dir = tmp_path / "partial-sample"
        partial_dir.mkdir()
        (partial_dir / "junk.txt").write_text("leftover", encoding="utf-8")
        monkeypatch.setattr(sample, "SAMPLE_ROOT", partial_dir)
        sample_err = _call(ws, "open_sample_vault", reset_partial=False)
        assert sample_err["sample_partial"] is True
        _assert_no_cjk(sample_err, "open_sample_vault_partial")
    finally:
        ws.close()

    # 3. fatal=True on boot schema mismatch in subprocess (with en-US locale!)
    old_vault = tmp_path / "old-vault"
    old_vault.mkdir()
    with sqlite3.connect(old_vault / "catalog.sqlite") as conn:
        conn.execute("PRAGMA user_version = 2")
    env = {
        **os.environ,
        "PYTHONPATH": f"{Path(__file__).resolve().parents[2] / 'src'}",
        "SIFTARK_UI_LANGUAGE": "en-US",
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "siftark.desktop.bridge", "--root", str(old_vault)],
        text=True,
        input="",
        capture_output=True,
        timeout=15,
        check=True,
        env=env,
    )
    boot_reply = json.loads(proc.stdout)
    assert boot_reply["id"] == 0
    assert boot_reply["fatal"] is True
    assert boot_reply["data"]["upgrade_required"] is True
    _assert_no_cjk(boot_reply, "boot_schema_mismatch_en")


def test_create_backup_pause_drain_and_resume_in_finally(tmp_path: Path):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    try:
        # Holding intake_lock rejects backup immediately.
        assert ws.intake_lock.acquire(blocking=False)
        try:
            busy = _call(ws, "create_backup", dest=str(tmp_path / "busy-bk"))
            assert "error" in busy
        finally:
            ws.intake_lock.release()

        # Verify pause_and_drain order, RO connection close, and resume on both success & failure.
        events: list[str] = []
        orig_runner_pause = ws.runner.pause_and_drain
        orig_runner_resume = ws.runner.resume
        orig_asr_pause = ws.asr_loop.pause_and_drain
        orig_asr_resume = ws.asr_loop.resume
        orig_ri_close = ws.reading_index.close

        def _rec(name, fn):
            def _wrapped(*a, **kw):
                events.append(name)
                return fn(*a, **kw)

            return _wrapped

        # Prime persistent check_updates RO connection first.
        _call(ws, "check_updates", cursor=None)
        state, _ = bridge._get_updates_state(ws)
        assert state.conn is not None

        with (
            patch.object(
                ws.runner, "pause_and_drain", side_effect=_rec("runner_pause", orig_runner_pause)
            ),
            patch.object(
                ws.runner, "resume", side_effect=_rec("runner_resume", orig_runner_resume)
            ),
            patch.object(
                ws.asr_loop, "pause_and_drain", side_effect=_rec("asr_pause", orig_asr_pause)
            ),
            patch.object(ws.asr_loop, "resume", side_effect=_rec("asr_resume", orig_asr_resume)),
            patch.object(ws.reading_index, "close", side_effect=_rec("ri_close", orig_ri_close)),
        ):
            ok_reply = _call(ws, "create_backup", dest=str(tmp_path / "ok-bk"))
            assert ok_reply["data"]["ok"] is True
        assert state.conn is None  # closed before backup
        assert events == ["runner_pause", "asr_pause", "ri_close", "asr_resume", "runner_resume"]
        assert not ws.runner.paused()
        assert not ws.asr_loop.paused()

        # If asr_loop.pause_and_drain fails/times out, both resume cleanly in finally!
        with (
            patch.object(ws.asr_loop, "pause_and_drain", return_value=False),
            patch.object(ws.asr_loop, "resume", wraps=ws.asr_loop.resume) as asr_res,
            patch.object(ws.runner, "resume", wraps=ws.runner.resume) as run_res,
        ):
            fail_reply = _call(ws, "create_backup", dest=str(tmp_path / "fail-bk"))
            assert "error" in fail_reply
        assert asr_res.called and run_res.called
        assert not ws.runner.paused()
    finally:
        ws.close()


def test_check_updates_data_version_fast_path_and_external_change_kicks_stages(tmp_path: Path):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    try:
        c0 = bridge.check_updates(ws, None)
        # Idle poll hits PRAGMA data_version fast path without running count_active_tasks.
        with (
            patch.object(
                bridge, "count_active_tasks", side_effect=AssertionError("must hit cache")
            ),
            patch.object(ws.stages, "kick") as kick_idle,
        ):
            c1 = bridge.check_updates(ws, c0["cursor"])
        assert c1["cursor"] == c0["cursor"]
        assert c1["changed"] is False
        assert not kick_idle.called

        # External process write (e.g. browser clipper native_host.py) bumps data_version ->
        # invalidates cache AND immediately kicks workspace.stages.kick()!
        ext = sqlite3.connect(ws.service.cfg.catalog_path)
        try:
            ext.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                "created_at) VALUES(?,?,?,?,?,?)",
                (
                    new_ulid(),
                    "web",
                    "https://ext.example/clipped",
                    "article",
                    "External Clip",
                    "2026-12-28T15:00:00Z",
                ),
            )
            ext.commit()
        finally:
            ext.close()

        with patch.object(ws.stages, "kick") as kick_ext:
            c2 = bridge.check_updates(ws, c0["cursor"])
        assert c2["changed"] is True
        assert c2["cursor"] != c0["cursor"]
        assert kick_ext.called

        # Subsequent idle poll hits fast path again!
        with (
            patch.object(
                bridge, "count_active_tasks", side_effect=AssertionError("must hit cache")
            ),
            patch.object(ws.stages, "kick") as kick_idle2,
        ):
            c3 = bridge.check_updates(ws, c2["cursor"])
        assert c3["changed"] is False
        assert not kick_idle2.called
    finally:
        ws.close()


def test_source_cache_coherency_on_in_place_update(tmp_path: Path):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    try:
        rid = new_ulid()
        with ws.service.catalog_connection() as db, db:
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                "created_at) VALUES(?,?,?,?,?,?)",
                (rid, "web", "https://example.org/doc", "article", "Doc", "2026-12-28T10:00:00Z"),
            )
        nav1 = views.navigation(ws)
        assert {s["id"]: s["count"] for s in nav1["sources"]} == {"web": 1}

        # Mutate native_id IN PLACE (count, max(created_at), max(resource_id) all stay identical!).
        with ws.service.catalog_connection() as db, db:
            db.execute(
                "UPDATE resources SET native_id=? WHERE resource_id=?",
                ("https://github.com/org/repo", rid),
            )
        nav2 = views.navigation(ws)
        assert {s["id"]: s["count"] for s in nav2["sources"]} == {"github": 1}
    finally:
        ws.close()


def test_activity_sql_prefilter_and_batch_stage_progress_single_doc_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(views, "PAGE_SIZE", 5)
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    try:
        with ws.service.catalog_connection() as db, db:
            for i in range(25):
                r = new_ulid()
                c = new_ulid()
                db.execute(
                    "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                    "created_at) VALUES(?,?,?,?,?,?)",
                    (
                        r,
                        "web",
                        f"https://done.example/{i}",
                        "article",
                        f"Done {i}",
                        f"2026-12-20T10:{i:02d}:00Z",
                    ),
                )
                db.execute(
                    "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                    "access_state,adapter,coverage_mode,coverage_complete,missing,dir) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        c,
                        r,
                        f"https://done.example/{i}",
                        f"2026-12-20T10:{i:02d}:00Z",
                        "ok",
                        "web",
                        "full_text",
                        1,
                        "[]",
                        f"objects/{r}/captures/{c}",
                    ),
                )
                db.execute(
                    "INSERT INTO documents(doc_id,capture_id,ord,kind,text,origin) "
                    "VALUES(?,?,?,?,?,?)",
                    (new_ulid(), c, 0, "paragraph", "Completed article body text.", "source"),
                )
            # 2 active items: 1 processing job + 1 untranscribed video
            r_job = new_ulid()
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                "created_at) VALUES(?,?,?,?,?,?)",
                (
                    r_job,
                    "web",
                    "https://active.example/1",
                    "article",
                    "Working",
                    "2026-12-21T01:00:00Z",
                ),
            )
            db.execute(
                "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
                "VALUES(?,?,?,?,?,?)",
                (new_ulid(), r_job, None, "capture", "processing", "{}"),
            )
            r_vid = new_ulid()
            c_vid = new_ulid()
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                "created_at) VALUES(?,?,?,?,?,?)",
                (r_vid, "youtube", "vid_prefilter_1", "video", "Video", "2026-12-21T02:00:00Z"),
            )
            db.execute(
                "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                "access_state,adapter,coverage_mode,coverage_complete,missing,dir) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    c_vid,
                    r_vid,
                    "https://www.youtube.com/watch?v=vid_prefilter_1",
                    "2026-12-21T02:00:00Z",
                    "ok",
                    "youtube",
                    "metadata_only",
                    0,
                    "[]",
                    f"objects/{r_vid}/captures/{c_vid}",
                ),
            )

        batch_sizes: list[int] = []
        orig_bsp = views.batch_stage_progress

        def _spy_bsp(db, service, rids, **kw):
            batch_sizes.append(len(rids))
            return orig_bsp(db, service, rids, **kw)

        with patch.object(views, "batch_stage_progress", side_effect=_spy_bsp):
            active = views.activity(ws, page=1, filter="active")
            assert active["counts"] == {"active": 2, "completed": 25, "all": 27}
            assert len(active["items"]) == 2
            assert batch_sizes == [2]  # ONLY prefiltered candidates!

            batch_sizes.clear()
            completed = views.activity(ws, page=1, filter="completed")
            assert len(completed["items"]) == 5
            assert batch_sizes == [2, 5]  # 2 active candidates + 5 paginated completed!

        # Verify batch_stage_progress executes 1 documents scan (merged MAX(start_ms IS NOT NULL))
        doc_queries = 0

        class _CountDocs:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                nonlocal doc_queries
                if "FROM documents" in sql:
                    doc_queries += 1
                return self._inner.execute(sql, params)

        with ws.service.catalog_connection() as db:
            all_rids = [r[0] for r in db.execute("SELECT resource_id FROM resources").fetchall()]
            experience.batch_stage_progress(_CountDocs(db), ws.service, all_rids)  # type: ignore[arg-type]
        assert doc_queries == 1
    finally:
        ws.close()


def test_shelf_batched_images_redaction_and_search_redaction(tmp_path: Path):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    try:
        secret_tok = "sk-live-secret1234567890abcdef"
        secret_url = "https://alice:topsecret@api.example/v1/doc?token=mysecretvalue#frag"
        rids = []
        for idx, (url, platform) in enumerate(
            [
                ("https://notes.example/secret-doc", "web"),
                ("https://x.com/alice/status/99001", "web"),
            ]
        ):
            rid = new_ulid()
            cid = new_ulid()
            rids.append(rid)
            writer = CaptureWriter(ws.service.cfg.library_root, rid, cid)
            art = writer.write_artifact(
                "image", f"p{idx}.png", _png_bytes(), mime="image/png", subdir="assets"
            )
            with ws.service.catalog_connection() as db, db:
                db.execute(
                    "INSERT INTO resources(resource_id,platform,native_id,content_type,title,"
                    "author,created_at) VALUES(?,?,?,?,?,?,?)",
                    (
                        rid,
                        platform,
                        url,
                        "article",
                        f"Clean Title {idx}",
                        "alice",
                        f"2026-12-28T10:0{idx}:00Z",
                    ),
                )
                db.execute(
                    "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
                    "access_state,adapter,coverage_mode,coverage_complete,missing,dir) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        rid,
                        url,
                        f"2026-12-28T10:0{idx}:00Z",
                        "ok",
                        "web",
                        "full_text",
                        1,
                        "[]",
                        f"objects/{rid}/captures/{cid}",
                    ),
                )
                db.execute(
                    "INSERT INTO documents(doc_id,capture_id,ord,kind,text,origin) "
                    "VALUES(?,?,?,?,?,?)",
                    (
                        new_ulid(),
                        cid,
                        0,
                        "paragraph",
                        f"Check needle {secret_tok} and {secret_url} carefully.",
                        "source",
                    ),
                )
                db.execute(
                    "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (new_ulid(), cid, "image", art.path, "image/png", art.bytes, art.sha256),
                )
                organize.set_title_override(
                    db, rid, f"Override {secret_tok} {secret_url}"
                )

        # Shelf uses 1 batched batch_capture_display_images call (zero per-card N+1 calls!).
        with patch(
            "siftark.desktop.media_preview.capture_display_images",
            side_effect=AssertionError("shelf must use batch_capture_display_images"),
        ):
            sh = views.shelf(ws, "all", None, 1)
        assert len(sh["items"]) == 2
        for card in sh["items"]:
            blob = json.dumps(card)
            assert secret_tok not in blob
            assert "topsecret" not in blob
            assert "mysecretvalue" not in blob

        # Search redacts title_override and excerpt too.
        sr = views.search(ws, "needle")
        assert sr["items"]
        sr_blob = json.dumps(sr)
        assert secret_tok not in sr_blob
        assert "topsecret" not in sr_blob
        assert "mysecretvalue" not in sr_blob
    finally:
        ws.close()


def test_article_guards_reply_count_and_transcription_for_web_article(tmp_path: Path):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    try:
        md = tmp_path / "a.md"
        md.write_text("# Web Essay\n\nPlain web article body paragraph.", encoding="utf-8")
        cap = _call(
            ws, "capture", url="https://notes.example/web", note="", intent="page", file=str(md)
        )
        rid = cap["data"]["id"]
        sql_seen: list[str] = []
        orig_search_conn = ws.service.search_connection

        from contextlib import contextmanager

        class _TraceConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, params=()):
                sql_seen.append(sql)
                return self._inner.execute(sql, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def _traced_search():
            with orig_search_conn() as db:
                yield _TraceConn(db)

        with (
            patch.object(ws.service, "search_connection", side_effect=_traced_search),
            patch(
                "siftark.service.resource_state.inspect_resource_state",
                side_effect=AssertionError("non-video must not call inspect_resource_state"),
            ),
        ):
            art = views.article(ws, rid, None, None, None)
        assert art["reply_count"] == 0
        assert art["transcription"] is None
        assert not any("x_post" in s for s in sql_seen), "non-X article must skip x_post JSON scan"
        batched_art_scans = [
            s for s in sql_seen if "FROM artifacts WHERE capture_id=? AND kind IN" in s
        ]
        assert len(batched_art_scans) == 1
        separate_art_scans = [
            s
            for s in sql_seen
            if "FROM artifacts WHERE capture_id=? AND kind=" in s
            and "kind='summary'" not in s
            and "EXISTS (SELECT 1 FROM artifacts" not in s
        ]
        assert not separate_art_scans, f"redundant per-capture scans: {separate_art_scans}"
    finally:
        ws.close()


def test_embedding_job_manager_no_global_env_mutation_and_dynamic_i18n(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    monkeypatch.setattr(network, "_default_resolver", lambda host: ["93.184.216.34"])
    try:
        # Reject private/loopback/insecure endpoints via NetworkGuard
        for bad in ("http://mirror.example", "https://127.0.0.1", "https://169.254.169.254"):
            with pytest.raises(bridge.Notice):
                bridge._validate_hf_endpoint(bad, policy=ws.service.policy)

        seen: dict[str, object] = {}
        done = threading.Event()

        def fake_dl(*, hf_endpoint=None, progress_callback=None, cancel_event=None):
            seen["hf_endpoint"] = hf_endpoint
            seen["env_hf_endpoint"] = os.environ.get("HF_ENDPOINT")
            if progress_callback:
                progress_callback({"stage": "downloading", "message": "raw"})
            done.set()
            return {"installed": True}

        mgr = bridge._EmbeddingJobManager()
        with (
            patch.object(bridge, "_download_embeddings", side_effect=fake_dl),
            patch.object(bridge, "_run_reindex_internal", return_value=7),
        ):
            mgr.start_download(ws, "https://hf-mirror.example")
            assert done.wait(timeout=3.0)
            if mgr._thread:
                mgr._thread.join(timeout=3.0)

        assert seen["hf_endpoint"] == "https://hf-mirror.example"
        assert seen["env_hf_endpoint"] is None
        assert "HF_ENDPOINT" not in os.environ

        with use_locale("zh-CN"):
            zh_snap = mgr.snapshot()
        with use_locale("en-US"):
            en_snap = mgr.snapshot()
        assert "7" in zh_snap["message"] and "已索引" in zh_snap["message"]
        assert "7" in en_snap["message"]
        _assert_no_cjk(en_snap, "embedding_snapshot_en")
    finally:
        ws.close()


def test_stage_loop_idle_gate_and_no_duplicate_acquisition_recovery(tmp_path: Path):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib")))
    try:
        assert ws.stages.worker._recover_acquisitions is False
        assert ws.stages.index_worker._recover_acquisitions is False

        # First idle scan populates data_version idle cache.
        ws.stages._scan()
        ws.stages._scan_index()
        ws.stages._scan_capture()

        # Second idle scan must NOT touch catalog_connection() or StageWorker.run_once!
        with (
            patch.object(
                ws.service,
                "catalog_connection",
                side_effect=AssertionError("idle scan must not open RW catalog_connection"),
            ),
            patch.object(
                ws.stages.worker,
                "run_once",
                side_effect=AssertionError("idle scan must not call run_once"),
            ),
        ):
            ws.stages._scan()
            ws.stages._scan_index()
            ws.stages._scan_capture()
    finally:
        ws.close()


def test_resource_state_probe_local_asr_enforces_policy_allowlist(tmp_path: Path):
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["asr"]["endpoint"] = "http://127.0.0.1:9999/v1/audio/transcriptions"
    policy = Policy.from_dict(doc)
    rid = new_ulid()
    with svc.catalog_connection() as db, db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (rid, "youtube", "vid_policy_chk", "video", "Policy Video", "2026-12-28T10:00:00Z"),
        )
        with (
            patch.object(
                httpx.Client,
                "get",
                side_effect=AssertionError("non-allowlisted endpoint must be blocked before HTTP"),
            ),
            use_locale("en-US"),
        ):
            state = inspect_resource_state(
                db, svc.cfg.library_root, policy, resource_id=rid, probe_provider=True
            )
    readiness = state["transcription"]["provider_readiness"]
    assert readiness["reason"] == "endpoint_forbidden"
    _assert_no_cjk(state, "resource_state_en")
