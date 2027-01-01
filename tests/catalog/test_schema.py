"""init_db 后的 schema 形状：八张表齐全、关键列抽查（§3.3 落地）。"""

import pytest

EXPECTED_TABLES = {
    "resources",
    "captures",
    "artifacts",
    "jobs",
    "documents",
    "docs_fts",  # FTS5 虚表，sqlite_master 里 type='table'
    "relations",
    "user_notes",
}


def test_user_version_is_latest(db):
    from siftark.catalog import current_version
    from siftark.catalog.schema import MIGRATIONS

    assert current_version(db) == max(MIGRATIONS)  # R03-T02 起 v5（知识结构与协作存储）


def test_v2_sync_triggers_exist(db):
    names = {
        row["name"]
        for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
    }
    assert {"documents_ai", "documents_ad", "documents_au"} <= names


def test_all_eight_tables_exist(db):
    rows = db.execute("SELECT name, type FROM sqlite_master WHERE type='table'")
    names = {row["name"] for row in rows}
    # docs_fts 的影子表（docs_fts_data 等）也在 sqlite_master 里，用包含断言而非相等
    assert names >= EXPECTED_TABLES


def test_docs_fts_declared_as_fts5_external_content(db):
    row = db.execute("SELECT sql FROM sqlite_master WHERE name='docs_fts'").fetchone()
    assert row is not None, "docs_fts 虚表缺失"
    sql = row["sql"]
    assert "fts5" in sql
    assert "content='documents'" in sql
    assert "content_rowid='rowid'" in sql
    assert "tokenize='trigram'" in sql


def _columns(conn, table):
    rows = conn.execute("SELECT * FROM pragma_table_info(?)", (table,)).fetchall()
    return {row["name"]: row for row in rows}


@pytest.mark.parametrize(
    ("table", "column", "notnull"),
    [
        # resources.part_id 可空（分P/分集身份，非分P内容为 NULL）
        ("resources", "part_id", 0),
        ("resources", "platform", 1),
        ("resources", "native_id", 1),
        # jobs.permissions 必填 JSON 快照；last_error 可空（未失败时无值）
        ("jobs", "permissions", 1),
        ("jobs", "last_error", 0),
        # documents.start_ms/end_ms 视频片段定位，可空（文章类无时间轴）
        ("documents", "start_ms", 0),
        ("documents", "end_ms", 0),
        ("documents", "text", 1),
    ],
)
def test_key_column_nullability(db, table, column, notnull):
    cols = _columns(db, table)
    assert column in cols, f"{table}.{column} 缺失，现有列: {sorted(cols)}"
    assert cols[column]["notnull"] == notnull


def test_resources_primary_key_and_unique_index(db):
    cols = _columns(db, "resources")
    assert cols["resource_id"]["pk"] == 1

    # UNIQUE(platform, native_id, part_id) 落为自动唯一索引，列序一致
    unique_indexes = [
        row
        for row in db.execute("PRAGMA index_list(resources)").fetchall()
        if row["unique"] == 1
    ]
    assert unique_indexes, "resources 上没有唯一索引"
    column_sets = []
    for idx in unique_indexes:
        cols_in_idx = [
            r["name"]
            for r in db.execute(
                "SELECT * FROM pragma_index_info(?)", (idx["name"],)
            ).fetchall()
        ]
        column_sets.append(tuple(cols_in_idx))
    assert ("platform", "native_id", "part_id") in column_sets
