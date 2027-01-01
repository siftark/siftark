"""Durability, idempotency and migration tests with independent SQLite connections."""

import sqlite3

import pytest

from siftark.agent import store
from siftark.catalog import connect, init_db, migrate


def submit(conn, **kwargs):
    args = {
        "question": "这个网站是做什么的？",
        "scope": {},
        "scope_label": "全部收藏",
        "web_research": True,
        "request_id": "request-001",
        "owner": "99999999:test",
    }
    return store.enqueue(conn, **(args | kwargs))


def test_v5_upgrade_preserves_all_old_tables_and_rolls_back(tmp_path, monkeypatch):
    from siftark.catalog import schema
    from siftark.catalog.migrations_v6 import apply_v6

    path = tmp_path / "library.sqlite"
    conn = connect(path)
    migrate(conn, target=5)
    conn.execute(
        "INSERT INTO resources(resource_id,platform,native_id,content_type,title) "
        "VALUES('r','web','https://example.com','article','原始标题')"
    )
    conn.commit()
    before = conn.execute("SELECT * FROM resources").fetchall()

    def broken(connection):
        apply_v6(connection)
        raise RuntimeError("migration failed")

    with monkeypatch.context() as scoped:
        scoped.setitem(schema.MIGRATIONS, 6, broken)
        with pytest.raises(RuntimeError):
            migrate(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='agent_sessions'"
        ).fetchone()
    migrate(conn, target=6)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
    assert conn.execute("SELECT * FROM resources").fetchall() == before
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()


def test_duplicate_first_message_is_free_and_survives_restart(tmp_path):
    path = tmp_path / "library.sqlite"
    first = init_db(path)
    record, created = submit(first)
    assert created
    first.close()
    second = connect(path)
    duplicate, created = submit(second)
    assert not created and duplicate["run_id"] == record["run_id"]
    assert second.execute("SELECT COUNT(*) FROM agent_sessions").fetchone()[0] == 1
    assert second.execute("SELECT COUNT(*) FROM agent_messages").fetchone()[0] == 1
    with pytest.raises(ValueError):
        submit(second, question="另一条问题")
    second.close()


def test_credentials_are_redacted_before_persistence_and_deduplication(tmp_path):
    conn = init_db(tmp_path / "library.sqlite")
    question = "解释这份收藏 API_KEY=DECOY-CREDENTIAL-SHOULD-NOT-PERSIST"
    first, created = submit(conn, question=question, scope_label="token=DECOY-SCOPE")
    assert created
    duplicate, created = submit(conn, question=question, scope_label="token=DECOY-SCOPE")
    assert not created and duplicate["run_id"] == first["run_id"]
    for table in ("agent_sessions", "agent_runs", "agent_messages"):
        assert "DECOY" not in str([tuple(row) for row in conn.execute(f"SELECT * FROM {table}")])
    assert len(store.payload(conn, first["session_id"])["messages"]) == 1
    conn.close()


def test_active_lock_and_fixed_scope(tmp_path):
    conn = init_db(tmp_path / "library.sqlite")
    record, _ = submit(conn)
    with pytest.raises(store.ConversationBusy):
        submit(conn, request_id="request-002", session_id=record["session_id"])
    with pytest.raises(ValueError, match="范围"):
        submit(
            conn, request_id="request-003", session_id=record["session_id"], scope={"capture": "x"}
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO agent_messages(message_id,session_id,run_id,role,text,created_at) "
            "VALUES('m','missing','missing','user','x','now')"
        )
    conn.rollback()
    conn.close()


def test_progress_keeps_only_bounded_coverage_counts_and_flags(tmp_path):
    conn = init_db(tmp_path / "library.sqlite")
    record, _ = submit(conn)
    store.progress(conn, record["run_id"], {
        "label": "正在核对回答与原文", "coverage": {
            "read_blocks": 539, "total_blocks": 539, "complete_blocks": 539,
            "read_chars": 6602, "notes_read": 0, "web_sources": 0,
            "partial": False, "scope_complete": True,
            "body": "PRIVATE-BODY", "reasoning": "PRIVATE-REASONING",
        },
    })
    store.progress(conn, record["run_id"], {
        "label": "回答已完成", "coverage": {
            "read_blocks": True, "total_blocks": -1, "complete_blocks": 10**12,
            "read_chars": "PRIVATE-BODY", "notes_read": 1.5, "web_sources": None,
            "partial": "PRIVATE-REASONING", "scope_complete": False,
        },
    })
    events = store.payload(conn, record["session_id"])["active_run"]["events"]
    assert events[0]["coverage"] == {
        "read_blocks": 539, "total_blocks": 539, "complete_blocks": 539,
        "read_chars": 6602, "notes_read": 0, "web_sources": 0,
        "partial": False, "scope_complete": True,
    }
    assert events[1]["coverage"] == {"scope_complete": False}
    assert "PRIVATE-" not in str(events)
    conn.close()


