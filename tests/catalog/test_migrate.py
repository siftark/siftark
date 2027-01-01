"""user_version 迁移工具：0→最新、幂等重跑、降级拒绝、新库拒绝、失败回滚。"""

import sqlite3

import pytest

from siftark.catalog import MigrationError, connect, current_version, init_db, migrate
from siftark.catalog import schema as schema_mod

#: 代码已知最新版本（P3-1 起为 2：FTS 触发器）
LATEST = max(schema_mod.MIGRATIONS)


class TestMigrateBasics:
    def test_fresh_db_migrates_to_latest(self, db_path):
        conn = connect(db_path)
        try:
            assert migrate(conn) == LATEST
            assert current_version(conn) == LATEST
        finally:
            conn.close()

    def test_migrate_returns_target(self, db_path):
        conn = connect(db_path)
        try:
            assert migrate(conn, target=1) == 1
        finally:
            conn.close()

    def test_target_equal_to_current_is_noop(self, db_path):
        conn = init_db(db_path)
        try:
            assert migrate(conn, target=LATEST) == LATEST
            assert current_version(conn) == LATEST
        finally:
            conn.close()


class TestIdempotentRerun:
    def test_rerun_keeps_data_and_version(self, db_path):
        conn = init_db(db_path)
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
            " VALUES ('r1', 'bilibili', 'BV1xx', NULL, 'video')"
        )
        conn.commit()
        assert migrate(conn) == LATEST  # 已是最新：不报错、不重建
        row = conn.execute("SELECT resource_id FROM resources").fetchone()
        assert row["resource_id"] == "r1"
        assert current_version(conn) == LATEST
        conn.close()

        # 新连接再重跑同样幂等
        conn2 = connect(db_path)
        try:
            assert migrate(conn2) == LATEST
            row = conn2.execute("SELECT resource_id FROM resources").fetchone()
            assert row["resource_id"] == "r1"
        finally:
            conn2.close()


class TestRefusals:
    def test_db_newer_than_code_rejected(self, db_path):
        conn = connect(db_path)
        conn.execute("PRAGMA user_version=99")  # 模拟未来版本新库
        conn.commit()
        try:
            with pytest.raises(MigrationError, match="99"):
                migrate(conn)
        finally:
            conn.close()

    def test_downgrade_rejected(self, db_path):
        conn = init_db(db_path)
        try:
            with pytest.raises(MigrationError, match="降级"):
                migrate(conn, target=0)
        finally:
            conn.close()

    def test_target_above_latest_rejected(self, db_path):
        conn = connect(db_path)
        try:
            with pytest.raises(MigrationError, match="最新版本"):
                migrate(conn, target=max(schema_mod.MIGRATIONS) + 1)
        finally:
            conn.close()

    def test_negative_target_rejected(self, db_path):
        conn = connect(db_path)
        try:
            with pytest.raises(MigrationError):
                migrate(conn, target=-1)
        finally:
            conn.close()

    def test_gap_in_registry_rejected(self, db_path, monkeypatch):
        broken_registry = {
            1: schema_mod.MIGRATIONS[1],  # type: ignore[index]
            3: lambda conn: None,
        }
        monkeypatch.setattr(schema_mod, "MIGRATIONS", broken_registry)
        conn = connect(db_path)
        try:
            with pytest.raises(MigrationError, match="断档"):
                migrate(conn, target=3)
            assert current_version(conn) == 1  # 第 1 版成功提交后才在 v2 处拒绝
        finally:
            conn.close()


class TestRollbackOnFailure:
    def test_failed_migration_rolls_back_ddl_and_version(self, db_path, monkeypatch):
        def boom(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE should_not_survive (x TEXT)")
            raise RuntimeError("迁移函数炸了")

        monkeypatch.setattr(schema_mod, "MIGRATIONS", {1: boom})
        conn = connect(db_path)
        try:
            with pytest.raises(RuntimeError, match="迁移函数炸了"):
                migrate(conn)
            # 失败回滚：版本不变、事务内建的表不存在
            assert current_version(conn) == 0
            names = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master")}
            assert "should_not_survive" not in names
            assert "resources" not in names
        finally:
            conn.close()

    def test_migration_runs_inside_transaction(self, db_path, monkeypatch):
        seen: dict[str, bool] = {}

        def probe(conn: sqlite3.Connection) -> None:
            seen["in_transaction"] = conn.in_transaction
            conn.execute("CREATE TABLE probe_v1 (x TEXT)")

        monkeypatch.setattr(schema_mod, "MIGRATIONS", {1: probe})
        conn = connect(db_path)
        try:
            assert migrate(conn) == 1
            # DDL/DML 与 user_version 写入确实被 BEGIN ... COMMIT 包住
            assert seen["in_transaction"] is True
            assert current_version(conn) == 1
            assert conn.in_transaction is False  # 已提交
        finally:
            conn.close()
