"""R03-T07：结构块 → documents 派生集合写入与重建不变量。

全部离线：tmp_path 临时库（init_db）、tests/fixtures/r03 冻结 HTML、
fake embedder（ScriptedProvider 模式，同 tests/service/test_indexing.py）、
零网络、零真实库根、零凭证。

验收口径（简报「验收」节 = V04 索引侧 / V18 / V29 前置）：

- 五独有词块（article-structured.html 经 extract_blocks）→ write_blocks →
  documents 行带 kind/section/meta；FTS trigram 命中每个独有词；
- 重建三态：同内容重跑零变化（same-basis 短路，doc_id 全复用、revision
  不涨）；改一段 → 该段新 doc_id、其余复用、旧 doc_id resolve 出
  current=False+旧文本；默认 current_doc_ids 只含新集合；
- origins 隔离：capture 含 source+asr+ocr 行，重转写（origins={'asr'}）→
  asr 行换新、source/ocr 行原 doc_id 保留且仍在当前集合；重做 OCR 同理
  不清转写；
- 向量索引只收当前集合（历史集合 doc_id 不进 vec_docs；孤儿向量全局清，
  不误删其他 capture 活向量）；
- 统计素材（T06 质量链）：write_blocks 返回 blocks == written+reused ==
  传入非空块数；
- 事务契约：write_blocks 只写不 commit（attach_note 同款）。

rebuild_invariants（简报任务 4）以「等价测试辅助」形态落地：本文件的
TestRebuildInvariants 类即三态不变量的机器可执行定义。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.contracts import ContentBlock
from siftark.extract import extract_blocks
from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingCaps, FakeEmbeddingProvider
from siftark.search.keyword import search_keyword
from siftark.service.derivations import (
    current_doc_ids,
    list_derivations,
    resolve_doc,
)
from siftark.service.indexing import (
    BlockWriteStats,
    index_capture_vector,
    summary_input_blocks,
    write_blocks,
    write_document_spans,
)

DIM = EMBEDDING_DIM

#: 冻结 fixture（V04 基线；与 tests/extract/conftest 同源，此处独立装载）
ARTICLE_HTML = (
    Path(__file__).resolve().parents[1] / "fixtures" / "r03" / "article-structured.html"
).read_text(encoding="utf-8")


class ScriptedProvider:
    """fake embedder（tests/search ScriptedProvider 模式；未登记文本回退
    sha256 确定向量，防 KeyError）。"""

    def __init__(self, mapping: dict[str, list[float]] | None = None) -> None:
        self._mapping = mapping or {}
        self._fallback = FakeEmbeddingProvider(dim=DIM)

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="scripted-test", model_name="hand-made", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._mapping.get(text) or self._fallback.embed_texts([text])[0] for text in texts]


# ---------------------------------------------------------------------------
# 夹具与造数
# ---------------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path: Path):
    c = init_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


def seed_capture(
    c: sqlite3.Connection,
    *,
    resource_id: str = "res-1",
    capture_id: str = "cap-1",
) -> None:
    """造一行 resources + captures（与 test_indexing.py 同形态）。"""
    c.execute("BEGIN")
    c.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, 'web', ?, NULL, 'article')",
        (resource_id, f"https://example.com/{resource_id}"),
    )
    c.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
        "access_state, adapter, coverage_mode, dir) "
        "VALUES (?, ?, ?, '2026-10-06T00:00:00Z', 'authenticated', 'web', 'full_text', ?)",
        (
            capture_id,
            resource_id,
            f"https://example.com/{resource_id}",
            f"objects/{resource_id}/captures/{capture_id}",
        ),
    )
    c.commit()


def block_rows(c: sqlite3.Connection, capture_id: str) -> list[sqlite3.Row]:
    """该 capture 全部 documents 行（含历史集合），按 ord 序。"""
    return c.execute(
        "SELECT doc_id, ord, text, kind, origin, section, anchor, meta, "
        "start_ms, end_ms, derivation_id FROM documents WHERE capture_id=? "
        "ORDER BY ord IS NULL, ord, doc_id",
        (capture_id,),
    ).fetchall()


def current_rows(c: sqlite3.Connection, capture_id: str) -> list[sqlite3.Row]:
    """当前集合行（derivations.current_doc_ids 的行形态伴生）。"""
    ids = set(current_doc_ids(c, capture_id))
    return [r for r in block_rows(c, capture_id) if r["doc_id"] in ids]


def hit_doc_ids(c: sqlite3.Connection, query: str) -> set[str]:
    outcome = search_keyword(c, query)
    return {h.doc_id for h in outcome.hits if h.doc_id is not None}


def mk(text: str, ord_: int, *, kind: str = "paragraph", **kwargs) -> ContentBlock:
    """测试块工厂：默认 paragraph + 稳定 anchor。"""
    kwargs.setdefault("anchor", f"b-{ord_:06d}")
    return ContentBlock(text=text, kind=kind, ord=ord_, **kwargs)


# ---------------------------------------------------------------------------
# 验收 1 + 5：五独有词块落库（kind/section/meta）+ FTS + 统计素材
# ---------------------------------------------------------------------------


class TestArticleStructured:
    def test_five_unique_words_blocks_and_fts(self, conn):
        """五独有词块（V04 基线 fixture）→ 行带 kind/section/meta，FTS
        trigram 命中每个独有词且命中行就是对应块。"""
        seed_capture(conn)
        blocks = extract_blocks(ARTICLE_HTML)
        assert len(blocks) == 7
        stats = write_blocks(conn, "cap-1", blocks)
        conn.commit()
        # 验收 5（T06 素材）：统计与传入块数一致，blocks == written + reused
        assert isinstance(stats, BlockWriteStats)
        assert stats.blocks == len(blocks) == stats.written + stats.reused
        assert stats.written == 7 and stats.reused == 0
        assert stats.no_op is False

        rows = {r["text"]: r for r in current_rows(conn, "cap-1")}
        # heading ×2（含 h1/h2 章节路径）
        assert rows["HEADING_UNIQUE_X7"]["kind"] == "heading"
        assert rows["SECTION_UNIQUE_K3"]["kind"] == "heading"
        # 章节路径含自身标题链（外→内）
        assert rows["SECTION_UNIQUE_K3"]["section"] == '["HEADING_UNIQUE_X7", "SECTION_UNIQUE_K3"]'
        # 代码块：section 嵌套路径
        code = rows["CODE_UNIQUE_Q9 = example_function()"]
        assert code["kind"] == "code_block"
        assert code["section"] == '["HEADING_UNIQUE_X7", "SECTION_UNIQUE_K3"]'
        assert code["anchor"] == "b-000003"
        # 表格行：meta.headers 与表头 JSON
        table = rows["TABLE_UNIQUE_V8 | 仅表格出现"]
        assert table["kind"] == "table_row"
        assert '"headers": ["指标", "说明"]' in table["meta"]
        # 列表项
        assert rows["LIST_UNIQUE_M4 列表专有内容"]["kind"] == "list_item"

        doc_ids = {r["doc_id"] for r in rows.values()}
        for word in (
            "HEADING_UNIQUE_X7",
            "SECTION_UNIQUE_K3",
            "CODE_UNIQUE_Q9",
            "TABLE_UNIQUE_V8",
            "LIST_UNIQUE_M4",
        ):
            hits = hit_doc_ids(conn, word)
            assert hits, f"FTS 未命中独有词: {word}"
            assert hits <= doc_ids
            hit_row = next(r for r in rows.values() if r["doc_id"] in hits)
            assert word in hit_row["text"]

    def test_fts_follows_insert_and_historical_row_remains(self, conn):
        """FTS 由 v2 触发器自动同步（验收 5 的验证面）：插入即命中；历史
        行保留在 FTS 中（当前集合过滤归 T08，不在本卡检索侧收口）。"""
        seed_capture(conn)
        blocks = extract_blocks(ARTICLE_HTML)
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        assert hit_doc_ids(conn, "TABLE_UNIQUE_V8")
        # 改写表格行 → 旧行留作历史（仍在 FTS），新行命中
        rebuilt = [
            (
                mk("TABLE_UNIQUE_V8 | 已改写", b.ord, kind=b.kind, section=b.section, meta=b.meta)
                if b.text.startswith("TABLE_UNIQUE_V8")
                else b
            )
            for b in blocks
        ]
        write_blocks(conn, "cap-1", rebuilt)
        conn.commit()
        assert hit_doc_ids(conn, "TABLE_UNIQUE_V8")  # 新旧行都含该词
        old_id = next(
            r["doc_id"] for r in block_rows(conn, "cap-1") if "已改写" not in r["text"]
            and r["text"].startswith("TABLE_UNIQUE_V8")
        )
        assert resolve_doc(conn, old_id).current is False  # 旧引用可读非当前


# ---------------------------------------------------------------------------
# 验收 2 + 任务 4：重建三态不变量（rebuild_invariants 的等价测试辅助）
# ---------------------------------------------------------------------------


class TestRebuildInvariants:
    def test_same_content_rerun_is_noop(self, conn):
        """同内容重跑零变化：same-basis 短路，doc_id 全复用、revision 不涨、
        derived_sets 不增行。"""
        seed_capture(conn)
        blocks = [mk("段落一", 0), mk("段落二", 1), mk("段落三", 2)]
        first = write_blocks(conn, "cap-1", blocks)
        conn.commit()
        ids_after_first = [r["doc_id"] for r in current_rows(conn, "cap-1")]
        sets_after_first = len(list_derivations(conn, "cap-1", "extraction"))

        second = write_blocks(conn, "cap-1", blocks)
        conn.commit()
        assert second.no_op is True
        assert second.written == 0
        assert second.reused == 3
        assert second.blocks == 3
        assert second.revision == first.revision  # 不涨
        assert second.derivation_id == first.derivation_id
        assert [r["doc_id"] for r in current_rows(conn, "cap-1")] == ids_after_first
        assert len(list_derivations(conn, "cap-1", "extraction")) == sets_after_first

    def test_same_content_same_declared_basis_is_noop(self, conn):
        """带声明 basis 的同内容重跑同样短路（basis 相同 + 内容哈希相同）。"""
        seed_capture(conn)
        blocks = [mk("正文甲", 0)]
        write_blocks(conn, "cap-1", blocks, basis='{"model":"flash","prompt":4}')
        conn.commit()
        again = write_blocks(conn, "cap-1", blocks, basis='{"model":"flash","prompt":4}')
        conn.commit()
        assert again.no_op is True

    def test_different_basis_same_content_bumps_revision_but_reuses_ids(self, conn):
        """basis 变化 = 重建条件变化：照常开新集合（revision+1），但内容
        未变 → doc_id 全复用。"""
        seed_capture(conn)
        blocks = [mk("稳定正文", 0), mk("第二段", 1)]
        first = write_blocks(conn, "cap-1", blocks)
        conn.commit()
        ids = [r["doc_id"] for r in current_rows(conn, "cap-1")]
        second = write_blocks(conn, "cap-1", blocks, basis='{"model":"flash-v5"}')
        conn.commit()
        assert second.no_op is False
        assert second.revision == first.revision + 1
        assert second.written == 0 and second.reused == 2
        assert [r["doc_id"] for r in current_rows(conn, "cap-1")] == ids

    def test_changed_block_new_doc_id_others_reused(self, conn):
        """改一段 → 该段新 doc_id、其余复用、旧 doc_id resolve 出
        current=False+旧文本；默认 current_doc_ids 只含新集合。"""
        seed_capture(conn)
        v1 = [mk("甲段原文", 0), mk("乙段原文", 1), mk("丙段原文", 2)]
        first = write_blocks(conn, "cap-1", v1)
        conn.commit()
        old_ids = {r["ord"]: r["doc_id"] for r in current_rows(conn, "cap-1")}
        old_乙 = old_ids[1]

        v2 = [mk("甲段原文", 0), mk("乙段已改写", 1), mk("丙段原文", 2)]
        stats = write_blocks(conn, "cap-1", v2)
        conn.commit()
        assert stats.revision == first.revision + 1
        assert stats.reused == 2 and stats.written == 1
        new_ids = {r["ord"]: r["doc_id"] for r in current_rows(conn, "cap-1")}
        assert new_ids[0] == old_ids[0]  # 文本未变 → 复用
        assert new_ids[2] == old_ids[2]
        assert new_ids[1] != old_乙  # 文本变化 → 新 doc_id（P11 语义）

        resolved = resolve_doc(conn, old_乙)
        assert resolved is not None
        assert resolved.current is False
        assert resolved.revision == first.revision
        assert resolved.text == "乙段原文"  # 旧文本保留

        # 默认 current_doc_ids 只含新集合（旧 doc_id 不在其中）
        assert set(current_doc_ids(conn, "cap-1")) == set(new_ids.values())
        # 拼接全文与新序列逐字一致（P11 回归：撞号防护）
        joined = "".join(r["text"] for r in current_rows(conn, "cap-1"))
        assert joined == "甲段原文乙段已改写丙段原文"

    def test_noop_skipped_when_on_disk_state_drifted(self, conn):
        """在库行数与指纹不吻合（行被外部删除）→ 不短路，照常重建补齐。"""
        seed_capture(conn)
        blocks = [mk("段一", 0), mk("段二", 1), mk("段三", 2)]
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        drifted = current_rows(conn, "cap-1")[1]["doc_id"]
        conn.execute("DELETE FROM documents WHERE doc_id=?", (drifted,))
        conn.commit()
        again = write_blocks(conn, "cap-1", blocks)
        conn.commit()
        assert again.no_op is False
        assert again.written == 1 and again.reused == 2
        assert len(current_rows(conn, "cap-1")) == 3

    def test_shrink_rewrite_current_view_exact_history_kept(self, conn):
        """缩短重写：当前视图精确等于新序列；被裁行留作历史可 resolve。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", [mk("旧一", 0), mk("旧二", 1), mk("旧三", 2), mk("旧四", 3)])
        conn.commit()
        old_all = [r["doc_id"] for r in current_rows(conn, "cap-1")]
        stats = write_blocks(conn, "cap-1", [mk("新一", 0), mk("新二", 1)])
        conn.commit()
        assert stats.written == 2 and stats.reused == 0
        cur = current_rows(conn, "cap-1")
        assert [r["text"] for r in cur] == ["新一", "新二"]
        # 全部旧行仍可按主键解析（current=False），未被删除
        for doc_id in old_all:
            resolved = resolve_doc(conn, doc_id)
            assert resolved is not None and resolved.current is False

    def test_first_write_materializes_legacy_empty_and_current_revision_2(self, conn):
        """首写形态（T02 冻结）：legacy 物化 revision 1（空，非 current）+
        本次集合 revision 2 current；行全部挂当前集合。"""
        seed_capture(conn)
        stats = write_blocks(conn, "cap-1", [mk("首写段", 0)])
        conn.commit()
        sets = list_derivations(conn, "cap-1", "extraction")
        assert [(s["revision"], bool(s["is_current"])) for s in sets] == [(1, False), (2, True)]
        assert stats.revision == 2
        row = current_rows(conn, "cap-1")[0]
        assert row["derivation_id"] == stats.derivation_id

    def test_legacy_null_rows_rebuild_reuses_matching_doc_ids(self, conn):
        """存量 legacy capture（write_document_spans 写的 NULL 行）首次走
        write_blocks：同 (ord, text) 行保 doc_id 迁入新集合（current=True），
        未命中行留 legacy 集合 revision 1 可解析。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["旧一", "旧二", "旧三"])
        legacy_ids = {r["ord"]: r["doc_id"] for r in block_rows(conn, "cap-1")}

        stats = write_blocks(conn, "cap-1", [mk("旧一", 0), mk("旧二", 1), mk("新三", 2)])
        conn.commit()
        assert stats.reused == 2 and stats.written == 1
        new_ids = {r["ord"]: r["doc_id"] for r in current_rows(conn, "cap-1")}
        assert new_ids[0] == legacy_ids[0] and new_ids[1] == legacy_ids[1]
        resolved = resolve_doc(conn, legacy_ids[2])
        assert resolved is not None
        assert resolved.current is False and resolved.revision == 1
        assert resolved.text == "旧三"


# ---------------------------------------------------------------------------
# 验收 3：origins 隔离（重转写不清 OCR/来源字幕，重做 OCR 不清转写）
# ---------------------------------------------------------------------------


def _mixed_blocks() -> list[ContentBlock]:
    """source ×2 + asr ×2 + ocr ×1 + user_note ×1 的混合当前集合。"""
    return [
        mk("来源正文第一段", 0),
        mk("来源正文第二段", 1),
        mk("转写第一句", 2, kind="timeline_event", origin="asr", start_ms=0, end_ms=1500),
        mk("转写第二句", 3, kind="timeline_event", origin="asr", start_ms=1500, end_ms=3000),
        mk("画面字幕OCR行", 4, kind="timeline_event", origin="ocr", start_ms=800, end_ms=900),
        mk("用户随看随批一句", 5, origin="user_note"),
    ]


class TestOriginsIsolation:
    def test_retranscribe_replaces_only_asr_rows(self, conn):
        """重转写（origins={'asr'}）：asr 行换新 doc_id；source/ocr/user_note
        行原 doc_id 保留且仍在当前集合。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", _mixed_blocks())
        conn.commit()
        before = {(r["origin"], r["ord"]): r["doc_id"] for r in current_rows(conn, "cap-1")}
        old_asr = [before[("asr", 2)], before[("asr", 3)]]

        new_asr = [
            mk("转写第一句重说版", 2, kind="timeline_event", origin="asr", start_ms=0, end_ms=1600),
            mk("转写第二句", 3, kind="timeline_event", origin="asr", start_ms=1600, end_ms=3200),
        ]
        stats = write_blocks(conn, "cap-1", new_asr, origins={"asr"})
        conn.commit()
        assert stats.blocks == 2
        assert stats.written == 1 and stats.reused == 1  # 第二句文本未变 → 复用
        assert stats.preserved == 4  # source×2 + ocr + user_note
        after = {(r["origin"], r["ord"]): r["doc_id"] for r in current_rows(conn, "cap-1")}
        # source/ocr/user_note 原封不动且仍在当前集合
        for key in ("source", "ocr", "user_note"):
            for k in [kk for kk in after if kk[0] == key]:
                assert after[k] == before[k]
        # asr：改写的换新 doc_id、未变的复用；旧 doc_id 变历史可解析
        assert after[("asr", 2)] != before[("asr", 2)]
        assert after[("asr", 3)] == before[("asr", 3)]
        resolved = resolve_doc(conn, old_asr[0])
        assert resolved is not None and resolved.current is False
        assert resolved.text == "转写第一句"
        # 当前集合行数 = source2 + ocr1 + note1 + asr2
        assert len(current_rows(conn, "cap-1")) == 6

    def test_redo_ocr_keeps_transcript(self, conn):
        """重做 OCR（origins={'ocr'}）：ocr 行换新；asr（含上一步的新转写）
        与 source 行原样保留在当前集合。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", _mixed_blocks())
        conn.commit()
        new_ocr = [
            mk(
                "画面字幕OCR重做行",
                4,
                kind="timeline_event",
                origin="ocr",
                start_ms=800,
                end_ms=950,
            ),
        ]
        stats = write_blocks(conn, "cap-1", new_ocr, origins={"ocr"})
        conn.commit()
        assert stats.preserved == 5  # source×2 + asr×2 + user_note 全保留
        origins_now = [r["origin"] for r in current_rows(conn, "cap-1")]
        assert origins_now.count("asr") == 2  # 转写未被清空
        assert [r["text"] for r in current_rows(conn, "cap-1") if r["origin"] == "ocr"] == [
            "画面字幕OCR重做行"
        ]

    def test_timecode_shift_reuses_doc_id_and_refreshes_position(self, conn):
        """时间码变化（文本未变）：保留 doc_id，原地刷新 start/end——引用
        稳定且定位跟随版本（spans 语义在 blocks 路径的延续）。"""
        seed_capture(conn)
        write_blocks(
            conn,
            "cap-1",
            [mk("同一句话", 0, kind="timeline_event", origin="asr", start_ms=0, end_ms=100)],
        )
        conn.commit()
        doc_id = current_rows(conn, "cap-1")[0]["doc_id"]
        stats = write_blocks(
            conn,
            "cap-1",
            [mk("同一句话", 0, kind="timeline_event", origin="asr", start_ms=50, end_ms=120)],
            origins={"asr"},
        )
        conn.commit()
        assert stats.reused == 1 and stats.written == 0
        row = current_rows(conn, "cap-1")[0]
        assert row["doc_id"] == doc_id
        assert (row["start_ms"], row["end_ms"]) == (50, 120)

    def test_reuse_refreshes_block_columns(self, conn):
        """复用行块列刷新为新块值（kind/section/meta/anchor 跟随本次输入，
        仅 doc_id 与文本不变）。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", [mk("同一段文字", 0)])
        conn.commit()
        doc_id = current_rows(conn, "cap-1")[0]["doc_id"]
        stats = write_blocks(
            conn,
            "cap-1",
            [
                mk(
                    "同一段文字",
                    0,
                    kind="quote",
                    section=("引言",),
                    meta={"provenance_detail": "editorial"},
                    anchor="q-000000",
                )
            ],
        )
        conn.commit()
        assert stats.reused == 1
        row = current_rows(conn, "cap-1")[0]
        assert row["doc_id"] == doc_id
        assert row["kind"] == "quote"
        assert row["section"] == '["引言"]'
        assert row["anchor"] == "q-000000"
        assert "provenance_detail" in row["meta"]

    def test_new_block_collision_with_preserved_row_keeps_both(self, conn):
        """(ord, text) 撞上作用域外保留行：保留行不被吃掉（doc_id/origin
        不变），新行另立——作用域外行不参与复用匹配。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", _mixed_blocks())
        conn.commit()
        ocr_id = next(
            r["doc_id"] for r in current_rows(conn, "cap-1") if r["origin"] == "ocr"
        )
        # asr 重建传入与 OCR 行同 (ord=4, text) 的块
        stats = write_blocks(
            conn,
            "cap-1",
            [mk("画面字幕OCR行", 4, kind="timeline_event", origin="asr", start_ms=0, end_ms=10)],
            origins={"asr"},
        )
        conn.commit()
        assert stats.written == 1 and stats.reused == 0  # 不复用 OCR 行
        rows = current_rows(conn, "cap-1")
        ocr_row = next(r for r in rows if r["doc_id"] == ocr_id)
        assert ocr_row["origin"] == "ocr" and ocr_row["text"] == "画面字幕OCR行"
        assert sum(1 for r in rows if r["origin"] == "asr" and r["ord"] == 4) == 1

    def test_legacy_capture_retranscribe_preserves_legacy_rows(self, conn):
        """legacy capture（NULL 行，读作 source）上重转写：旧行原 doc_id
        迁入新集合仍是当前，新 asr 行另立（V29 真实前形态）。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["旧来源正文一", "旧来源正文二"])
        legacy_ids = [r["doc_id"] for r in block_rows(conn, "cap-1")]

        stats = write_blocks(
            conn,
            "cap-1",
            [mk("转写正文第一句", 5, kind="timeline_event", origin="asr", start_ms=0, end_ms=900)],
            origins={"asr"},
        )
        conn.commit()
        assert stats.preserved == 2 and stats.written == 1
        current = current_rows(conn, "cap-1")
        # 旧行原 doc_id 迁入新集合仍是当前（origin 列保持 NULL=source，不回填）
        kept = [r for r in current if r["doc_id"] in set(legacy_ids)]
        assert [r["doc_id"] for r in kept] == legacy_ids
        assert all(r["origin"] is None for r in kept)
        assert resolve_doc(conn, legacy_ids[0]).current is True  # 仍是当前
        assert [r["text"] for r in current if r["origin"] == "asr"] == ["转写正文第一句"]


