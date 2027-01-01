"""v1 → v2 迁移（P3-1）：FTS 触发器 + 全量 rebuild；触发器增量行为。

全部离线 tmp 库。v1 库用 ``migrate(conn, target=1)`` 忠实构造——v1 时代的
代码没有触发器（不是「init 到 v2 再把 user_version 改回 1」的假 v1，
那种库带着 v2 触发器，测不出迁移本身）。
"""

from __future__ import annotations

import pytest

from siftark.catalog import connect, current_version, init_db, migrate
from siftark.catalog import schema as schema_mod
from siftark.catalog.migrations_v2 import DDL_TRIGGERS_V2

LATEST = max(schema_mod.MIGRATIONS)  # 代码已知最新 user_version

TRIGGER_NAMES = ("documents_ai", "documents_ad", "documents_au")

TEXT_OLD = "长颈鹿卡片是备份恢复演练的探针词"
TEXT_NEW = "独角兽卡片替换后的新词"

#: trigram 可命中的 ≥3 字子串（区分新旧文本）
PHRASE_OLD = '"长颈鹿卡"'
PHRASE_NEW = '"独角兽卡"'


def _trigger_names(conn) -> set[str]:
    return {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
    }


def _make_v1_db(db_path):
    """忠实构造 v1 库（无触发器）并落一行 documents，返回打开连接。"""
    conn = connect(db_path)
    migrate(conn, target=1)
    _insert_doc(conn, TEXT_OLD)
    return conn


def _insert_doc(conn, text: str, *, capture_id: str = "c1") -> None:
    conn.execute("BEGIN")
    conn.execute(
        "INSERT OR IGNORE INTO resources (resource_id, platform, native_id, part_id,"
        " content_type) VALUES ('r1', 'bilibili', 'BV1xx', NULL, 'video')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES (?, 'r1', 'https://example.com/v', '2026-10-04T00:00:00.000Z',"
        " 'public', 'full', '2026/10/r1')",
        (capture_id,),
    )
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES (?, ?, 0, 0, 60000, ?)",
        (f"d-{capture_id}-{text[:4]}", capture_id, text),
    )
    conn.commit()


def _fts_hits(conn, phrase: str) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?", (phrase,)
        ).fetchone()[0]
    )


class TestV1ToV2Migration:
    def test_v1_db_upgrades_to_v2_with_triggers_and_backfill_indexed(self, db_path):
        conn = _make_v1_db(db_path)
        try:
            # v1 前置：无触发器、旧行不在索引（rebuild 前 MATCH 0 行）
            assert current_version(conn) == 1
            assert not (_trigger_names(conn) & set(TRIGGER_NAMES))
            assert _fts_hits(conn, PHRASE_OLD) == 0

            assert migrate(conn, target=2) == 2  # v1→v2 步行为（P3-3 起最新版为 3）
            assert current_version(conn) == 2
            # 三个触发器存在
            assert set(TRIGGER_NAMES) <= _trigger_names(conn)
            # 迁移末尾的全量 rebuild 把 v1 旧行灌进了索引（≥3 字 trigram 命中）
            assert _fts_hits(conn, PHRASE_OLD) == 1
        finally:
            conn.close()

    def test_v2_rerun_is_idempotent(self, db_path):
        conn = init_db(db_path)
        try:
            assert migrate(conn) == LATEST  # 已是最新：不报错、零步骤
            assert current_version(conn) == LATEST
            names = _trigger_names(conn)
            for trigger in TRIGGER_NAMES:
                # IF NOT EXISTS：重复建也不产生同名副本
                count = conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name=?",
                    (trigger,),
                ).fetchone()[0]
                assert count == 1
            assert set(TRIGGER_NAMES) <= names
        finally:
            conn.close()

    def test_fresh_db_goes_straight_to_latest(self, db_path):
        conn = init_db(db_path)
        try:
            assert current_version(conn) == LATEST  # R02-T01 起一步建到 v4（含 v2 触发器）
            assert set(TRIGGER_NAMES) <= _trigger_names(conn)
            # 空表 rebuild 是合法空操作：索引可查、行数为 0
            assert _fts_hits(conn, PHRASE_OLD) == 0
        finally:
            conn.close()

    def test_migration_rolls_back_on_failure(self, db_path, monkeypatch):
        conn = _make_v1_db(db_path)  # 先造好 v1，再换掉注册表（避开 target=1 断档）
        try:
            def boom(conn) -> None:
                # 先建一个触发器再炸：回滚后它必须消失（与版本号同事务）
                conn.execute(DDL_TRIGGERS_V2[0])
                raise RuntimeError("v2 迁移函数炸了")

            monkeypatch.setattr(schema_mod, "MIGRATIONS", {2: boom})
            with pytest.raises(RuntimeError, match="v2 迁移函数炸了"):
                migrate(conn)
            assert current_version(conn) == 1
            assert "documents_ai" not in _trigger_names(conn)
        finally:
            conn.close()


class TestTriggerBehaviour:
    @pytest.fixture
    def db(self, db_path):
        conn = init_db(db_path)
        _insert_doc(conn, TEXT_OLD)
        yield conn
        conn.close()

    def test_insert_is_indexed_immediately(self, db):
        assert _fts_hits(db, PHRASE_OLD) == 1

    def test_update_of_text_replaces_index_entry(self, db):
        rowid = db.execute("SELECT rowid FROM documents").fetchone()[0]
        db.execute("UPDATE documents SET text=? WHERE rowid=?", (TEXT_NEW, rowid))
        assert _fts_hits(db, PHRASE_NEW) == 1
        assert _fts_hits(db, PHRASE_OLD) == 0  # 旧词从索引消失

    def test_update_of_other_columns_leaves_index_alone(self, db):
        db.execute("UPDATE documents SET ord=9 WHERE capture_id='c1'")
        assert _fts_hits(db, PHRASE_OLD) == 1

    def test_delete_removes_index_entry(self, db):
        db.execute("DELETE FROM documents")
        assert _fts_hits(db, PHRASE_OLD) == 0

    def test_delete_then_reinsert_keeps_index_consistent(self, db):
        # deep_read 重跑口径：先清旧行再写（触发器负责删旧进新）
        db.execute("DELETE FROM documents WHERE capture_id='c1'")
        db.commit()  # 结束隐式事务，_insert_doc 才能显式 BEGIN
        assert _fts_hits(db, PHRASE_OLD) == 0
        _insert_doc(db, TEXT_NEW, capture_id="c1")
        assert _fts_hits(db, PHRASE_NEW) == 1

    def test_explicit_rebuild_coexists_with_triggers(self, db):
        """显式 rebuild（drill/Q11 通道）与触发器共存：重灌全量不重复不丢。"""
        _insert_doc(db, TEXT_NEW, capture_id="c2")
        db.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
        db.commit()
        documents_n = int(db.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        fts_n = int(db.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0])
        assert fts_n == documents_n == 2
        assert _fts_hits(db, PHRASE_OLD) == 1
        assert _fts_hits(db, PHRASE_NEW) == 1
        # rebuild 之后触发器继续管增量
        _insert_doc(db, "第三段完全不同的河马卡片", capture_id="c3")
        assert _fts_hits(db, '"河马卡片"') == 1
