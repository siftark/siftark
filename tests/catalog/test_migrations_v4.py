"""v3 → v4 迁移（R02-T01）：个人整理三表；旧库升级保全 + 幂等 + 拒降级 + 回滚。

全部离线 tmp 库。v3 库用 ``migrate(conn, target=3)`` 忠实构造（真跑过
v1→v2→v3，不是改版本号的假 v3）。契约见
docs/superpowers/specs/2026-10-06-collection-library-contracts.md §1.1。
"""

from __future__ import annotations

import sqlite3

import pytest

from siftark.catalog import connect, current_version, init_db, migrate
from siftark.catalog import schema as schema_mod
from siftark.catalog.migrations_v4 import MIGRATIONS_V4_STATEMENTS

LATEST = max(schema_mod.MIGRATIONS)  # 代码已知最新 user_version

NEW_TABLES = ("resource_user_state", "capture_progress", "link_checks")

#: NEW_TABLES 字面映射 → 字面计数语句（Mimosa 闸：不拼 SQL）
_NEW_TABLE_COUNT_SQL = {
    "resource_user_state": "SELECT COUNT(*) FROM resource_user_state",
    "capture_progress": "SELECT COUNT(*) FROM capture_progress",
    "link_checks": "SELECT COUNT(*) FROM link_checks",
}


def _seed_v3_data(conn: sqlite3.Connection) -> None:
    """落一组覆盖每张 v1 表 + user_notes 的探针数据（升级前后逐行比对）。"""
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type,"
        " title) VALUES ('r1', 'web', 'example.com/a', NULL, 'article', '旧文章标题')"
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES ('c1', 'r1', 'https://example.com/a', '2026-10-04T00:00:00.000Z',"
        " 'public', 'full_text', 'objects/r1/captures/c1')"
    )
    conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path)"
        " VALUES ('a1', 'c1', 'source_text', 'articles/2026-10-04-old.md')"
    )
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES ('d1', 'c1', 0, NULL, NULL, '迁移保全探针段落')"
    )
    conn.execute(
        "INSERT INTO user_notes (note_id, resource_id, kind, body)"
        " VALUES ('n1', 'r1', 'note', '升级前已存在的用户备注')"
    )
    conn.commit()


def _counts(conn: sqlite3.Connection) -> dict[str, int]:
    count_sql = {
        "resources": "SELECT COUNT(*) FROM resources",
        "captures": "SELECT COUNT(*) FROM captures",
        "artifacts": "SELECT COUNT(*) FROM artifacts",
        "documents": "SELECT COUNT(*) FROM documents",
        "user_notes": "SELECT COUNT(*) FROM user_notes",
    }
    return {t: conn.execute(sql).fetchone()[0] for t, sql in count_sql.items()}


def _make_v3_db(db_path) -> sqlite3.Connection:
    conn = connect(db_path)
    migrate(conn, target=3)
    _seed_v3_data(conn)
    return conn


class TestUpgradeFromV3:
    def test_upgrade_preserves_all_existing_rows(self, db_path):
        conn = _make_v3_db(db_path)
        try:
            before = _counts(conn)
            note_before = conn.execute(
                "SELECT body FROM user_notes WHERE note_id='n1'"
            ).fetchone()["body"]
            assert migrate(conn) == LATEST
            assert current_version(conn) == LATEST
            # 数量不减少、行内容原样
            assert _counts(conn) == before
            assert (
                conn.execute("SELECT body FROM user_notes WHERE note_id='n1'").fetchone()["body"]
                == note_before
            )
            for table in NEW_TABLES:
                exists = conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()[0]
                assert exists == 1, f"{table} 未创建"
                # 稀疏表：迁移不回填，升级后为空
                assert conn.execute(_NEW_TABLE_COUNT_SQL[table]).fetchone()[0] == 0
        finally:
            conn.close()

    def test_new_tables_accept_contract_rows(self, db_path):
        """v4 表可按契约 §1.1 语义写入（外键/主键按设计生效）。"""
        conn = _make_v3_db(db_path)
        try:
            migrate(conn)
            conn.execute("BEGIN")
            conn.execute(
                "INSERT INTO resource_user_state (resource_id, read_status, pinned)"
                " VALUES ('r1', 'read', 1)"
            )
            conn.execute(
                "INSERT INTO capture_progress (capture_id, track, position)"
                " VALUES ('c1', 'article', '{\"doc_id\":\"d1\",\"ord\":0}')"
            )
            conn.execute(
                "INSERT INTO link_checks (check_id, resource_id, checked_at, method,"
                " status_class) VALUES ('k1', 'r1', '2026-10-06T00:00:00.000Z', 'head', 'ok')"
            )
            conn.commit()
            status_row = conn.execute(
                "SELECT read_status FROM resource_user_state"
            ).fetchone()
            assert status_row["read_status"] == "read"
        finally:
            conn.close()

    def test_unknown_resource_fk_rejected(self, db_path):
        """外键真实生效：整理状态挂不存在的资源必须被拒。"""
        conn = _make_v3_db(db_path)
        try:
            migrate(conn)
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                conn.execute(
                    "INSERT INTO resource_user_state (resource_id) VALUES ('no-such')"
                )
        finally:
            conn.close()