# ---------------------------------------------------------------------------
# 验收 4：向量索引只收当前集合
# ---------------------------------------------------------------------------


class TestVectorCurrentSetOnly:
    def test_current_capture_does_not_bind_every_document_id(self, conn):
        seed_capture(conn)
        write_blocks(conn, "cap-1", [mk(f"段落 {i}", i) for i in range(65)])
        conn.commit()
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
        result = index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        assert result.state == "completed"
        assert result.indexed == 65

    def test_vector_only_indexes_current_set(self, conn):
        """构造历史集合后跑 index_capture_vector：vec_docs 只含当前集合
        doc_id，旧 doc_id 不在向量库（但 documents 中仍可 resolve）。"""
        seed_capture(conn)
        v1 = [mk("向量版本一段", 0), mk("向量版本二段", 1), mk("向量版本三段", 2)]
        write_blocks(conn, "cap-1", v1)
        conn.commit()
        first = index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        assert first.indexed == 3

        v2 = [mk("向量版本一段", 0), mk("向量版本二段改写", 1), mk("向量版本三段", 2)]
        write_blocks(conn, "cap-1", v2)
        conn.commit()
        stale = {
            r["doc_id"]
            for r in block_rows(conn, "cap-1")
            if r["text"] == "向量版本二段"
        }
        assert stale  # 旧行仍在 documents（历史引用）
        second = index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        assert second.indexed == 3  # 当前集合恰 3 行
        vec_ids = {
            r["doc_id"] for r in conn.execute("SELECT doc_id FROM vec_docs").fetchall()
        }
        assert vec_ids == set(current_doc_ids(conn, "cap-1"))
        assert not (vec_ids & stale)  # 旧 doc_id 不在向量库
        resolved = resolve_doc(conn, next(iter(stale)))
        assert resolved is not None and resolved.current is False  # 仍可解析

    def test_vector_purge_does_not_touch_other_captures(self, conn):
        """孤儿清理是全局的（doc_id 全库消失才删），不再误删其他 capture
        的活向量（原「NOT IN 本 capture documents」形态的修正回归）。"""
        seed_capture(conn, capture_id="cap-1")
        seed_capture(conn, resource_id="res-2", capture_id="cap-2")
        write_blocks(conn, "cap-1", [mk("甲资源段落", 0)])
        write_blocks(conn, "cap-2", [mk("乙资源段落", 0)])
        conn.commit()
        index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        index_capture_vector(conn, "cap-2", provider=ScriptedProvider())
        again = index_capture_vector(conn, "cap-2", provider=ScriptedProvider())
        assert again.state == "completed"
        vec_ids = {
            r["doc_id"] for r in conn.execute("SELECT doc_id FROM vec_docs").fetchall()
        }
        cap1_ids = set(current_doc_ids(conn, "cap-1"))
        assert cap1_ids  # 另一 capture 的活向量原样保留
        assert vec_ids >= cap1_ids

    def test_orphan_vectors_of_deleted_spans_purged(self, conn):
        """write_document_spans 物理删除路径的陈旧向量仍被清理（全局孤儿
        清理覆盖；与 test_indexing 既有验收互为补充）。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["旧版本段落一", "旧版本段落二"])
        index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        stale = {r["doc_id"] for r in block_rows(conn, "cap-1")}
        write_document_spans(conn, "cap-1", ["新版本段落唯一"])
        result = index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        assert result.state == "completed"
        remaining = {
            r["doc_id"] for r in conn.execute("SELECT doc_id FROM vec_docs").fetchall()
        }
        assert remaining == {r["doc_id"] for r in block_rows(conn, "cap-1")}
        assert not (remaining & stale)

    def test_empty_current_set_registers_no_job(self, conn):
        """当前集合为空（仅历史行）→ no_documents，不为历史行登记空任务。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", [mk("将被裁掉的段", 0)])
        conn.commit()
        index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        write_blocks(conn, "cap-1", [])  # 全量重写成空集合
        conn.commit()
        assert current_doc_ids(conn, "cap-1") == []
        assert len(block_rows(conn, "cap-1")) == 1  # 历史行仍在
        result = index_capture_vector(conn, "cap-1")
        assert result.registered is False
        assert result.reason == "no_documents"


