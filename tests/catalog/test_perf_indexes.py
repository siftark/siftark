"""Tests for idempotent Schema-v9 performance indexes (catalog/indexes.py)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from siftark.catalog import connect, current_version, init_db, migrate
from siftark.catalog.indexes import (
    PERF_INDEX_NAMES,
    PERF_INDEXES_META_KEY,
    PERF_INDEXES_VERSION,
    ensure_perf_indexes,
)
from siftark.catalog.schema import MIGRATIONS
from siftark.service import ClipService, LibraryConfig, init_library


def _index_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }


def test_ensure_perf_indexes_preserves_v9_and_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "catalog.sqlite"
    conn = init_db(db_path)
    try:
        assert current_version(conn) == 9 == max(MIGRATIONS)
        assert ensure_perf_indexes(conn) is True
        assert current_version(conn) == 9
        assert _index_names(conn) >= PERF_INDEX_NAMES

        meta = conn.execute(
            "SELECT value FROM catalog_meta WHERE key = ?",
            (PERF_INDEXES_META_KEY,),
        ).fetchone()
        assert meta is not None and meta[0] == PERF_INDEXES_VERSION

        # Second call is a pure O(1) read no-op with zero writes.
        before_changes = conn.total_changes
        assert ensure_perf_indexes(conn) is False
        assert conn.total_changes == before_changes
    finally:
        conn.close()


def test_ensure_perf_indexes_skips_readonly_and_prev5_cleanly(tmp_path: Path) -> None:
    db_path = tmp_path / "ro.sqlite"
    init_db(db_path).close()

    ro_uri = db_path.resolve().as_uri() + "?mode=ro"
    ro_conn = sqlite3.connect(ro_uri, uri=True)
    try:
        assert ensure_perf_indexes(ro_conn) is False
        assert not (PERF_INDEX_NAMES & _index_names(ro_conn))
    finally:
        ro_conn.close()

    qo_conn = connect(db_path)
    try:
        qo_conn.execute("PRAGMA query_only=ON")
        assert ensure_perf_indexes(qo_conn) is False
    finally:
        qo_conn.close()

    v4_path = tmp_path / "v4.sqlite"
    v4_conn = connect(v4_path)
    try:
        migrate(v4_conn, target=4)
        assert ensure_perf_indexes(v4_conn) is False
    finally:
        v4_conn.close()


def test_init_library_and_clip_service_wire_perf_indexes_and_explain_plans(tmp_path: Path) -> None:
    cfg = LibraryConfig(library_root=tmp_path / "lib")
    init_library(cfg)

    conn = connect(cfg.catalog_path)
    try:
        assert current_version(conn) == 9
        assert _index_names(conn) >= PERF_INDEX_NAMES

        queries = [
            (
                "idx_jobs_capture_kind",
                "SELECT job_id FROM jobs WHERE capture_id='c1' AND kind='capture' "
                "ORDER BY created_at DESC, job_id DESC LIMIT 1",
            ),
            (
                "idx_jobs_idempotency",
                "SELECT job_id FROM jobs WHERE idempotency_key='k1' "
                "ORDER BY created_at DESC, job_id DESC LIMIT 1",
            ),
            (
                "idx_jobs_kind_state_created",
                "SELECT job_id FROM jobs WHERE kind='asr' AND state='queued' "
                "ORDER BY created_at, job_id LIMIT 1",
            ),
            (
                "idx_topic_members_resource",
                "SELECT topic_id FROM topic_members WHERE resource_id='r1'",
            ),
            (
                "idx_user_notes_tag_body",
                "SELECT resource_id FROM user_notes WHERE kind='tag' AND body='python'",
            ),
            (
                "idx_derived_sets_active_kind",
                "SELECT derivation_id FROM derived_sets WHERE is_current=1 AND kind='extraction'",
            ),
            (
                "idx_artifacts_capture_path",
                "SELECT kind FROM artifacts WHERE capture_id='c1' AND path='captures/c1/a.png'",
            ),
        ]
        for idx_name, sql in queries:
            plan = " | ".join(
                str(row[3]) for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
            )
            assert idx_name in plan, f"Expected {idx_name} in plan: {plan}"
    finally:
        conn.close()

    # ClipService also ensures indexes on an existing v9 catalog created via init_db().
    cfg2 = LibraryConfig(library_root=tmp_path / "lib2")
    cfg2.library_root.mkdir(parents=True)
    init_db(cfg2.catalog_path).close()
    svc = ClipService(cfg2)
    with svc.catalog_connection() as conn2:
        assert current_version(conn2) == 9
        assert _index_names(conn2) >= PERF_INDEX_NAMES
