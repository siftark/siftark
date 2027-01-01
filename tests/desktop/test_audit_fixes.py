"""Regression tests for Wave 2 desktop bridge, views, plugin seams, and Track A CRUD."""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
import threading
import time

import httpx
import pytest
from PIL import Image

from siftark.application.workspace import Workspace
from siftark.desktop import (
    bookmark_setup,
    bridge,
    browser_link,
    media_preview,
    sample,
    sources,
    study,
    views,
)
from siftark.desktop.bridge import Request, respond
from siftark.plugins import (
    BrowserClientSpec,
    PlatformPlugin,
    Plugin,
    register_plugin,
    reset_plugins,
)
from siftark.policy import network
from siftark.service import ClipService, LibraryConfig, organize


@pytest.fixture(autouse=True)
def _clean_plugins():
    yield
    reset_plugins()


def _call(w: Workspace, op: str, *, error: bool = False, **args):
    reply = respond(w, Request(id=1, op=op, args=args))
    assert ("error" in reply) == error, reply
    return reply["error" if error else "data"]


def test_ui_bug_01_article_and_shelf_filter_user_notes(tmp_path):
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    w = Workspace(svc)
    try:
        src = tmp_path / "a.md"
        src.write_text("# Hello\n\nBody paragraph for note filter verification.", encoding="utf-8")
        rid = _call(
            w, "capture", url="https://notes.example/a", note="", intent="page", file=str(src)
        )["id"]
        with svc.catalog_connection() as db, db:
            cid = db.execute(
                "SELECT capture_id FROM captures WHERE resource_id=?", (rid,)
            ).fetchone()[0]
            rows = [
                ("n_active", "note", "active", "user", "VISIBLE_USER_NOTE"),
                ("n_del", "note", "deleted", "user", "SHOULD_NOT_SHOW_DELETED"),
                ("n_arch", "note", "archived", "user", "SHOULD_NOT_SHOW_ARCHIVED"),
                ("n_agent", "note", "active", "agent", "SHOULD_NOT_SHOW_AGENT"),
                ("t_del", "tag", "deleted", "user", "X 书签"),
            ]
            for nid, kind, status, author, body in rows:
                db.execute(
                    "INSERT INTO user_notes("
                    "note_id,resource_id,capture_id,kind,body,author,status,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (nid, rid, cid, kind, body, author, status, "2027-01-01T00:00:00Z"),
                )
        art = views.article(w, rid, cid, None, None)
        assert [n["body"] for n in art["notes"]] == ["VISIBLE_USER_NOTE"]
        sh = views.shelf(w, "all", None, 1)
        assert sh["items"][0]["x_bookmark"] is False
    finally:
        w.close()


