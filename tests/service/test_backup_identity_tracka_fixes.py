"""Regression tests for backup integrity, symlinks, OPML, identity, plugins, and Track A."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from siftark import plugins
from siftark.drill import backup as drill_backup
from siftark.identity import parse as parse_identity
from siftark.service import ClipService, LibraryConfig, backup, read_api, subscriptions
from siftark.service.browser_records import canonicalize_clip_url
from siftark.service.capture_journal import recover_all_pending_journals
from siftark.service.notes import attach_note, delete_note, update_note


def _seed_vault(root: Path) -> tuple[str, str]:
    svc = ClipService(LibraryConfig(root))
    src = root.parent / "sample.md"
    src.write_text("# Hello\n\nBody content for backup.", encoding="utf-8")
    res = svc.import_manual_file(src, "https://example.com/bkp-item")
    with svc.catalog_connection() as conn:
        cid = conn.execute(
            "SELECT capture_id FROM jobs WHERE job_id=?", (res.job_id,)
        ).fetchone()[0]
    return res.resource_id, cid


def test_backup_rejects_nested_dest_symlinks_corrupt_artifact_and_cleans_restore(
    tmp_path: Path,
) -> None:
    root = tmp_path / "vault"
    rid, cid = _seed_vault(root)

    # CORE-BUG-07: dest inside root rejected
    with pytest.raises(ValueError, match="不能位于库根内"):
        backup.snapshot_library(root, root / "objects" / "nested_bkp")

    # CORE-BUG-08: drill backup rejects symlink
    leak = tmp_path / "secret.txt"
    leak.write_text("TOP_SECRET", encoding="utf-8")
    sym = root / "objects" / "leak.txt"
    sym.symlink_to(leak)
    with pytest.raises(ValueError, match="符号链接"):
        drill_backup.backup_library(root, tmp_path / "drill_bkp")
    # CORE-BUG-09: snapshot_library also rejects symlink
    res_sym = backup.snapshot_library(root, tmp_path / "snap_sym")
    assert res_sym.ok is False
    sym.unlink()

    # CDX-BUG-02: truncated artifact fails snapshot_library
    md_path = root / "objects" / rid / "captures" / cid / "source-text.md"
    orig_bytes = md_path.read_bytes()
    md_path.write_bytes(b"TRUNCATED!")
    bad_snap = backup.snapshot_library(root, tmp_path / "snap_corrupt")
    assert bad_snap.ok is False
    md_path.write_bytes(orig_bytes)

    # Valid snapshot succeeds
    good_dest = tmp_path / f"{backup.BACKUP_DIR_PREFIX}good"
    ok_snap = backup.snapshot_library(root, good_dest)
    assert ok_snap.ok is True
    assert backup.restore_check(good_dest).ok is True

    # CDX-BUG-17: second snapshot to existing dest raises without writing BACKUP-FAILED.txt
    with pytest.raises(ValueError, match="已存在"):
        backup.snapshot_library(root, good_dest)
    assert not (good_dest / backup.FAILURE_MARKER_NAME).exists()

    # CORE-BUG-15: BACKUP-FAILED.txt makes restore_check fail
    (good_dest / backup.FAILURE_MARKER_NAME).write_text("failed", encoding="utf-8")
    assert backup.restore_check(good_dest).ok is False
    (good_dest / backup.FAILURE_MARKER_NAME).unlink()

    # CORE-BUG-09: corrupt restore_backup cleans up target dir
    restore_target = tmp_path / "restored_corrupt"
    (good_dest / "catalog.sqlite").write_bytes(b"not sqlite")
    check = backup.restore_backup(good_dest, restore_target)
    assert check.ok is False
    assert not restore_target.exists()


def test_opml_whitespace_and_case_insensitive_xmlurl(tmp_path: Path) -> None:
    root = tmp_path / "opml_vault"
    root.mkdir()
    opml = root / subscriptions.FILENAME
    opml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<opml version="2.0"><head><title>Custom Title</title></head>'
        '<body><outline text="Feed" type="rss" XMLURL="https://example.org/rss.xml"/>'
        "</body></opml>\n",
        encoding="utf-8",
    )
    items = subscriptions.read_sources(root)
    assert items == [{"title": "Feed", "url": "https://example.org/rss.xml"}]
    assert subscriptions.FILENAME == "siftark-subscriptions.opml"
    assert not hasattr(subscriptions, "LEGACY_FILENAME")


def test_latest_backup_status_same_second_tie_break(tmp_path: Path) -> None:
    base = tmp_path / "bkps"
    base.mkdir()
    pairs = (
        ("bkp-z-older", "01AAAAAAAAAAAAAAAAAAAAAAAA"),
        ("bkp-a-newer", "01BBBBBBBBBBBBBBBBBBBBBBBB"),
    )
    for name, bid in pairs:
        d = base / name
        d.mkdir()
        (d / "catalog.sqlite").write_bytes(b"x")
        (d / "manifest.json").write_text(
            json.dumps(
                {
                    "backup_id": bid,
                    "created_at": "2027-01-01T00:00:00Z",
                    "files": {"catalog.sqlite": {"sha256": "0" * 64, "bytes": 1}},
                }
            ),
            encoding="utf-8",
        )
    status = backup.latest_backup_status(base)
    assert status["latest"]["backup_id"] == "01BBBBBBBBBBBBBBBBBBBBBBBB"


def test_identity_youtube_x_and_web_tracking() -> None:
    v_watch = parse_identity("https://www.youtube.com/watch?v=dQw4w9WgXcQ").identity
    v_embed = parse_identity("https://www.youtube.com/embed/dQw4w9WgXcQ").identity
    v_live = parse_identity("https://www.youtube.com/live/dQw4w9WgXcQ").identity
    assert v_watch.dedup_key() == v_embed.dedup_key() == v_live.dedup_key()

    x1 = parse_identity("https://x.com/Alice/status/123456789/photo/1").identity
    x2 = parse_identity("https://twitter.com/alice/status/123456789").identity
    x_i = parse_identity("https://x.com/i/web/status/123456789").identity
    assert x1.dedup_key() == x2.dedup_key()
    assert x_i.native_id == "https://x.com/i/status/123456789"

    w1 = parse_identity("https://example.com/post?fbclid=111&gclid=222&id=1").identity
    w2 = parse_identity("https://example.com/post?id=1").identity
    assert w1.dedup_key() == w2.dedup_key()


def test_manual_empty_url_note_crud_and_read_api_privacy_visibility(tmp_path: Path) -> None:
    svc = ClipService(LibraryConfig(tmp_path / "lib"))
    src = tmp_path / "empty_url.md"
    src.write_text("# Local Note\n\nLocal body.", encoding="utf-8")
    res = svc.import_manual_file(src, "", note="Private Secret Note")
    with svc.catalog_connection() as conn:
        sub_url = conn.execute(
            "SELECT submitted_url FROM captures WHERE resource_id=?", (res.resource_id,)
        ).fetchone()[0]
        assert sub_url.startswith("local-file:")

        # PROD-BUG-06: note update & delete
        nr = attach_note(conn, res.resource_id, "draft note", source="manual")
        assert nr is not None
        assert update_note(conn, nr.note_id, "edited note") is True
        assert delete_note(conn, nr.note_id) is True
        conn.commit()

        # CORE-BUG-23: get_resource_details uses SOURCE_TITLE_SQL
        r2_id = "legacy-manual-rid"
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES (?, 'web', 'https://example.com/leg', NULL, 'article', 'Secret Manual Note')",
            (r2_id,),
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, dir) "
            "VALUES ('cleg', ?, 'https://example.com/leg', '2026-10-01T00:00:00Z', "
            "'authenticated', 'ego_browser', 'manual', 'full_text', '')",
            (r2_id,),
        )
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status) "
            "VALUES ('nleg', ?, 'note', 'Secret Manual Note', 'user', 'active')",
            (r2_id,),
        )
        conn.commit()
        det = read_api.get_resource_details(conn, r2_id, library_root=tmp_path / "lib")
        assert det.resource.title is None


def test_plugin_isolation_pending_dirs_and_warnings(tmp_path: Path, caplog) -> None:
    plugins.reset_plugins()
    try:
        def _boom(_url: str) -> str | None:
            raise RuntimeError("plugin broke")

        p1 = plugins.Plugin(
            name="p1",
            platforms=(
                plugins.PlatformPlugin(
                    id="dup_plat",
                    label="P1",
                    source_kind="dup_plat",
                    canonicalize_clip_url=_boom,
                ),
            ),
            pending_dirs=("cache/custom-pending",),
        )
        p2 = plugins.Plugin(
            name="p2",
            platforms=(
                plugins.PlatformPlugin(
                    id="dup_plat",
                    label="P2",
                    source_kind="dup_plat",
                ),
            ),
        )
        plugins.register_plugin(p1)
        plugins.register_plugin(p2)
        assert "Duplicate Siftark platform plugin id" in caplog.text
        assert canonicalize_clip_url("https://example.com/x") == "https://example.com/x"

        # CDX-BUG-20: plugin pending_dirs recovered
        root = tmp_path / "lib"
        svc = ClipService(LibraryConfig(root))
        pdir = root / "cache" / "custom-pending"
        pdir.mkdir(parents=True)
        jfile = pdir / "01BBBBBBBBBBBBBBBBBBBBBBBB.json"
        jfile.write_text(
            json.dumps(
                {
                    "resource_id": "01AAAAAAAAAAAAAAAAAAAAAAAA",
                    "capture_id": "01BBBBBBBBBBBBBBBBBBBBBBBB",
                    "previous": None,
                    "created_resource": True,
                    "manifest": None,
                }
            ),
            encoding="utf-8",
        )
        with svc.catalog_connection() as conn:
            recover_all_pending_journals(conn, root)
        assert not jfile.exists()
    finally:
        plugins.reset_plugins()


def test_v010_eight_table_backup_restores_and_strictly_checks_counts(tmp_path: Path) -> None:
    """Codex #2: v0.1.0 8-table manifest_version=1 backups pass check & restore."""
    from siftark.catalog import connect as catalog_connect
    from siftark.catalog import migrate

    root = tmp_path / "v8lib"
    root.mkdir()
    conn = catalog_connect(root / "catalog.sqlite")
    try:
        migrate(conn, 8)
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES ('res_v8', 'web', 'https://example.com/v8', NULL, 'article', 'Old Article')"
        )
        conn.commit()
    finally:
        conn.close()

    dest = tmp_path / f"{backup.BACKUP_DIR_PREFIX}v8"
    snap = backup.snapshot_library(root, dest)
    assert snap.ok, snap.error

    # Full 23-table manifest catches drift in newer tables (e.g. topics).
    manifest_path = dest / backup.MANIFEST_NAME
    full_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    bad_full = json.loads(json.dumps(full_manifest))
    bad_full["counts"]["topics"] = 99
    manifest_path.write_text(json.dumps(bad_full), encoding="utf-8")
    assert backup.restore_check(dest).counts_match is False

    # Trim counts to the exact v0.1.0 8-table schema set.
    legacy_tables = (
        "resources",
        "captures",
        "artifacts",
        "documents",
        "user_notes",
        "resource_user_state",
        "capture_progress",
        "link_checks",
    )
    legacy_manifest = dict(full_manifest)
    legacy_manifest["manifest_version"] = 1
    legacy_manifest["counts"] = {k: full_manifest["counts"][k] for k in legacy_tables}
    manifest_path.write_text(json.dumps(legacy_manifest), encoding="utf-8")

    check = backup.restore_check(dest)
    assert check.ok is True, check.errors
    assert check.counts_match is True
    assert check.user_version == 8
    assert check.needs_migration is True

    target = tmp_path / "restored-v8"
    restored = backup.restore_backup(dest, target)
    assert restored.ok is True, restored.errors
    assert (target / "catalog.sqlite").is_file()

    # Removing a table from the 8-table set must still fail counts_match.
    partial_manifest = json.loads(json.dumps(legacy_manifest))
    del partial_manifest["counts"]["resources"]
    manifest_path.write_text(json.dumps(partial_manifest), encoding="utf-8")
    assert backup.restore_check(dest).counts_match is False


