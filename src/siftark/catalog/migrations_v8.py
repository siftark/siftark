"""Schema v8: durable action requests, events, and capture-scoped grants.

Adds three tables without modifying any v1–v7 table:

- ``action_requests``: persistent proposals/executions with partial unique index
  preventing duplicate active actions on the same (action_kind, resource_id, capture_id).
- ``action_events``: redacted audit/progress timeline for each action.
- ``action_grants``: exact capture-scoped single-action or auto-policy authorizations.
"""

from __future__ import annotations

import sqlite3


def apply_v8(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE action_requests (
        action_id TEXT PRIMARY KEY,
        action_kind TEXT NOT NULL,
        resource_id TEXT REFERENCES resources(resource_id),
        capture_id TEXT REFERENCES captures(capture_id),
        source_job_id TEXT REFERENCES jobs(job_id),
        execution_job_id TEXT REFERENCES jobs(job_id),
        session_id TEXT,
        run_id TEXT,
        caller TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN (
            'pending_confirmation','confirmed','queued','running',
            'completed','partial','failed','denied','cancelled',
            'expired','revoked','stale'
        )),
        idempotency_key TEXT UNIQUE,
        params_json TEXT NOT NULL DEFAULT '{}',
        summary_text TEXT NOT NULL DEFAULT '',
        error_category TEXT,
        expires_at TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )""")
    conn.execute(
        "CREATE UNIQUE INDEX idx_action_requests_active_target "
        "ON action_requests(action_kind, resource_id, capture_id) "
        "WHERE state IN ('pending_confirmation','confirmed','queued','running') "
        "AND resource_id IS NOT NULL AND capture_id IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX idx_action_requests_session ON action_requests(session_id, created_at)"
    )
    conn.execute(
        "CREATE INDEX idx_action_requests_target "
        "ON action_requests(resource_id, capture_id, created_at)"
    )
    conn.execute("CREATE INDEX idx_action_requests_state ON action_requests(state, created_at)")

    conn.execute("""CREATE TABLE action_events (
        event_id TEXT PRIMARY KEY,
        action_id TEXT NOT NULL REFERENCES action_requests(action_id),
        event_type TEXT NOT NULL,
        actor TEXT NOT NULL,
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )""")
    conn.execute("CREATE INDEX idx_action_events_action ON action_events(action_id, created_at)")

    conn.execute("""CREATE TABLE action_grants (
        grant_id TEXT PRIMARY KEY,
        action_id TEXT REFERENCES action_requests(action_id),
        grant_type TEXT NOT NULL CHECK(grant_type IN ('single_action','auto_policy')),
        action_kind TEXT NOT NULL,
        resource_id TEXT NOT NULL REFERENCES resources(resource_id),
        capture_id TEXT NOT NULL REFERENCES captures(capture_id),
        source_job_id TEXT REFERENCES jobs(job_id),
        destination_mode TEXT NOT NULL CHECK(destination_mode IN ('local_only','cloud_explicit')),
        endpoint_fingerprint TEXT NOT NULL,
        keep_audio INTEGER NOT NULL DEFAULT 0 CHECK(keep_audio IN (0, 1)),
        allow_audio_fetch INTEGER NOT NULL DEFAULT 0 CHECK(allow_audio_fetch IN (0, 1)),
        policy_revision TEXT NOT NULL,
        decided_by TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('active','consumed','revoked','expired','superseded')),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        consumed_at TEXT,
        revoked_at TEXT
    )""")
    conn.execute(
        "CREATE INDEX idx_action_grants_target ON action_grants(resource_id, capture_id, state)"
    )
    conn.execute("CREATE INDEX idx_action_grants_action ON action_grants(action_id)")

    cols = {row[1] for row in conn.execute("PRAGMA table_info(approval_requests)").fetchall()}
    if "capture_id" not in cols:
        conn.execute("ALTER TABLE approval_requests ADD COLUMN capture_id TEXT")