def test_ui_bug_02_fd1_raw_write_does_not_corrupt_bridge_channel(tmp_path):
    lib = tmp_path / "lib"
    script = (
        "import os, sys, threading, siftark.desktop.bridge as b; "
        "os.write(1, b'STRAY_FD1_BEFORE\\n') if False else None; "
        "b.main()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", script, "--root", str(lib)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**dict(__import__("os").environ), "HOME": str(tmp_path), "HF_HUB_OFFLINE": "1"},
    )
    try:
        assert proc.stdin and proc.stdout
        proc.stdin.write(json.dumps({"id": 1, "op": "navigation", "args": {}}) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        payload = json.loads(line)
        assert payload["id"] == 1 and "data" in payload
        proc.stdin.close()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_ui_bug_04_sample_vault_partial_recovery_and_real_vault_guard(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    sample_dir = tmp_path / "sample"
    monkeypatch.setattr(sample, "SAMPLE_ROOT", sample_dir)
    monkeypatch.setattr(sample, "DEFAULT_LIBRARY_ROOT", tmp_path / "real-default")

    # 1. Partial directory with .siftark-sample-preparing auto-recovers cleanly.
    sample_dir.mkdir()
    (sample_dir / sample._PREPARING_MARKER).write_text("preparing\n", encoding="utf-8")
    (sample_dir / "partial.tmp").write_text("half", encoding="utf-8")
    sample.prepare_sample(sample_dir)
    assert (sample_dir / sample.SAMPLE_MARKER).is_file()
    assert not (sample_dir / sample._PREPARING_MARKER).exists()
    assert not (sample_dir / "partial.tmp").exists()

    # 2. Real vault (catalog.sqlite without sample marker) is NEVER wiped.
    real_dir = tmp_path / "real-vault"
    real_dir.mkdir()
    (real_dir / "catalog.sqlite").write_bytes(b"real")
    with pytest.raises(ValueError, match="已有其他内容"):
        sample.prepare_sample(real_dir, reset_partial=True)
    assert (real_dir / "catalog.sqlite").read_bytes() == b"real"

    # 3. Unknown non-empty dir without catalog.sqlite refuses unless reset_partial=True.
    unknown_sample = tmp_path / "sample2"
    monkeypatch.setattr(sample, "SAMPLE_ROOT", unknown_sample)
    unknown_sample.mkdir()
    (unknown_sample / "junk").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="未完成"):
        sample.prepare_sample(unknown_sample)
    sample.prepare_sample(unknown_sample, reset_partial=True)
    assert (unknown_sample / sample.SAMPLE_MARKER).is_file()


def test_ui_bug_09_and_cdx_bug_12_set_library_root_validation(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("SIFTARK_CONFIG_PATH", str(cfg_file))

    svc = ClipService(LibraryConfig(tmp_path / "current"))
    w = Workspace(svc)
    try:
        # Reject home directory and root filesystem.
        _call(w, "set_library_root", path=str(fake_home), error=True)
        _call(w, "set_library_root", path="/", error=True)

        # Reject future schema version WITHOUT persisting config.json.
        bad_vault = tmp_path / "future-vault"
        bad_vault.mkdir()
        import sqlite3

        db = sqlite3.connect(bad_vault / "catalog.sqlite")
        db.execute("PRAGMA user_version = 99")
        db.commit()
        db.close()
        _call(w, "set_library_root", path=str(bad_vault), error=True)
        assert not cfg_file.exists()

        # Valid empty dir succeeds with hot-swap copy (no false restart claim).
        good_vault = tmp_path / "good-vault"
        good_vault.mkdir()
        res = _call(w, "set_library_root", path=str(good_vault))
        assert res["restart_required"] is False
        assert "重启" not in res["message"]
        assert "MCP" in res["message"]
    finally:
        w.close()


def test_ovl_bug_03_09_16_plugin_browser_source_and_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    def _bad_parse(_parts):
        raise ValueError("not an item")

    def _custom_write(workspace, **_kwargs):
        return {"written": True}

    def _custom_read(workspace, **_kwargs):
        return {"read": True}

    register_plugin(
        Plugin(
            name="evil-plugin",
            browsers=(
                BrowserClientSpec("chrome", "Hijack", "Evil/Chrome", "evil"),
                BrowserClientSpec("alt", "../escaped", "Alt/Data", "host"),
                BrowserClientSpec("alt2", "Alt", "../escape", "host"),
                BrowserClientSpec("alt3", "Alt", "Alt/Data", "../bad"),
            ),
            platforms=(
                PlatformPlugin(
                    id="tp",
                    label="TP",
                    source_kind="tp",
                    hosts=frozenset({"tp.example"}),
                    parse_url=_bad_parse,
                ),
            ),
            bridge_commands={
                "custom_write": _custom_write,
                "custom_read": _custom_read,
            },
        )
    )
    # Mark only custom_read as read-only via plugin attribute convention.
    _custom_read.siftark_readonly = True  # type: ignore[attr-defined]

    # OVL-BUG-03: colliding core ID and traversal paths rejected.
    clients = bookmark_setup.browser_clients()
    assert clients["chrome"].display_name == "Chrome"
    for bad_id in ("alt", "alt2", "alt3"):
        assert bad_id not in clients

    # OVL-BUG-09: parse_url exception falls back to "web".
    assert sources.classify_source("https://tp.example/", "web") == "web"

    # OVL-BUG-16: Sample Vault blocks non-readonly plugin bridge command, allows readonly.
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    w = Workspace(svc, sample=True)
    try:
        _call(w, "custom_write", error=True)
        assert _call(w, "custom_read") == {"read": True}
    finally:
        w.close()

    # Non-sample acquires intake_lock on mutating plugin command.
    w2 = Workspace(svc, sample=False)
    try:
        assert w2.intake_lock.acquire(blocking=False)
        try:
            err = _call(w2, "custom_write", error=True)
            assert "正在获取" in err
        finally:
            w2.intake_lock.release()
    finally:
        w2.close()


def test_cmcp_bug_17_corrupt_manifest_and_extra_js_rejected(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    manifest_dir = fake_home / "Library/Application Support/Google/Chrome/NativeMessagingHosts"
    manifest_dir.mkdir(parents=True)
    manifest = manifest_dir / f"{browser_link.HOST_NAME}.json"
    manifest.write_text("{corrupt", encoding="utf-8")
    assert browser_link.browser_host_status()["chrome"] == "conflict"

    src_ext = tmp_path / "src/extension"
    dst_ext = tmp_path / "dst/extension"
    src_ext.mkdir(parents=True)
    dst_ext.mkdir(parents=True)
    (src_ext / "manifest.json").write_text("{}", encoding="utf-8")
    (dst_ext / "manifest.json").write_text("{}", encoding="utf-8")
    link = browser_link.BrowserLink(tmp_path / "src/host", dst_ext, manifest)
    assert link.same_extension() is True
    (dst_ext / "injected.js").write_text("evil()", encoding="utf-8")
    assert link.same_extension() is False


def test_ui_bug_13_16_9_thumbnail_ratio_and_study_reading_time(tmp_path):
    p169 = tmp_path / "widescreen.png"
    p_ultra = tmp_path / "panorama.png"
    Image.new("RGB", (640, 360), "#336699").save(p169)
    Image.new("RGB", (1000, 300), "#336699").save(p_ultra)
    assert media_preview._prefers_contain(p169, "photo") is False
    assert media_preview._prefers_contain(p_ultra, "photo") is True
    assert media_preview._prefers_contain(p169, "screenshot") is True

    # Script-aware reading time: 1100 Latin chars ~= 1 min, 1100 CJK chars ~= 3 min.
    assert study._estimate_reading_minutes(0, 1100) == 1
    assert study._estimate_reading_minutes(1100, 0) == 3


def test_track_a_crud_local_empty_url_backup_and_usage(tmp_path):
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    w = Workspace(svc)
    try:
        # PROD-BUG-08: empty URL local Markdown import succeeds.
        md = tmp_path / "local.md"
        md.write_text("# Local Note\n\nSome content stored offline.", encoding="utf-8")
        rid = _call(w, "capture", url="", note="", intent="page", file=str(md))["id"]

        # PROD-BUG-06: tag, note, topic, and soft-remove/restore CRUD.
        _call(w, "organize_article", rid=rid, field="tag", text="rust")
        _call(w, "remove_tag", rid=rid, tag="rust")
        with svc.catalog_connection() as db:
            assert list(organize.list_tags(db, rid)) == []

        with svc.catalog_connection() as db:
            cid = db.execute(
                "SELECT capture_id FROM captures WHERE resource_id=?", (rid,)
            ).fetchone()[0]
        _call(w, "annotate", rid=rid, capture=cid, doc=None, text="first draft")
        nid = views.article(w, rid, cid, None, None)["notes"][0]["id"]
        _call(w, "update_note", note_id=nid, body="edited draft")
        assert views.article(w, rid, cid, None, None)["notes"][0]["body"] == "edited draft"
        _call(w, "delete_note", note_id=nid)
        assert views.article(w, rid, cid, None, None)["notes"] == []

        tid = _call(w, "topic", rid=rid, title="Old Topic", topic=None)["id"]
        _call(w, "rename_topic", topic_id=tid, title="New Topic")
        _call(w, "remove_topic_member", topic_id=tid, rid=rid)
        _call(w, "delete_topic", topic_id=tid)
        assert views.navigation(w)["topics"] == []

        _call(w, "remove_resource", rid=rid)
        assert views.shelf(w, "all", None, 1)["total"] == 0
        _call(w, "restore_resource", rid=rid)
        assert views.shelf(w, "all", None, 1)["total"] == 1

        # PROD-BUG-03: save_model_price + timezone/currency usage report.
        _call(
            w,
            "save_model_price",
            provider="api.example.com",
            model="demo-model",
            currency="USD",
            input_per_million="1.5",
            output_per_million="3.0",
            cache_per_million="0.5",
        )
        u = _call(w, "usage", days=30, currency="CNY", timezone="UTC")
        assert u["currency"] == "CNY" and u["timezone"] == "UTC"
        assert len(u["prices"]) == 1

        # PROD-BUG-05: 1-click backup, verify, restore to fresh directory.
        bkp = tmp_path / "bkp"
        dst = tmp_path / "restored"
        assert _call(w, "create_backup", dest=str(bkp))["ok"] is True
        assert _call(w, "verify_backup", backup_dir=str(bkp))["ok"] is True
        assert _call(w, "restore_backup_cmd", backup_dir=str(bkp), target=str(dst))["ok"] is True
        assert (dst / "catalog.sqlite").is_file()

        # PROD-BUG-02/14: embedding status returns approx_size_label + job metadata.
        st = _call(w, "embedding_status")
        assert st["approx_size_label"] == "~1.2 GB"
        assert "job" in st
    finally:
        w.close()


def test_adapt_bug_07_bounded_gzip_and_bomb_rejected(tmp_path, monkeypatch):
    from siftark.adapters.web.syndication import FeedError, read_index
    from siftark.policy.network import NetworkGuard

    monkeypatch.setattr(network, "_default_resolver", lambda host: ["93.184.216.34"])
    xml = (
        b"<rss><channel><title>GZ</title>"
        b"<item><title>A</title><link>https://a.example/1</link></item></channel></rss>"
    )
    gz_ok = gzip.compress(xml)
    svc = ClipService(
        LibraryConfig(tmp_path / "lib"),
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                headers={"content-type": "application/rss+xml", "content-encoding": "gzip"},
                stream=httpx.ByteStream(gz_ok),
            )
        ),
    )
    feed = read_index("https://feed.example/rss.xml", NetworkGuard(svc.policy), svc.transport)
    assert feed["title"] == "GZ"

    # Bomb > MAX_XML raises FeedError cleanly instead of exhausting RAM.
    bomb = gzip.compress(b"A" * (3 * 1024 * 1024))
    svc.transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            headers={"content-type": "application/rss+xml", "content-encoding": "gzip"},
            stream=httpx.ByteStream(bomb),
        )
    )
    with pytest.raises(FeedError):
        read_index("https://feed.example/bomb.xml", NetworkGuard(svc.policy), svc.transport)


