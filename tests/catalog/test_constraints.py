"""约束与默认值行为：外键、UNIQUE(platform, native_id, part_id)、列默认值。"""

import sqlite3

import pytest

INSERT_RESOURCE = (
    "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
    " VALUES (?, ?, ?, ?, 'video')"
)


def seed_resource(conn, resource_id="r1", platform="bilibili", native_id="BV1xx", part_id=None):
    conn.execute(INSERT_RESOURCE, (resource_id, platform, native_id, part_id))


class TestForeignKeys:
    def test_capture_with_unknown_resource_id_rejected(self, db):
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url,"
                " captured_at, access_state, coverage_mode, dir)"
                " VALUES ('c1', 'ghost', 'https://example.com/v',"
                " '2026-10-04T00:00:00.000Z', 'public', 'full', '2026/10/r1')"
            )

    def test_capture_with_existing_resource_accepted(self, db):
        seed_resource(db)
        db.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url,"
            " captured_at, access_state, coverage_mode, dir)"
            " VALUES ('c1', 'r1', 'https://example.com/v',"
            " '2026-10-04T00:00:00.000Z', 'public', 'full', '2026/10/r1')"
        )
        assert db.execute("SELECT COUNT(*) AS n FROM captures").fetchone()["n"] == 1


class TestUniqueTriple:
    def test_same_triple_second_insert_rejected(self, db):
        seed_resource(db, "r1", platform="bilibili", native_id="BV1xx", part_id="p1")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            seed_resource(db, "r2", platform="bilibili", native_id="BV1xx", part_id="p1")

    def test_different_part_id_allowed(self, db):
        seed_resource(db, "r1", part_id="p1")
        seed_resource(db, "r2", part_id="p2")  # 同 (platform, native_id)，part_id 不同
        n = db.execute("SELECT COUNT(*) AS n FROM resources").fetchone()["n"]
        assert n == 2

    def test_null_part_id_rows_coexist(self, db):
        # SQLite 的 UNIQUE 对 NULL 不判重：两行同 (platform, native_id)、part_id=NULL
        # 允许共存——这是预期行为（§3.3 语义照搬 SQLite NULL 语义）。
        # 资源级幂等去重由上层「先查后插」负责，P1-T5 实现，不在本卡加
        # COALESCE 表达式索引之类的计划外约束。
        seed_resource(db, "r1", part_id=None)
        seed_resource(db, "r2", part_id=None)
        n = db.execute("SELECT COUNT(*) AS n FROM resources").fetchone()["n"]
        assert n == 2


class TestDefaults:
    def test_capture_missing_defaults_to_empty_json_array(self, db):
        seed_resource(db)
        db.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url,"
            " captured_at, access_state, coverage_mode, dir)"
            " VALUES ('c1', 'r1', 'https://example.com/v',"
            " '2026-10-04T00:00:00.000Z', 'public', 'full', '2026/10/r1')"
        )
        assert db.execute("SELECT missing FROM captures").fetchone()["missing"] == "[]"

    def test_job_attempts_defaults(self, db):
        db.execute(
            "INSERT INTO jobs (job_id, kind, state, permissions)"
            " VALUES ('j1', 'capture', 'queued', '{}')"
        )
        row = db.execute("SELECT attempts, max_attempts FROM jobs").fetchone()
        assert row["attempts"] == 0
        assert row["max_attempts"] == 3

    @pytest.mark.parametrize("table", ["resources", "artifacts", "jobs", "user_notes"])
    def test_created_at_default_non_empty_iso(self, db, table):
        # created_at 默认 strftime('%Y-%m-%dT%H:%M:%fZ','now')，非空且形如 ISO8601
        if table == "resources":
            seed_resource(db)
        elif table == "jobs":
            db.execute(
                "INSERT INTO jobs (job_id, kind, state, permissions)"
                " VALUES ('j1', 'capture', 'queued', '{}')"
            )
        elif table == "user_notes":
            seed_resource(db)
            db.execute(
                "INSERT INTO user_notes (note_id, resource_id, kind, body)"
                " VALUES ('n1', 'r1', 'note', '第一条笔记')"
            )
        else:  # artifacts：需要 capture 链
            seed_resource(db)
            db.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url,"
                " captured_at, access_state, coverage_mode, dir)"
                " VALUES ('c1', 'r1', 'u', '2026-10-04T00:00:00.000Z', 'public', 'full', 'd')"
            )
            db.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path)"
                " VALUES ('a1', 'c1', 'source_text', 'artifacts/a1.txt')"
            )
        sql = {
            "resources": "SELECT created_at FROM resources",
            "artifacts": "SELECT created_at FROM artifacts",
            "jobs": "SELECT created_at FROM jobs",
            "user_notes": "SELECT created_at FROM user_notes",
        }.get(table)
        if sql is None:
            raise ValueError(f"unknown table: {table!r}")
        value = db.execute(sql).fetchone()["created_at"]
        assert value, f"{table}.created_at 默认值为空"
        assert len(value) == 24 and value.endswith("Z") and "T" in value
        # %f 毫秒三位 → 'YYYY-MM-DDTHH:MM:SS.mmmZ'
        assert value[19] == "." and value[23] == "Z"