def test_library_recent_finds_scoped_chats_after_restart_without_changing_scope(tmp_path):
    path = tmp_path / "library.sqlite"
    conn = init_db(path)
    scopes = ({}, {"capture": "first"}, {"capture": "second"},
              {"capture": "first", "history": "1"}, {"topic": "topic"})
    records = []
    for index, scope in enumerate(scopes):
        record, _ = submit(conn, scope=scope, request_id=f"history-{index:03}")
        store.finish(conn, record["run_id"], state="cancelled", label="已停止")
        records.append(record)
    conn.close()
    restored = connect(path)
    assert {item["session_id"] for item in store.recent(restored, {})} == {
        record["session_id"] for record in records
    }
    assert len(store.recent(restored, {"history": "1"})) == len(records)
    for record, scope in zip(records[1:], scopes[1:], strict=True):
        assert store.recent(restored, scope) == [{
            "session_id": record["session_id"],
            "title": "这个网站是做什么的？",
            "href": "/search?chat=" + record["session_id"],
        }]
        assert store.session(restored, record["session_id"])["scope"] == scope
    with pytest.raises(ValueError, match="范围"):
        submit(restored, session_id=records[1]["session_id"], request_id="widen-scope")
    assert restored.execute("SELECT SUM(model_calls) FROM agent_runs").fetchone()[0] == 0
    assert restored.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == len(records)
    restored.close()


def test_other_collection_chats_do_not_push_an_older_scope_out_of_history(tmp_path):
    conn = init_db(tmp_path / "library.sqlite")
    original, _ = submit(conn, scope={"capture": "first", "history": "1"})
    store.finish(conn, original["run_id"], state="cancelled", label="已停止")
    conn.execute("UPDATE agent_sessions SET updated_at='2000-01-01' WHERE session_id=?",
                 (original["session_id"],))
    conn.commit()
    for index in range(205):
        record, _ = submit(conn, scope={"capture": "other"}, request_id=f"other-{index:03}")
        store.finish(conn, record["run_id"], state="cancelled", label="已停止")
    global_recent = store.recent(conn, {})
    assert len(global_recent) == 20
    assert original["session_id"] not in {item["session_id"] for item in global_recent}
    selected = store.recent(conn, {"history": "1", "capture": "first"})
    assert len(selected) == 1 and selected[0]["session_id"] == original["session_id"]
    assert len(store.recent(conn, {"capture": "other"})) == 20
    assert store.recent(conn, {"capture": "first"}) == []
    assert conn.execute("SELECT SUM(model_calls) FROM agent_runs").fetchone()[0] == 0
    conn.close()


def test_completed_history_cancel_race_and_request_budget(tmp_path):
    conn = init_db(tmp_path / "library.sqlite")
    record, _ = submit(conn)
    rid, sid = record["run_id"], record["session_id"]
    store.progress(conn, rid, {"label": "正在阅读原文", "detail": "已读 20 段"})
    for _ in range(8):
        store.count_request(conn, rid)
    with pytest.raises(ValueError):
        store.count_request(conn, rid)
    store.finish(
        conn,
        rid,
        state="completed",
        label="完成",
        text="这是一个本地助手。",
        history_json='[{"kind":"request"}]',
        sources=[],
    )
    assert not store.finish(conn, rid, state="cancelled", label="停止")
    data = store.payload(conn, sid)
    assert len(data["messages"]) == 2 and data["active_run"] is None
    assert store.session(conn, sid)["history_json"] == '[{"kind":"request"}]'
    assert store.run(conn, rid)["model_calls"] == 8
    second, _ = submit(conn, request_id="request-002", session_id=sid)
    store.finish(conn, second["run_id"], state="interrupted", label="退出后中断")
    assert store.payload(conn, sid)["active_run"]["next_action"] == "重新提问"
    assert store.session(conn, sid)["history_json"] == '[{"kind":"request"}]'
    conn.close()