# ---------------------------------------------------------------------------
# 任务 3：summary_input_blocks（T10 纯供给端）
# ---------------------------------------------------------------------------


class TestSummaryInputBlocks:
    def test_current_set_all_origins_in_ord_order(self, conn):
        """当前集合全量块按 ord 序返回，字段完整（含 kind/section/meta/
        时间码/derivation_id）；重建后历史行不再进入。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", _mixed_blocks())
        conn.commit()
        rows = summary_input_blocks(conn, "cap-1")
        assert [r["ord"] for r in rows] == [0, 1, 2, 3, 4, 5]
        assert [r["origin"] for r in rows] == [
            "source", "source", "asr", "asr", "ocr", "user_note",
        ]
        asr_row = rows[2]
        assert asr_row["kind"] == "timeline_event"
        assert (asr_row["start_ms"], asr_row["end_ms"]) == (0, 1500)
        assert asr_row["anchor"] == "b-000002"
        assert all(r["derivation_id"] for r in rows)

        write_blocks(conn, "cap-1", [mk("来源正文第一段", 0)], origins={"source"})
        conn.commit()
        rows2 = summary_input_blocks(conn, "cap-1")
        assert [r["text"] for r in rows2 if r["origin"] == "source"] == ["来源正文第一段"]
        assert len(rows2) == 5  # asr/ocr/note 保留 + source 重写后仍 1 行

    def test_no_budget_trimming_here(self, conn):
        """超 60000 字符不做分层裁剪（预算归 T10）——本函数纯供给。"""
        seed_capture(conn)
        blocks = [mk("字" * 4000, i) for i in range(16)]  # 64000 字符
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        rows = summary_input_blocks(conn, "cap-1")
        assert len(rows) == 16
        assert sum(len(r["text"]) for r in rows) == 64000

    def test_legacy_null_rows_are_current_input(self, conn):
        """从未重建的 capture（write_document_spans 的 NULL 行）也是合法
        摘要输入（NULL = capture 首次写入集合，等价 current）。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["旧正文一", "旧正文二"])
        rows = summary_input_blocks(conn, "cap-1")
        assert [r["text"] for r in rows] == ["旧正文一", "旧正文二"]
        assert all(r["derivation_id"] is None for r in rows)


