"""Idempotent Schema-v9-safe performance indexes gated by ``catalog_meta``.

SQLite ``PRAGMA user_version`` stays frozen at v9 so vaults and backups remain
100% backward-compatible with v0.1.0/v0.1.1 binaries. All indexes are created
with ``CREATE INDEX IF NOT EXISTS`` and recorded under
``catalog_meta['perf_indexes_v9']`` so subsequent boots perform a single O(1)
read with zero write transactions.
"""

from __future__ import annotations

import sqlite3

__all__ = [
    "PERF_INDEXES_META_KEY",
    "PERF_INDEXES_VERSION",
    "PERF_INDEX_DDL",
    "PERF_INDEX_NAMES",
    "ensure_perf_indexes",
]

PERF_INDEXES_META_KEY = "perf_indexes_v9"
PERF_INDEXES_VERSION = "1"

PERF_INDEX_DDL: tuple[tuple[str, str], ...] = (
    (
        "idx_jobs_capture_kind",
        "CREATE INDEX IF NOT EXISTS idx_jobs_capture_kind "
        "ON jobs(capture_id, kind, created_at DESC, job_id DESC)",
    ),
    (
        "idx_jobs_idempotency",
        "CREATE INDEX IF NOT EXISTS idx_jobs_idempotency "
        "ON jobs(idempotency_key, created_at DESC, job_id DESC) "
        "WHERE idempotency_key IS NOT NULL",
    ),
    (
        "idx_jobs_kind_state_created",
        "CREATE INDEX IF NOT EXISTS idx_jobs_kind_state_created "
        "ON jobs(kind, state, created_at, job_id)",
    ),
    (
        "idx_topic_members_resource",
        "CREATE INDEX IF NOT EXISTS idx_topic_members_resource "
        "ON topic_members(resource_id, topic_id)",
    ),
    (
        "idx_user_notes_tag_body",
        "CREATE INDEX IF NOT EXISTS idx_user_notes_tag_body "
        "ON user_notes(body, resource_id) WHERE kind='tag'",
    ),
    (
        "idx_derived_sets_active_kind",
        "CREATE INDEX IF NOT EXISTS idx_derived_sets_active_kind "
        "ON derived_sets(kind, derivation_id) WHERE is_current=1",
    ),
    (
        "idx_artifacts_capture_path",
        "CREATE INDEX IF NOT EXISTS idx_artifacts_capture_path "
        "ON artifacts(capture_id, path)",
    ),
)

PERF_INDEX_NAMES: frozenset[str] = frozenset(name for name, _ in PERF_INDEX_DDL)

_META_READ_SQL = "SELECT value FROM catalog_meta WHERE key = ?"
_META_WRITE_SQL = (
    "INSERT INTO catalog_meta (key, value) VALUES (?, ?) "
    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
)


def _is_readonly_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "readonly" in msg or "read-only" in msg


def ensure_perf_indexes(conn: sqlite3.Connection) -> bool:
    """Create the 7 idempotent v9 performance indexes once on writable catalogs.

    Returns ``True`` if indexes were ensured/marked in this call, ``False`` if
    already applied, schema is pre-v5, or the connection is read-only. Never
    modifies ``PRAGMA user_version``.
    """
    if getattr(conn, "_siftark_persistent_ro", False):
        return False
    try:
        query_only = conn.execute("PRAGMA query_only").fetchone()
        if query_only is not None and int(query_only[0]) != 0:
            return False
        user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if user_version < 5:
            return False
        row = conn.execute(_META_READ_SQL, (PERF_INDEXES_META_KEY,)).fetchone()
    except sqlite3.OperationalError:
        return False
    if row is not None and str(row[0]) == PERF_INDEXES_VERSION:
        return False

    owns_tx = not conn.in_transaction
    if owns_tx:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if _is_readonly_error(exc):
                return False
            raise
    try:
        locked_row = conn.execute(_META_READ_SQL, (PERF_INDEXES_META_KEY,)).fetchone()
        if locked_row is not None and str(locked_row[0]) == PERF_INDEXES_VERSION:
            if owns_tx:
                conn.rollback()
            return False
        for _name, ddl in PERF_INDEX_DDL:
            conn.execute(ddl)
        conn.execute(_META_WRITE_SQL, (PERF_INDEXES_META_KEY, PERF_INDEXES_VERSION))
        if owns_tx:
            conn.commit()
        return True
    except sqlite3.OperationalError as exc:
        if owns_tx and conn.in_transaction:
            conn.rollback()
        if _is_readonly_error(exc):
            return False
        raise
    except BaseException:
        if owns_tx and conn.in_transaction:
            conn.rollback()
        raise