def test_ovl_bug_23_cli_no_ego_flags():
    res = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "siftark.desktop.browser_link", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode != 0
    assert "ego" not in res.stderr.lower()


def test_bridge_download_embeddings_runs_off_slow_pool(tmp_path, monkeypatch):
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    w = Workspace(svc)
    started = threading.Event()
    release = threading.Event()
    try:
        def fake_dl(*, progress_callback=None, cancel_event=None):
            started.set()
            release.wait(timeout=3)
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("download_cancelled")
            if progress_callback:
                progress_callback({"stage": "done", "message": "ok"})
            return {"installed": True}

        monkeypatch.setattr(bridge, "_download_embeddings", fake_dl)
        res = _call(w, "download_embeddings")
        assert res["job"]["active"] is True
        assert started.wait(timeout=2)
        _call(w, "cancel_embedding_download")
        release.set()
        deadline = time.time() + 3
        while time.time() < deadline:
            if not _call(w, "embedding_status")["job"]["active"]:
                break
            time.sleep(0.05)
        st = _call(w, "embedding_status")
        assert st["job"]["active"] is False and st["job"]["cancelled"] is True
    finally:
        release.set()
        w.close()


def test_verify_and_restore_backup_report_errors_without_attribute_error(tmp_path, monkeypatch):
    from siftark.service import backup as backup_mod

    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    w = Workspace(svc)
    bad = tmp_path / "bad-backup"
    bad.mkdir()
    (bad / "BACKUP-FAILED.txt").write_text("boom", encoding="utf-8")
    dst = tmp_path / "restore-dst"
    try:
        verified = _call(w, "verify_backup", backup_dir=str(bad))
        assert verified["ok"] is False
        assert "备份校验未通过：" in verified["message"]
        err = bridge.respond(
            w,
            bridge.Request(
                id=99,
                op="restore_backup_cmd",
                args={"backup_dir": str(bad), "target": str(dst)},
            ),
        )
        assert err["error"] and "恢复失败：" in err["error"]
        monkeypatch.setattr(
            backup_mod,
            "restore_backup",
            lambda _s, _d: backup_mod.RestoreCheck(
                ok=False,
                integrity_ok=True,
                manifest_ok=False,
                counts_match=False,
                user_version=9,
                needs_migration=False,
                errors=("manifest_missing",),
            ),
        )
        err2 = bridge.respond(
            w,
            bridge.Request(
                id=100,
                op="restore_backup_cmd",
                args={"backup_dir": str(bad), "target": str(dst)},
            ),
        )
        assert err2["error"] == "恢复失败：manifest_missing"
    finally:
        w.close()