# ---------------------------------------------------------------------------
# 事务契约与入参校验
# ---------------------------------------------------------------------------


class TestTransactionAndValidation:
    def test_write_blocks_does_not_commit(self, conn):
        """只写不 commit（attach_note 同款）：外层事务内写入后回滚 →
        documents 与 derived_sets 零残留。"""
        seed_capture(conn)
        conn.execute("BEGIN")
        write_blocks(conn, "cap-1", [mk("事务内段落", 0)])
        assert conn.in_transaction  # 未替调用方提交
        conn.rollback()
        assert len(block_rows(conn, "cap-1")) == 0
        assert list_derivations(conn, "cap-1", "extraction") == []

    def test_unknown_capture_raises(self, conn):
        from siftark.service.indexing import UnknownCapture

        with pytest.raises(UnknownCapture):
            write_blocks(conn, "no-such-capture", [mk("段落", 0)])

    def test_non_content_block_rejected(self, conn):
        seed_capture(conn)
        with pytest.raises(TypeError, match="ContentBlock"):
            write_blocks(conn, "cap-1", ["纯字符串段落"])  # type: ignore[list-item]

    def test_unknown_kind_rejected(self, conn):
        seed_capture(conn)
        bad = ContentBlock(text="x", kind="weird", ord=0)
        with pytest.raises(ValueError, match="封闭集"):
            write_blocks(conn, "cap-1", [bad])

    def test_unknown_origin_rejected(self, conn):
        seed_capture(conn)
        bad = ContentBlock(text="x", kind="paragraph", origin="alien", ord=0)
        with pytest.raises(ValueError, match="封闭集"):
            write_blocks(conn, "cap-1", [bad])

    def test_unknown_scope_origin_rejected(self, conn):
        seed_capture(conn)
        with pytest.raises(ValueError, match="封闭集"):
            write_blocks(conn, "cap-1", [mk("x", 0)], origins={"nope"})

    def test_block_outside_scope_rejected(self, conn):
        """作用域外出现块 origin → ValueError（防调用方想替换 source 却被
        静默忽略）。"""
        seed_capture(conn)
        with pytest.raises(ValueError, match="作用域外"):
            write_blocks(conn, "cap-1", [mk("来源段", 0)], origins={"asr"})

    def test_blank_blocks_skipped(self, conn):
        """空白块跳过不写行；ord 由块自带，保留其余块的原位。"""
        seed_capture(conn)
        stats = write_blocks(conn, "cap-1", [mk("实块", 0), ContentBlock(text="  \n ", kind="paragraph", ord=1), mk("尾块", 2)])  # noqa: E501
        conn.commit()
        assert stats.blocks == 2
        assert [(r["ord"], r["text"]) for r in current_rows(conn, "cap-1")] == [
            (0, "实块"),
            (2, "尾块"),
        ]

    def test_empty_block_list_writes_empty_current_set(self, conn):
        """空序列 = 全量重写成空集合（提取一无所获的如实形态），不是错误。"""
        seed_capture(conn)
        stats = write_blocks(conn, "cap-1", [])
        conn.commit()
        assert stats.blocks == 0 and stats.written == 0 and stats.reused == 0
        assert current_doc_ids(conn, "cap-1") == []
        again = write_blocks(conn, "cap-1", [])
        conn.commit()
        assert again.no_op is True  # 空集合同内容重跑同样短路