def test_recover_pending_browser_x_prescans_plugin_dir_and_holds_publish_lock(
    tmp_path: Path,
) -> None:
    """Codex #3 + Overlay B1: plugin-only journal is recovered and lock serializes."""
    import threading

    from siftark.service.capture_journal import capture_publish_lock

    plugins.reset_plugins()
    try:
        plugins.register_plugin(
            plugins.Plugin(name="ext-b1", pending_dirs=("cache/ext-b1-pending",))
        )
        root = tmp_path / "lib"
        svc = ClipService(LibraryConfig(root))
        pdir = root / "cache" / "ext-b1-pending"
        pdir.mkdir(parents=True)
        rid = "01AAAAAAAAAAAAAAAAAAAAAAAA"
        cid = "01CCCCCCCCCCCCCCCCCCCCCCCC"
        cap_dir = root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True)
        jfile = pdir / f"{cid}.json"
        jfile.write_text(
            json.dumps(
                {
                    "resource_id": rid,
                    "capture_id": cid,
                    "previous": None,
                    "created_resource": True,
                    "manifest": None,
                }
            ),
            encoding="utf-8",
        )

        # Hold lock in another thread: strict recovery must fail closed on timeout,
        # and after release must recover the plugin-only journal + capture dir.
        ready = threading.Event()
        release = threading.Event()

        def _holder() -> None:
            with capture_publish_lock(root, timeout=5.0):
                ready.set()
                release.wait(timeout=5.0)

        t = threading.Thread(target=_holder)
        t.start()
        assert ready.wait(timeout=2.0)
        try:
            with (
                pytest.raises(backup.BackupWindowTimeout),
                capture_publish_lock(root, timeout=0.15),
            ):
                pass
        finally:
            release.set()
            t.join(timeout=2.0)

        svc.recover_pending_browser_x(lock=True, strict=True)
        assert not jfile.exists()
        assert not cap_dir.exists()
    finally:
        plugins.reset_plugins()


