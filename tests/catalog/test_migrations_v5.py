"""v4 → v5 迁移（R03-T02）：旧版升级、幂等、回滚、数据保全、外键。

全部离线 tmp 库；v1/v3/v4 旧库用 migrate(target=n) 忠实构造（同
test_migrations_v2 的纪律：不是「init 到最新再改 user_version」的假旧库）。
"""

from __future__ import annotations

import sqlite3

import pytest

from siftark.catalog import connect, current_version, init_db, migrate
from siftark.catalog import schema as schema_mod

LATEST = max(schema_mod.MIGRATIONS)  # = 5（本卡注册后）


def _make_v4_with_data(db_path) -> tuple[str, str, str]:
    """造一个带真实数据的 v4 库（resource/capture/document/note/job），返回
    (resource_id, capture_id, doc_id)。"""
    conn = connect(db_path)
    try:
        migrate(conn, target=4)
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title) VALUES ('RID001', 'web', 'https://example.com/a', NULL, 'article', '旧标题')",  # noqa: E501
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, captured_at, access_state, adapter, adapter_revision, coverage_mode, coverage_complete, missing, published_at, dir) VALUES ('CID001', 'RID001', 'https://example.com/a', NULL, '2026-10-01T00:00:00Z', 'public', 'backfill', 'p1', 'full_text', 1, '[]', NULL, 'articles/a.md')",  # noqa: E501
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) VALUES ('DID001', 'CID001', 0, NULL, NULL, '旧正文逐字保留')",  # noqa: E501
        )
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body) VALUES ('NID001', 'RID001', 'note', '旧笔记')",  # noqa: E501
        )
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, kind, state, permissions) VALUES ('JID001', 'RID001', 'capture', 'completed', '{}')",  # noqa: E501
        )
        conn.commit()
    finally:
        conn.close()
    return "RID001", "CID001", "DID001"


class TestUpgradeFromOldVersions:
    @pytest.mark.parametrize("start_version", [1, 3, 4])
    def test_upgrade_to_v5(self, db_path, start_version):
        conn = connect(db_path)
        try:
            migrate(conn, target=start_version)
            assert current_version(conn) == start_version
            migrate(conn)  # → 最新（v5）
            assert current_version(conn) == LATEST
        finally:
            conn.close()

    def test_v4_with_data_upgrades_preserving_rows(self, db_path):
        _make_v4_with_data(db_path)
        conn = init_db(db_path)  # v4 → v5
        try:
            sql_res = "SELECT resource_id, title, save_intent FROM resources WHERE resource_id='RID001'"  # noqa: E501
            res = conn.execute(sql_res).fetchone()
            assert res["title"] == "旧标题" and res["save_intent"] is None
            sql_doc = "SELECT doc_id, text, kind, origin, derivation_id FROM documents WHERE doc_id='DID001'"  # noqa: E501
            doc = conn.execute(sql_doc).fetchone()
            assert doc["text"] == "旧正文逐字保留"
            assert doc["kind"] is None and doc["origin"] is None  # 旧行 NULL=legacy
            assert doc["derivation_id"] is None  # 不回填（契约 §1.2）
            sql_note = "SELECT body, author, status FROM user_notes WHERE note_id='NID001'"  # noqa: E501
            note = conn.execute(sql_note).fetchone()
            assert note["body"] == "旧笔记"
            assert note["author"] == "user" and note["status"] == "active"  # DDL 默认
            sql_job = "SELECT state, owner, cost_calls, cost_budget FROM jobs WHERE job_id='JID001'"  # noqa: E501
            job = conn.execute(sql_job).fetchone()
            assert job["state"] == "completed"
            assert job["owner"] is None and job["cost_calls"] == 0
            assert job["cost_budget"] is None
        finally:
            conn.close()

    def test_new_objects_exist_after_migration(self, db_path):
        conn = init_db(db_path)
        try:
            names = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','index')"
                )
            }
            expected_tables = {
                "derived_sets", "capture_quality", "topics", "topic_members",
                "approval_requests",
            }
            assert expected_tables <= names
            expected_indexes = {
                "idx_derived_sets_current", "idx_jobs_claim", "idx_approval_resource",
            }
            assert expected_indexes <= names
            fk = conn.execute("PRAGMA foreign_key_check").fetchall()
            assert fk == []  # 外键 0 违规
        finally:
            conn.close()


class TestIdempotentAndRollback:
    def test_reopen_idempotent(self, db_path):
        init_db(db_path)
        conn2 = init_db(db_path)  # 重复打开：已是 v5，零步骤
        try:
            assert current_version(conn2) == LATEST
        finally:
            conn2.close()

    def test_failed_v5_rolls_back_ddl_and_version(self, db_path, monkeypatch):
        conn = connect(db_path)
        migrate(conn, target=4)
        conn.close()

        def boom(conn: sqlite3.Connection) -> None:
            # 先真实执行 v5 DDL 的第一条，再炸——验证整体回滚（ALTER 无 IF NOT EXISTS）
            from siftark.catalog.migrations_v5 import apply_v5

            apply_v5(conn)
            conn.execute("CREATE TABLE should_not_survive (x TEXT)")
            raise RuntimeError("v5 末尾炸了")

        monkeypatch.setitem(schema_mod.MIGRATIONS, 5, boom)
        conn = connect(db_path)
        try:
            with pytest.raises(RuntimeError, match="v5 末尾炸了"):
                migrate(conn)
            assert current_version(conn) == 4  # 版本回滚
            names = {
                r["name"] for r in conn.execute("SELECT name FROM sqlite_master")
            }
            assert "derived_sets" not in names  # DDL 回滚
            assert "should_not_survive" not in names
            # documents 仍是无 v5 列的 v4 形态：查新列报错
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("SELECT kind FROM documents LIMIT 1")
        finally:
            conn.close()


class TestDowngradeAndBounds:
    def test_downgrade_rejected(self, db_path):
        conn = init_db(db_path)
        try:
            from siftark.catalog.db import MigrationError

            with pytest.raises(MigrationError, match="降级"):
                migrate(conn, target=4)
        finally:
            conn.close()

    def test_target_above_latest_rejected(self, db_path):
        conn = connect(db_path)
        try:
            from siftark.catalog.db import MigrationError

            with pytest.raises(MigrationError, match="最新版本"):
                migrate(conn, target=LATEST + 1)
        finally:
            conn.close()