class TestIdempotentAndRefusals:
    def test_rerun_after_v4_is_noop(self, db_path):
        conn = _make_v3_db(db_path)
        try:
            migrate(conn)
            conn.execute(
                "INSERT INTO resource_user_state (resource_id) VALUES ('r1')"
            )
            conn.commit()
            assert migrate(conn) == LATEST
            assert current_version(conn) == LATEST
            assert conn.execute("SELECT COUNT(*) FROM resource_user_state").fetchone()[0] == 1
        finally:
            conn.close()

    def test_downgrade_from_v4_rejected(self, db_path):
        conn = _make_v3_db(db_path)
        try:
            migrate(conn)
            with pytest.raises(Exception, match="降级"):
                migrate(conn, target=3)
        finally:
            conn.close()

    def test_statements_are_literal_if_not_exists(self):
        """契约纪律：全部语句字面量且幂等安全（IF NOT EXISTS），供 Mimosa 闸门核对。"""
        joined = ";\n".join(MIGRATIONS_V4_STATEMENTS)
        assert "CREATE TABLE IF NOT EXISTS resource_user_state" in joined
        assert "CREATE TABLE IF NOT EXISTS capture_progress" in joined
        assert "CREATE TABLE IF NOT EXISTS link_checks" in joined
        assert "CREATE INDEX IF NOT EXISTS idx_link_checks_resource" in joined
        # 无格式化插值痕迹（strftime 的 %Y 等合法）
        assert "%s" not in joined
        assert "{}" not in joined


class TestV4Rollback:
    def test_failed_v4_step_rolls_back_to_v3(self, db_path, monkeypatch):
        conn = _make_v3_db(db_path)
        try:
            def boom(conn2: sqlite3.Connection) -> None:
                # 先真实建表再炸：回滚必须把建出的表一并撤销
                for statement in MIGRATIONS_V4_STATEMENTS:
                    conn2.execute(statement)
                raise RuntimeError("v4 迁移函数炸了")

            monkeypatch.setattr(schema_mod, "MIGRATIONS", {**schema_mod.MIGRATIONS, 4: boom})
            with pytest.raises(RuntimeError, match="v4 迁移函数炸了"):
                migrate(conn)
            assert current_version(conn) == 3
            names = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master")}
            for table in NEW_TABLES:
                assert table not in names, f"{table} 应随回滚消失"
            # 旧数据无损
            assert _counts(conn)["user_notes"] == 1
        finally:
            conn.close()

    def test_partial_apply_via_pragma_whitelist_covers_v4(self):
        """db._PRAGMA_VERSION_SQL 必须已收录 4（字面白名单，防动态拼接）。"""
        from siftark.catalog.db import _PRAGMA_VERSION_SQL  # noqa: PLC2701

        assert _PRAGMA_VERSION_SQL[4] == "PRAGMA user_version = 4"


class TestFreshLibrary:
    def test_fresh_init_goes_to_v4(self, db_path):
        conn = init_db(db_path)
        try:
            assert current_version(conn) == LATEST
            names = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master")}
            assert set(NEW_TABLES) <= names
        finally:
            conn.close()
