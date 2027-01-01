"""Regression tests for Schema v9, WAL concurrency, migration locking, and approval backfill."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from siftark.catalog import connect, current_version, init_db, migrate
from siftark.catalog.schema import MIGRATIONS
from siftark.service import ClipService, LibraryConfig, notes, organize
from siftark.service.backup import WriteCoordinator
from siftark.service.reading_index import ReadingIndex

LATEST = max(MIGRATIONS)


def test_v9_partial_unique_index_and_existing_dups_skip(tmp_path: Path) -> None:
    db_path = tmp_path / "clean.sqlite"
    conn = init_db(db_path)
    try:
        assert current_version(conn) == LATEST
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://dup.example/1', NULL, 'article')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
                "VALUES ('r2', 'web', 'https://dup.example/1', NULL, 'article')"
            )
    finally:
        conn.close()

    dirty_path = tmp_path / "dirty.sqlite"
    dconn = connect(dirty_path)
    try:
        migrate(dconn, target=8)
        dconn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://dup.example/1', NULL, 'article')"
        )
        dconn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r2', 'web', 'https://dup.example/1', NULL, 'article')"
        )
        dconn.commit()
        assert migrate(dconn) == LATEST
        names = {
            row[0] for row in dconn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert "idx_resources_unique_null_part" not in names
    finally:
        dconn.close()


def test_v9_creates_six_hot_indexes(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "idx.sqlite")
    try:
        names = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {
            "idx_documents_capture_ord",
            "idx_captures_resource_captured",
            "idx_artifacts_capture_kind",
            "idx_user_notes_resource_kind",
            "idx_jobs_resource_kind",
            "idx_relations_dst",
        } <= names
    finally:
        conn.close()


def test_v9_backfills_legacy_approval_capture_id(tmp_path: Path) -> None:
    db_path = tmp_path / "approvals.sqlite"
    conn = connect(db_path)
    try:
        migrate(conn, target=8)
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'youtube', 'vid1', NULL, 'video')"
        )
        conn.execute(
            "INSERT INTO approval_requests "
            "(request_id, resource_id, scopes, requested_by, status, note, capture_id) "
            "VALUES ('req1', 'r1', '[\"asr\"]', 'mcp', 'approved', 'old [capture:CLEG2]', NULL)"
        )
        conn.commit()
        migrate(conn)
        cid = conn.execute(
            "SELECT capture_id FROM approval_requests WHERE request_id='req1'"
        ).fetchone()[0]
        assert cid == "CLEG2"
    finally:
        conn.close()


def test_wal_and_busy_timeout_and_reading_index_timeout(tmp_path: Path, monkeypatch) -> None:
    mem = connect(":memory:")
    try:
        assert mem.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        mem.close()

    db_path = tmp_path / "wal.sqlite"
    conn = init_db(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    finally:
        conn.close()

    seen: dict[str, object] = {}
    real_connect = sqlite3.connect

    def _spy(target, *args, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr("siftark.service.reading_index.sqlite3.connect", _spy)
    ri = ReadingIndex(db_path, WriteCoordinator())
    try:
        with ri.snapshot():
            pass
    finally:
        ri.close()
    assert seen["timeout"] == 30.0


def test_v5_migration_rejects_conflicting_preexisting_table(tmp_path: Path) -> None:
    db_path = tmp_path / "conflict.sqlite"
    conn = connect(db_path)
    try:
        migrate(conn, target=4)
        conn.execute("CREATE TABLE topics (oops TEXT)")
        conn.commit()
        with pytest.raises(RuntimeError, match="topics"):
            migrate(conn)
        assert current_version(conn) == 4
    finally:
        conn.close()


def test_concurrent_migrate_v7_to_latest_and_concurrent_writers(tmp_path: Path) -> None:
    db_path = tmp_path / "race.sqlite"
    conn = connect(db_path)
    migrate(conn, target=7)
    conn.close()

    errors: list[Exception] = []

    def _mig():
        c = connect(db_path)
        try:
            migrate(c)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=_mig) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors

    cfg = LibraryConfig(tmp_path / "lib")
    svc = ClipService(cfg)
    with svc.catalog_connection() as c:
        c.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
            "VALUES ('r1', 'web', 'https://example.com/1', NULL, 'article')"
        )
        c.commit()

    def _tag(i: int):
        try:
            with svc.catalog_connection() as c:
                organize.add_tag(c, "r1", f"tag-{i}")
                notes.persist_capture_note(c, "r1", f"note-{i}")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    writers = [threading.Thread(target=_tag, args=(i,)) for i in range(6)]
    for w in writers:
        w.start()
    for w in writers:
        w.join()
    assert not errors