def test_import_manual_file_manifest_oserror_rolls_back_db_and_preserves_manifest(
    tmp_path: Path, monkeypatch
) -> None:
    """Codex #4: OSError during write_manifest leaves zero committed DB rows."""
    from siftark.objects.writer import CaptureWriter
    from siftark.service.capture_journal import ARTICLE_PUBLISH_PENDING_DIR

    root = tmp_path / "lib"
    svc = ClipService(LibraryConfig(root))
    v1 = tmp_path / "v1.md"
    v1.write_text("# V1\n\nFirst version.", encoding="utf-8")
    first = svc.import_manual_file(v1, "https://example.com/atomic-import")
    manifest_path = root / "objects" / first.resource_id / "manifest.json"
    v1_manifest_bytes = manifest_path.read_bytes()
    v1_cid = json.loads(v1_manifest_bytes)["capture_id"]

    v2 = tmp_path / "v2.md"
    v2.write_text("# V2\n\nSecond version.", encoding="utf-8")

    def _disk_full(_self, _manifest) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(CaptureWriter, "write_manifest", _disk_full)
    with pytest.raises(OSError, match="No space left on device"):
        svc.import_manual_file(v2, "https://example.com/atomic-import")

    with svc.catalog_connection() as conn:
        caps = conn.execute(
            "SELECT capture_id FROM captures WHERE resource_id=?", (first.resource_id,)
        ).fetchall()
        assert [row["capture_id"] for row in caps] == [v1_cid]
        latest_job = conn.execute(
            "SELECT state, capture_id FROM jobs WHERE resource_id=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (first.resource_id,),
        ).fetchone()
        assert latest_job["state"] == "cancelled"
        assert latest_job["capture_id"] is None
    assert manifest_path.read_bytes() == v1_manifest_bytes
    caps_dir = root / "objects" / first.resource_id / "captures"
    assert [p.name for p in caps_dir.iterdir()] == [v1_cid]
    pending_dir = root / ARTICLE_PUBLISH_PENDING_DIR
    assert not pending_dir.exists() or list(pending_dir.glob("*.json")) == []
