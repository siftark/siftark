"""FTS5 虚表行为：v2 触发器的增量同步（P3-1）与 'rebuild' 维护命令。"""

import pytest

TEXT = "微信视频号归档研究"


@pytest.fixture
def db_with_doc(db):
    db.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES ('r1', 'bilibili', 'BV1xx', NULL, 'video')"
    )
    db.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES ('c1', 'r1', 'https://example.com/v', '2026-10-04T00:00:00.000Z',"
        " 'public', 'full', '2026/10/r1')"
    )
    db.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES ('d1', 'c1', 1, 0, 60000, :text)",
        {"text": TEXT},
    )
    return db


def test_fts_table_created_and_queryable(db_with_doc):
    # P3-1 起 v2 触发器在场：普通插入 documents 即进索引，MATCH 直接命中
    # （v1 时代此处为 0 行——外部内容表无触发器不同步，见 git 历史）。
    rows = db_with_doc.execute(
        "SELECT rowid FROM docs_fts WHERE docs_fts MATCH '视频号'"
    ).fetchall()
    assert len(rows) == 1


def test_trigram_match_works_after_rebuild(db_with_doc):
    # 用 FTS5 的 'rebuild' 维护命令从 content 表一次性重建索引——测试侧操作，
    # 不改 schema。以此证明 trigram 分词与外部内容接线可用（中文 3 字子串可命中）。
    db_with_doc.execute("INSERT INTO docs_fts(docs_fts) VALUES ('rebuild')")

    hits = db_with_doc.execute(
        "SELECT rowid, text FROM docs_fts WHERE docs_fts MATCH '视频号'"
    ).fetchall()
    assert len(hits) == 1
    assert hits[0]["text"] == TEXT  # text 列经 content 表回读

    rowid = db_with_doc.execute("SELECT rowid FROM documents").fetchone()["rowid"]
    assert hits[0]["rowid"] == rowid  # content_rowid='rowid' 接线正确


def test_trigram_match_no_hit_for_absent_substring(db_with_doc):
    db_with_doc.execute("INSERT INTO docs_fts(docs_fts) VALUES ('rebuild')")
    hits = db_with_doc.execute(
        "SELECT rowid FROM docs_fts WHERE docs_fts MATCH '抖音直播'"
    ).fetchall()
    assert hits == []


def test_trigram_query_shorter_than_three_chars_silently_misses(db_with_doc):
    # trigram 分词的最小匹配单位是 3 个字符。实测（SQLite 3.49.1）：短于 3 字符的
    # 查询词不报错、静默返回 0 行——记录该行为，防止上层误把「查不到」当 bug。
    db_with_doc.execute("INSERT INTO docs_fts(docs_fts) VALUES ('rebuild')")
    hits = db_with_doc.execute(
        "SELECT rowid FROM docs_fts WHERE docs_fts MATCH '视频'"
    ).fetchall()
    assert hits == []
