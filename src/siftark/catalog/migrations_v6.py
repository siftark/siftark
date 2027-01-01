"""R05-T03: append-only chat and durable Agent runs; old tables are untouched."""

from __future__ import annotations

import sqlite3


def apply_v6(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE agent_sessions (
        session_id TEXT PRIMARY KEY, title TEXT NOT NULL,
        scope_json TEXT NOT NULL, scope_label TEXT NOT NULL,
        history_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE agent_runs (
        run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_sessions(session_id),
        request_id TEXT NOT NULL UNIQUE, question TEXT NOT NULL,
        web_research INTEGER NOT NULL, owner TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN
            ('queued','running','completed','failed','cancelled','interrupted')),
        label TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
        events_json TEXT NOT NULL DEFAULT '[]', error_category TEXT,
        model_calls INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT
    )""")
    conn.execute("""CREATE UNIQUE INDEX idx_agent_one_active ON agent_runs(session_id)
        WHERE state IN ('queued','running')""")
    conn.execute("""CREATE INDEX idx_agent_runs_recent
        ON agent_runs(session_id, created_at DESC)""")
    conn.execute("""CREATE TABLE agent_messages (
        message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_sessions(session_id),
        run_id TEXT NOT NULL REFERENCES agent_runs(run_id),
        role TEXT NOT NULL CHECK(role IN ('user','assistant')),
        text TEXT NOT NULL, sources_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL, UNIQUE(run_id, role)
    )""")
    conn.execute("""CREATE INDEX idx_agent_messages_session
        ON agent_messages(session_id, created_at, message_id)""")