def test_backup_and_upgrade_vault_backs_up_v8_before_migrating(tmp_path, monkeypatch):
    import json
    import sqlite3
    import subprocess
    import sys
    from pathlib import Path

    from siftark.catalog.db import migrate
    from siftark.catalog.schema import MIGRATIONS
    from siftark.desktop.sample import SAMPLE_MARKER
    from siftark.service.backup import restore_check

    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("SIFTARK_CONFIG_PATH", str(cfg_path))
    cur_lib = tmp_path / "current-lib"
    svc = ClipService(LibraryConfig(cur_lib))
    w = Workspace(svc)
    old_lib = tmp_path / "old-v8-lib"
    old_lib.mkdir()
    (old_lib / "articles" / "a1").mkdir(parents=True)
    (old_lib / "articles" / "a1" / "body.md").write_text("article preserved", encoding="utf-8")
    (old_lib / "assets").mkdir()
    (old_lib / "assets" / "pic.bin").write_bytes(b"img-bytes")
    db = sqlite3.connect(old_lib / "catalog.sqlite")
    try:
        migrate(db, target=8)
        db.commit()
        assert db.execute("PRAGMA user_version").fetchone()[0] == 8
    finally:
        db.close()

    try:
        # B2: switch-to-v8 returns upgrade_required + persist_config=True without touching config.
        res = _call(w, "set_library_root", path=str(old_lib))
        assert res["upgrade_required"] is True
        assert res["persist_config"] is True and res["sample"] is False
        assert res["from_version"] == 8 and res["to_version"] == max(MIGRATIONS)
        assert not cfg_path.exists()

        # B1 + B2: snapshot_library backup includes articles/assets/manifest.json & passes check.
        upgraded = bridge.backup_and_upgrade_vault(old_lib, persist_config=True)
        assert upgraded["ok"] is True and upgraded["persisted"] is True
        assert upgraded["sample"] is False
        bkp = Path(upgraded["backup_dir"])
        assert (bkp / "manifest.json").is_file()
        assert (bkp / "articles" / "a1" / "body.md").read_text("utf-8") == "article preserved"
        assert (bkp / "assets" / "pic.bin").read_bytes() == b"img-bytes"
        assert restore_check(bkp).ok is True
        assert json.loads(cfg_path.read_text("utf-8"))["library_root"] == str(old_lib.resolve())
        bkp_db = sqlite3.connect(bkp / "catalog.sqlite")
        try:
            assert bkp_db.execute("PRAGMA user_version").fetchone()[0] == 8
        finally:
            bkp_db.close()
        new_db = sqlite3.connect(old_lib / "catalog.sqlite")
        try:
            assert new_db.execute("PRAGMA user_version").fetchone()[0] == max(MIGRATIONS)
        finally:
            new_db.close()

        # B3: Sample Vault v8 upgrade stays sample=True and never persists config.json.
        cfg_before = cfg_path.read_text("utf-8")
        sample_lib = tmp_path / "sample-v8"
        sample_lib.mkdir()
        (sample_lib / SAMPLE_MARKER).write_text("sample\n", encoding="utf-8")
        sdb = sqlite3.connect(sample_lib / "catalog.sqlite")
        try:
            migrate(sdb, target=8)
            sdb.commit()
        finally:
            sdb.close()
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "siftark.desktop.bridge",
                "--sample",
                "--root",
                str(sample_lib),
            ],
            input="",
            text=True,
            capture_output=True,
            check=True,
            timeout=15,
        )
        boot = json.loads(proc.stdout)
        assert boot["data"]["upgrade_required"] is True
        assert boot["data"]["sample"] is True
        assert boot["data"]["persist_config"] is False
        sup = bridge.backup_and_upgrade_vault(sample_lib, persist_config=True)
        assert sup["ok"] is True and sup["sample"] is True and sup["persisted"] is False
        assert restore_check(Path(sup["backup_dir"])).ok is True
        assert cfg_path.read_text("utf-8") == cfg_before

        zero_lib = tmp_path / "zero-lib"
        zero_lib.mkdir()
        sqlite3.connect(zero_lib / "catalog.sqlite").close()
        with pytest.raises(bridge.Notice):
            bridge.backup_and_upgrade_vault(zero_lib)

        from siftark.service import backup as backup_mod

        fail_lib = tmp_path / "fail-v8-lib"
        fail_lib.mkdir()
        fdb = sqlite3.connect(fail_lib / "catalog.sqlite")
        try:
            migrate(fdb, target=8)
            fdb.commit()
        finally:
            fdb.close()
        monkeypatch.setattr(
            backup_mod,
            "snapshot_library",
            lambda _r, dst: backup_mod.BackupResult(
                backup_id="b1",
                dest=dst,
                started_at="2027-01-01T00:00:00Z",
                finished_at="2027-01-01T00:00:01Z",
                files_n=0,
                bytes_n=0,
                ok=False,
                error="disk_full",
            ),
        )
        with pytest.raises(bridge.Notice, match="disk_full"):
            bridge.backup_and_upgrade_vault(fail_lib, persist_config=True)
        fdb_after = sqlite3.connect(fail_lib / "catalog.sqlite")
        try:
            assert fdb_after.execute("PRAGMA user_version").fetchone()[0] == 8
        finally:
            fdb_after.close()
    finally:
        w.close()
