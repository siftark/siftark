"""检索当前版本范围：引擎级 include_history 测试（R02 独立审查 P1 修复）。

keyword 正文通道与 hybrid 向量补充行的历史过滤都属 T06 关键新逻辑——
此前向量补充行过滤只有生产代码无引擎级用例（审查 P1）。
"""

from __future__ import annotations

import json

import pytest

from siftark.catalog import init_db
from siftark.search.embeddings import EmbeddingCaps
from siftark.search.hybrid import search_hybrid
from siftark.search.keyword import search_keyword

DIM = 1024  # 与 vec_docs DDL 一致（EMBEDDING_DIM）


def _vec() -> list[float]:
    return [1.0] + [0.0] * (DIM - 1)


class _Scripted:
    """所有文本映射同一向量：向量通道对全体 doc 等距——补充行是否被
    历史过滤全由 SQL 范围决定（这正是本测试要锁的）。"""

    def embed_query(self, text: str) -> list[float]:
        return _vec()

    def embed_texts(self, texts):
        return [_vec() for _ in texts]

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="scripted", model_name="scope-test", dim=DIM)


def _mkdb(tmp_path):
    conn = init_db(tmp_path / "catalog.sqlite")
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES ('r1', 'web', 'ex.com/a', NULL, 'article')"
    )
    for cid, when in (("c-old", "2026-10-01T00:00:00.000Z"), ("c-new", "2026-10-02T00:00:00.000Z")):
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES (?, 'r1', 'https://ex.com/a', ?, 'public',"
            " 'full_text', 'objects/r1/captures/'||?)",
            (cid, when, cid),
        )
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES ('d-old', 'c-old', 0, NULL, NULL, '历史版本独有句')"
    )
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES ('d-new', 'c-new', 0, NULL, NULL, '当前版本正文句')"
    )
    conn.commit()
    return conn


class TestKeywordScope:
    def test_default_excludes_old_capture(self, tmp_path):
        conn = _mkdb(tmp_path)
        try:
            outcome = search_keyword(conn, "历史版本独有句")
            assert outcome.hits == ()
            assert outcome.total == 0
        finally:
            conn.close()

    def test_include_history_finds_old(self, tmp_path):
        conn = _mkdb(tmp_path)
        try:
            outcome = search_keyword(conn, "历史版本独有句", include_history=True)
            assert [h.doc_id for h in outcome.hits] == ["d-old"]
        finally:
            conn.close()


class TestHybridVecSupplementScope:
    @pytest.fixture
    def vecdb(self, tmp_path):
        conn = _mkdb(tmp_path)
        # 建向量表并灌两行（doc_id 对齐 documents）
        from siftark.search import vecindex

        try:
            vecindex.load_vec_extension(conn)
        except Exception:
            pytest.skip("本环境无 sqlite-vec（降级路径已在别处覆盖）")
        vecindex.ensure_vec_table(conn)
        conn.execute("DELETE FROM vec_docs")
        vec_json = json.dumps(_vec())
        conn.execute("INSERT INTO vec_docs (doc_id, embedding) VALUES ('d-old', ?)", (vec_json,))
        conn.execute("INSERT INTO vec_docs (doc_id, embedding) VALUES ('d-new', ?)", (vec_json,))
        conn.commit()
        return conn

    def test_default_supplement_excludes_history(self, vecdb):
        """P1 核心：默认检索的向量补充行不得来自旧 capture（即使向量等距
        全体召回，范围 SQL 也必须把 d-old 剔掉）。"""
        try:
            outcome = search_hybrid(vecdb, "完全无关的查询词组xyz", embedder=_Scripted())
            doc_ids = {h.doc_id for h in outcome.hits if h.doc_id is not None}
            assert "d-old" not in doc_ids, f"历史版本漏进默认检索: {doc_ids}"
        finally:
            vecdb.close()

    def test_include_history_supplement_admits_old(self, vecdb):
        try:
            outcome = search_hybrid(
                vecdb, "完全无关的查询词组xyz", embedder=_Scripted(), include_history=True
            )
            doc_ids = {h.doc_id for h in outcome.hits if h.doc_id is not None}
            assert "d-old" in doc_ids
        finally:
            vecdb.close()
