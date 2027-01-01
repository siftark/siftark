"""派生集合管理（R03-T02，契约 §1.2/§4.4）：legacy 收编、current 翻转、
历史 doc_id 解析、当前集合过滤语义。"""

from __future__ import annotations

import sqlite3

import pytest

from siftark.catalog import init_db
from siftark.contracts import DerivationKind
from siftark.service.derivations import (
    current_derivation,
    current_doc_ids,
    legacy_row_count,
    list_derivations,
    new_derivation,
    resolve_doc,
)


@pytest.fixture
def conn(cfg) -> sqlite3.Connection:
    cfg.library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(cfg.catalog_path)
    yield conn
    conn.close()


@pytest.fixture
def seeded(seed) -> tuple[str, str, list[str]]:
    rid, cid = "RID-DRV-1", "CID-DRV-1"
    doc_ids = seed(
        resource_id=rid,
        capture_id=cid,
        title="标题行",
        paragraphs=["第一段正文", "第二段正文"],
    )
    return rid, cid, doc_ids


class TestLegacySemantics:
    def test_never_re_derived_null_rows_are_current(self, conn, seeded):
        _rid, _cid, doc_ids = seeded
        assert current_derivation(conn, _cid, "extraction") is None
        assert legacy_row_count(conn, _cid) == 3  # title + 2 段全 NULL
        assert set(current_doc_ids(conn, _cid)) == set(doc_ids)  # NULL=当前
        for doc_id in doc_ids:
            doc = resolve_doc(conn, doc_id)
            assert doc is not None and doc.current is True

    def test_resolve_missing_doc_returns_none(self, conn, seeded):
        assert resolve_doc(conn, "0" * 26) is None


class TestReDerivation:
    def test_first_re_derivation_materializes_legacy(self, conn, seeded):
        _rid, cid, old_doc_ids = seeded
        conn.execute("BEGIN")
        new_set = new_derivation(conn, cid, DerivationKind.EXTRACTION, basis='{"h":1}')
        conn.commit()

        # legacy 集合物化（revision 1，非 current）+ 新集合 revision 2 current
        sets = list_derivations(conn, cid, "extraction")
        assert [(s["revision"], bool(s["is_current"])) for s in sets] == [(1, False), (2, True)]
        assert current_derivation(conn, cid, "extraction") == new_set
        assert legacy_row_count(conn, cid) == 0  # NULL 行全部收编

        # 旧 doc_id 仍可按主键解析（历史引用），但 current=False + revision=1
        for doc_id in old_doc_ids:
            doc = resolve_doc(conn, doc_id)
            assert doc is not None
            assert doc.current is False and doc.revision == 1
            assert doc.text  # 原文保留

        # 当前集合 = 新集合（无 documents 行时为空）
        assert current_doc_ids(conn, cid) == []

    def test_second_re_derivation_flips_only_current(self, conn, seeded):
        _rid, cid, _docs = seeded
        conn.execute("BEGIN")
        set_a = new_derivation(conn, cid, DerivationKind.EXTRACTION)
        conn.commit()
        conn.execute("BEGIN")
        set_b = new_derivation(conn, cid, DerivationKind.EXTRACTION)
        conn.commit()
        sets = list_derivations(conn, cid, "extraction")
        assert [(s["revision"], bool(s["is_current"])) for s in sets] == [
            (1, False), (2, False), (3, True),
        ]
        assert set_a != set_b

    def test_index_summary_kinds_do_not_adopt_documents(self, conn, seeded):
        _rid, cid, _docs = seeded
        conn.execute("BEGIN")
        new_derivation(conn, cid, DerivationKind.INDEX)
        new_derivation(conn, cid, DerivationKind.SUMMARY)
        conn.commit()
        # index/summary 集合不收编 documents（模块 docstring 语义）
        assert legacy_row_count(conn, cid) == 3
        assert list_derivations(conn, cid, "index")[0]["revision"] == 1
        assert list_derivations(conn, cid, "summary")[0]["revision"] == 1

    def test_unknown_kind_rejected(self, conn, seeded):
        _rid, cid, _docs = seeded
        with pytest.raises(ValueError, match="封闭集"):
            new_derivation(conn, cid, "transmogrify")


class TestContractWithExistingWriter:
    def test_new_rows_with_derivation_id_current(self, conn, seeded):
        """新写入路径（T07 接线后的形态）：行带 derivation_id → current 语义。"""
        from siftark.jobs.ulid import new_ulid as ulid

        _rid, cid, _docs = seeded
        conn.execute("BEGIN")
        new_set = new_derivation(conn, cid, DerivationKind.EXTRACTION)
        new_doc = ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text, kind, origin, derivation_id) VALUES (?, ?, 0, '新正文', 'paragraph', 'source', ?)",  # noqa: E501
            (new_doc, cid, new_set),
        )
        conn.commit()
        assert current_doc_ids(conn, cid) == [new_doc]
        doc = resolve_doc(conn, new_doc)
        assert doc is not None and doc.current is True and doc.revision == 2
