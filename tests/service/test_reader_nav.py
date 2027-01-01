"""R03-T11：阅读目录、邻接上下文与历史定位（reader_nav）。

全部离线：tmp_path 临时库（init_db）、程序化构造长文 fixture（200+ 块）、
零网络、零真实库根、零凭证。

验收口径（简报「验收」节 = V11 阅读侧 / V18 / V19 阅读部分）：

- 长文（200+ 块）：outline 树正确（路径/计数/首块定位）；read_range
  首页/中间/末页不漏不重；section 过滤限定范围；around 邻接首尾有界
  （不越界负索引）；
- 重抓→重索引（构造两代集合）：旧 doc_id 的 resolve/adjacent/span_detail
  仍指旧文本且 current=False；新集合 outline 只含新块；
- span_detail 字段超集（含时间码块 start/end/timecode_precision 从 meta
  提取）；与 orchestrator.SpanResult 字段名逐一对照锁定；
- doc_id 不存在 → LookupError 消息含 id 前缀（脱敏）；
- 恶意 HTML：块 text 以数据形态原样直出（无任何转义/拼接/注入面）。

预算纪律（契约 §8）：limit 1..50、邻接 0..10 块/侧，越界 ValueError
（不静默夹取）——与 search.retrieval 的 limit 校验同形态。
"""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.contracts import ContentBlock
from siftark.service.derivations import resolve_doc
from siftark.service.indexing import write_blocks, write_document_spans
from siftark.service.orchestrator import SpanResult
from siftark.service.reader_nav import (
    AdjacentPage,
    Outline,
    OutlineSection,
    Page,
    ReaderBlock,
    SpanDetail,
    adjacent,
    outline,
    read_range,
    span_detail,
)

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
    """造一行 resources + captures（与 test_indexing_blocks 同形态）。"""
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


def mk(text: str, ord_: int, *, kind: str = "paragraph", **kwargs) -> ContentBlock:
    """测试块工厂：默认 paragraph + 稳定 anchor（extract.finalize 形态）。"""
    kwargs.setdefault("anchor", f"b-{ord_:06d}")
    return ContentBlock(text=text, kind=kind, ord=ord_, **kwargs)


def long_article_blocks() -> list[ContentBlock]:
    """长文 fixture（V18/V19 阅读侧）：3 章共 205 块，含嵌套子节、表格、
    代码、列表与无章节引言——结构断言的期望值与本函数一一对应。"""
    blocks: list[ContentBlock] = []

    def add(text: str, kind: str = "paragraph", section: tuple[str, ...] = (), **kw) -> None:
        blocks.append(mk(text, len(blocks), kind=kind, section=section, **kw))

    # 引言（无章节，只进 flat 计数）：11 块——第一章 heading 落在 ord 11
    for i in range(11):
        add(f"INTRO_PLAIN_P{i} 引言段落")
    # 第一章：heading + 70 段
    add("第一章 起源", kind="heading", section=("第一章 起源",))
    for i in range(70):
        add(f"CH1_PARA_{i} 第一章正文", section=("第一章 起源",))
    # 第二章：heading + 35 段 + 子节 2.1（heading + 35 段）
    add("第二章 演进", kind="heading", section=("第二章 演进",))
    for i in range(35):
        add(f"CH2_PARA_{i} 第二章正文", section=("第二章 演进",))
    add("2.1 关键转折", kind="heading", section=("第二章 演进", "2.1 关键转折"))
    for i in range(35):
        add(
            f"CH2_SUB_PARA_{i} 子节正文",
            section=("第二章 演进", "2.1 关键转折"),
        )
    # 第三章：heading + 46 段 + 表格行 + 代码块 + 2 列表项
    add("第三章 实践", kind="heading", section=("第三章 实践",))
    for i in range(46):
        add(f"CH3_PARA_{i} 第三章正文", section=("第三章 实践",))
    add(
        "TABLE_ROW_R1 指标 | 数值",
        kind="table_row",
        section=("第三章 实践",),
        meta={"headers": ["指标", "数值"]},
    )
    add(
        "CODE_SNIPPET_Z9 print('hello')",
        kind="code_block",
        section=("第三章 实践",),
        meta={"language": "python"},
    )
    add("LIST_ITEM_L1 列表一", kind="list_item", section=("第三章 实践",))
    add("LIST_ITEM_L2 列表二", kind="list_item", section=("第三章 实践",))
    return blocks


def doc_by_text(c: sqlite3.Connection, capture_id: str, needle: str) -> str:
    """按独有词取 doc_id（当前集合行；多命中即测试写错 fixture）。"""
    rows = c.execute(
        "SELECT doc_id, text FROM documents WHERE capture_id=? AND text LIKE ?",
        (capture_id, f"%{needle}%"),
    ).fetchall()
    matches = [r["doc_id"] for r in rows if needle in r["text"]]
    assert len(matches) == 1, f"fixture 独有词 {needle!r} 命中 {len(matches)} 行"
    return matches[0]


# ---------------------------------------------------------------------------
# outline：分节目录
# ---------------------------------------------------------------------------


class TestOutline:
    def test_long_article_tree(self, conn):
        """200+ 块长文 → outline 树正确：根/嵌套/直接与子树计数/kind 计数/
        首块 doc_id+anchor。"""
        seed_capture(conn)
        blocks = long_article_blocks()
        assert len(blocks) == 205  # 长文门槛（V18/V19 阅读侧 fixture）
        write_blocks(conn, "cap-1", blocks)
        conn.commit()

        result = outline(conn, "cap-1")
        assert isinstance(result, Outline)
        assert result.capture_id == "cap-1"
        assert result.resource_id == "res-1"
        assert result.flat_blocks_count == 205
        assert [s.title for s in result.sections] == ["第一章 起源", "第二章 演进", "第三章 实践"]

        ch1, ch2, ch3 = result.sections
        # 第一章：直接 71 块（heading + 70 段），无子节
        assert ch1.path == ("第一章 起源",)
        assert ch1.block_count == 71
        assert ch1.subtree_block_count == 71
        assert ch1.children == ()
        assert ch1.kinds == {"heading": 1, "paragraph": 70}
        assert ch1.first_doc_id == doc_by_text(conn, "cap-1", "第一章 起源")
        assert ch1.first_anchor == "b-000011"  # 引言 11 块之后的第一个块

        # 第二章：直接 36（heading+35），子节 2.1 有 36（heading+35）→ 子树 72
        assert ch2.block_count == 36
        assert ch2.subtree_block_count == 72
        (sub,) = ch2.children
        assert isinstance(sub, OutlineSection)
        assert sub.path == ("第二章 演进", "2.1 关键转折")
        assert sub.block_count == sub.subtree_block_count == 36
        assert sub.kinds == {"heading": 1, "paragraph": 35}
        assert sub.children == ()
        assert sub.first_doc_id == doc_by_text(conn, "cap-1", "2.1 关键转折")
        # 父节点首块 = 子树首个块（第二章 heading），不是子节首块
        assert ch2.first_doc_id == doc_by_text(conn, "cap-1", "第二章 演进")

        # 第三章：直接 51 = heading+46 段+表格+代码+2 列表；kind 计数含结构块
        assert ch3.block_count == ch3.subtree_block_count == 51
        assert ch3.kinds == {
            "heading": 1,
            "paragraph": 46,
            "table_row": 1,
            "code_block": 1,
            "list_item": 2,
        }

    def test_empty_capture_yields_empty_outline(self, conn):
        """空正文 → 空目录非异常（flat=0，sections=()）。"""
        seed_capture(conn)
        result = outline(conn, "cap-1")
        assert result.sections == ()
        assert result.flat_blocks_count == 0

    def test_capture_without_sections_only_flat_count(self, conn):
        """无章节信息的长文（旧 spans 形态）→ sections 空，flat 计数完整。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", [f"PLAIN_PARA_{i}" for i in range(30)])
        conn.commit()
        result = outline(conn, "cap-1")
        assert result.sections == ()
        assert result.flat_blocks_count == 30

    def test_unknown_capture_raises_lookuperror_with_prefix(self, conn):
        seed_capture(conn)
        missing_capture = "cap-99999999"
        with pytest.raises(LookupError, match=f"capture 不存在: {missing_capture[:8]}…"):
            outline(conn, missing_capture)

    def test_outline_reads_current_set_only_after_rebuild(self, conn):
        """重抓重建后：outline 只含新集合块（历史块不出现在目录）。"""
        seed_capture(conn)
        blocks = long_article_blocks()
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        old_intro = doc_by_text(conn, "cap-1", "INTRO_PLAIN_P0")
        rebuilt = [
            mk(
                "INTRO_PLAIN_P0 引言段落【改写为新版】",
                b.ord,
                kind=b.kind,
                section=b.section,
                meta=b.meta,
            )
            if b.text.startswith("INTRO_PLAIN_P0")
            else b
            for b in blocks
        ]
        write_blocks(conn, "cap-1", rebuilt)
        conn.commit()
        result = outline(conn, "cap-1")
        # 计数不漂移（同块数重建），旧 intro 块不在当前集合 → 目录首块指向新块
        assert result.flat_blocks_count == 205
        first_intro = resolve_doc(conn, old_intro)
        assert first_intro is not None and first_intro.current is False


# ---------------------------------------------------------------------------
# read_range：有界分页 / section 过滤 / 邻接窗口
# ---------------------------------------------------------------------------


class TestReadRangePaging:
    def test_full_pagination_no_gap_no_dup(self, conn):
        """首页/中间/末页经 next_start_doc_id 连续翻完：不漏不重，按序
        拼接与写入序列逐字一致（P11 教训的阅读侧锁定）。"""
        seed_capture(conn)
        blocks = long_article_blocks()
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        collected: list[str] = []
        next_start: str | None = None
        pages = 0
        while True:
            page = read_range(conn, "cap-1", limit=50, start_doc_id=next_start)
            assert isinstance(page, Page)
            assert page.total == 205
            assert len(page.blocks) <= 50
            assert all(isinstance(b, ReaderBlock) for b in page.blocks)
            collected.extend(b.text for b in page.blocks)
            pages += 1
            if not page.has_more:
                assert page.next_start_doc_id is None
                break
            assert page.next_start_doc_id is not None
            next_start = page.next_start_doc_id
        assert pages == 5  # 50×4 + 5
        assert collected == [b.text for b in blocks]  # 不漏不重 + 序一致
        first_page = read_range(conn, "cap-1", limit=50)
        doc_ids = [b.doc_id for b in first_page.blocks]
        assert len(set(doc_ids)) == len(doc_ids)

    def test_middle_and_tail_pages(self, conn):
        """中间页从锚起读（含）；末页尾锚 → 单块且 has_more=False。"""
        seed_capture(conn)
        blocks = long_article_blocks()
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        middle_doc = doc_by_text(conn, "cap-1", "CH2_PARA_10")
        page = read_range(conn, "cap-1", start_doc_id=middle_doc, limit=10)
        assert page.blocks[0].text == "CH2_PARA_10 第二章正文"
        assert page.blocks[0].doc_id == middle_doc
        # ord：引言 11 + 第一章 71 = 82（第二章 heading），CH2_PARA_10 → 93
        assert [b.text for b in page.blocks] == [b.text for b in blocks[93:103]]
        assert page.has_more is True
        assert page.next_start_doc_id is not None

        tail_doc = doc_by_text(conn, "cap-1", "LIST_ITEM_L2")
        tail = read_range(conn, "cap-1", start_doc_id=tail_doc, limit=20)
        assert [b.text for b in tail.blocks] == ["LIST_ITEM_L2 列表二"]
        assert tail.has_more is False
        assert tail.next_start_doc_id is None

    def test_limit_validation(self, conn):
        seed_capture(conn)
        for bad in (0, 51, -1, 3.5, True, None):
            with pytest.raises(ValueError, match="limit"):
                read_range(conn, "cap-1", limit=bad)
        assert len(read_range(conn, "cap-1", limit=50).blocks) == 0  # 50 合法（空集合）

    def test_empty_capture_returns_empty_page(self, conn):
        seed_capture(conn)
        page = read_range(conn, "cap-1")
        assert page.blocks == ()
        assert page.total == 0 and page.has_more is False

    def test_unknown_capture(self, conn):
        seed_capture(conn)
        with pytest.raises(LookupError, match="capture 不存在"):
            read_range(conn, "cap-404")


class TestReadRangeSection:
    def test_section_filter_prefix_match_includes_subsections(self, conn):
        """section 过滤限定范围：前缀匹配含子节——第二章范围 = heading+35段
        + 子节 36 块 = 72，且范围外块绝不混入（翻页读完整节）。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        next_start: str | None = None
        texts: list[str] = []
        while True:
            page = read_range(
                conn, "cap-1", section=("第二章 演进",), limit=50, start_doc_id=next_start
            )
            assert page.total == 72
            texts.extend(b.text for b in page.blocks)
            if not page.has_more:
                break
            next_start = page.next_start_doc_id
        assert len(texts) == 72
        allowed_heads = ("CH2_PARA_", "CH2_SUB", "第二章 演进", "2.1 关键转折")
        assert all(t.startswith(allowed_heads) for t in texts)
        assert any(t.startswith("CH2_SUB_PARA_0") for t in texts)  # 子节内容在内
        assert not any(t.startswith(("INTRO", "CH1_", "CH3_")) for t in texts)

        # 子节精确范围：只 2.1 的 36 块
        sub = read_range(conn, "cap-1", section=("第二章 演进", "2.1 关键转折"))
        assert sub.total == 36
        assert all(("2.1" in b.text or b.text.startswith("CH2_SUB")) for b in sub.blocks)

    def test_section_param_forms(self, conn):
        """section 入参三形态：JSON 数组串 / 单层名 / 序列，同一范围。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        by_tuple = read_range(conn, "cap-1", section=("第三章 实践",))
        by_json = read_range(conn, "cap-1", section='["第三章 实践"]')
        by_name = read_range(conn, "cap-1", section="第三章 实践")
        assert by_tuple.total == by_json.total == by_name.total == 51

    def test_section_unknown_matches_nothing(self, conn):
        """未知章节 → 空页（total=0），如实返回非异常。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        page = read_range(conn, "cap-1", section="不存在的章节")
        assert page.blocks == () and page.total == 0 and page.has_more is False

    def test_section_invalid_params(self, conn):
        seed_capture(conn)
        for bad in ("", (), [], "[]"):
            with pytest.raises(ValueError, match="section"):
                read_range(conn, "cap-1", section=bad)

    def test_section_pagination_within_scope(self, conn):
        """section 范围内翻页：total 恒 72，翻完恰好 72 块不漏不重。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        seen: list[str] = []
        next_start = None
        while True:
            page = read_range(
                conn, "cap-1", section=("第二章 演进",), limit=30, start_doc_id=next_start
            )
            assert page.total == 72
            seen.extend(b.text for b in page.blocks)
            if not page.has_more:
                break
            next_start = page.next_start_doc_id
        assert len(seen) == 72 and len(set(seen)) == 72


class TestReadRangeAround:
    def test_around_window_and_continuation(self, conn):
        """around 窗口：锚含在内 ±N；窗口后有剩余 → 续读锚点。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        anchor = doc_by_text(conn, "cap-1", "CH2_PARA_10")
        page = read_range(conn, "cap-1", start_doc_id=anchor, limit=50, before=3, after=3)
        texts = [b.text for b in page.blocks]
        assert len(texts) == 7
        assert texts[3] == "CH2_PARA_10 第二章正文"  # 锚居中
        assert [t.split()[0] for t in texts] == [
            "CH2_PARA_7",
            "CH2_PARA_8",
            "CH2_PARA_9",
            "CH2_PARA_10",
            "CH2_PARA_11",
            "CH2_PARA_12",
            "CH2_PARA_13",
        ]
        assert page.total == 205
        assert page.has_more is True
        assert page.next_start_doc_id is not None
        follow = read_range(conn, "cap-1", start_doc_id=page.next_start_doc_id)
        assert follow.blocks[0].text == "CH2_PARA_14 第二章正文"

    def test_around_at_head_and_tail_no_negative_index(self, conn):
        """首尾有界：集合头锚 before=10 → 窗口从块 0 起（无负索引/空洞）；
        尾锚 after=10 → 窗口收在末块。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        head = read_range(conn, "cap-1", start_doc_id=None, limit=1)
        head_doc = head.blocks[0].doc_id
        at_head = read_range(conn, "cap-1", start_doc_id=head_doc, before=10, after=2)
        assert [b.text for b in at_head.blocks] == [
            b.text for b in read_range(conn, "cap-1", limit=3).blocks
        ]
        assert at_head.blocks[0].text == "INTRO_PLAIN_P0 引言段落"

        tail_doc = doc_by_text(conn, "cap-1", "LIST_ITEM_L2")
        at_tail = read_range(conn, "cap-1", start_doc_id=tail_doc, before=10, after=10)
        assert len(at_tail.blocks) == 11  # 10 前 + 锚（后无块，自然收窄）
        assert at_tail.blocks[-1].text == "LIST_ITEM_L2 列表二"
        assert at_tail.has_more is False and at_tail.next_start_doc_id is None

    def test_around_validation(self, conn):
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        anchor = doc_by_text(conn, "cap-1", "CH1_PARA_0")
        for bad_before, bad_after in ((11, 0), (0, 11), (-1, 0), (0, -3), (True, 0)):
            with pytest.raises(ValueError, match=r"before|after"):
                read_range(conn, "cap-1", start_doc_id=anchor, before=bad_before, after=bad_after)
        with pytest.raises(ValueError, match="start_doc_id"):
            read_range(conn, "cap-1", before=1)
        # 10/10 = 上限合法：窗口 ≤21 块（契约 §8 邻接 ≤10 块/侧）；
        # 用中部锚（ord 93）避免头部收窄
        mid = doc_by_text(conn, "cap-1", "CH2_PARA_10")
        window = read_range(conn, "cap-1", start_doc_id=mid, before=10, after=10)
        assert len(window.blocks) == 21


class TestReadRangeAnchorDiscipline:
    def test_historical_anchor_rejected_not_fallback(self, conn):
        """历史 doc_id 作锚 → LookupError（历史导航指路 adjacent），绝不
        静默回退到当前集合从头读。"""
        seed_capture(conn)
        blocks = long_article_blocks()
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        old_doc = doc_by_text(conn, "cap-1", "CH2_PARA_10")
        rebuilt = [
            mk("CH2_PARA_10 第二章正文【新版】", b.ord, kind=b.kind, section=b.section, meta=b.meta)
            if b.text.startswith("CH2_PARA_10")
            else b
            for b in blocks
        ]
        write_blocks(conn, "cap-1", rebuilt)
        conn.commit()
        with pytest.raises(LookupError, match="历史集合"):
            read_range(conn, "cap-1", start_doc_id=old_doc)
        with pytest.raises(LookupError, match="历史集合"):
            read_range(conn, "cap-1", start_doc_id=old_doc, before=2, after=2)

    def test_anchor_of_other_capture_rejected(self, conn):
        seed_capture(conn, resource_id="res-1", capture_id="cap-1")
        seed_capture(conn, resource_id="res-2", capture_id="cap-2")
        write_blocks(conn, "cap-1", long_article_blocks())
        write_blocks(conn, "cap-2", [mk("OTHER_CAPTURE_BLOCK 唯一块", 0)])
        conn.commit()
        other = doc_by_text(conn, "cap-2", "OTHER_CAPTURE_BLOCK")
        with pytest.raises(LookupError, match="其他 capture"):
            read_range(conn, "cap-1", start_doc_id=other)

    def test_anchor_nonexistent_rejected_with_prefix(self, conn):
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        missing = "01J8DOESNOTEXIST0000000000000"
        with pytest.raises(LookupError, match=f"doc_id 不存在: {missing[:8]}…"):
            read_range(conn, "cap-1", start_doc_id=missing)

    def test_anchor_current_but_outside_section_scope(self, conn):
        """锚在当前集合但不在 section 范围 → LookupError（范围不符）。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        ch1_doc = doc_by_text(conn, "cap-1", "CH1_PARA_0")
        with pytest.raises(LookupError, match="section 范围"):
            read_range(conn, "cap-1", section=("第三章 实践",), start_doc_id=ch1_doc)

    def test_block_fields_full_fidelity(self, conn):
        """块全字段 + provenance（§4.4 统一携带）：kind/origin/section/
        anchor/meta/时间码解析态随行返回（表格 headers / 代码 language）。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        next_start: str | None = None
        collected: list[ReaderBlock] = []
        while True:
            page = read_range(
                conn, "cap-1", section=("第三章 实践",), limit=50, start_doc_id=next_start
            )
            collected.extend(page.blocks)
            if not page.has_more:
                break
            next_start = page.next_start_doc_id
        assert len(collected) == 51
        by_text = {b.text: b for b in collected}
        table = by_text["TABLE_ROW_R1 指标 | 数值"]
        assert table.kind == "table_row"
        assert table.meta == {"headers": ["指标", "数值"]}
        code = by_text["CODE_SNIPPET_Z9 print('hello')"]
        assert code.kind == "code_block"
        assert code.meta == {"language": "python"}
        intro = read_range(conn, "cap-1").blocks[0]
        assert intro.submitted_url == "https://example.com/res-1"
        assert intro.captured_at == "2026-10-06T00:00:00Z"
        assert intro.current is True
        assert intro.timecode_precision is None
        assert intro.start_ms is None and intro.end_ms is None
        heading = by_text[next(t for t in by_text if t.startswith("第三章"))]
        assert heading.kind == "heading"
        assert heading.section == ("第三章 实践",)

    def test_legacy_spans_rows_normalized(self, conn):
        """旧 write_document_spans 行（块列全 NULL）：读取按 legacy 口径
        kind=paragraph / origin=source / revision=None / current=True。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["LEGACY_A 第一段", "LEGACY_B 第二段"])
        conn.commit()
        page = read_range(conn, "cap-1")
        assert [b.text for b in page.blocks] == ["LEGACY_A 第一段", "LEGACY_B 第二段"]
        first = page.blocks[0]
        assert first.kind == "paragraph" and first.origin == "source"
        assert first.section == () and first.meta == {} and first.anchor is None
        assert first.current is True and first.revision is None


# ---------------------------------------------------------------------------
# adjacent + 两代集合的历史定位
# ---------------------------------------------------------------------------


class TestAdjacentHistory:
    @pytest.fixture
    def two_generations(self, conn):
        """两代集合 fixture（部分改写形态）：gen-1 长文写入后改写 3 块再重建
        （gen-2）。T07 doc_id 复用语义下，**旧集合只保留被替换的 3 行**
        （未变行按原 doc_id 迁入新集合）——历史集合是差分形态。"""
        seed_capture(conn)
        blocks = long_article_blocks()
        stats1 = write_blocks(conn, "cap-1", blocks)
        conn.commit()
        old_ids = {
            "CH2_PARA_10": doc_by_text(conn, "cap-1", "CH2_PARA_10"),
            "CH2_PARA_9": doc_by_text(conn, "cap-1", "CH2_PARA_9"),
            "CH2_PARA_11": doc_by_text(conn, "cap-1", "CH2_PARA_11"),
        }
        rebuilt = [
            mk(f"{b.text}【新版】", b.ord, kind=b.kind, section=b.section, meta=b.meta)
            if b.text.split()[0] in {"CH2_PARA_9", "CH2_PARA_10", "CH2_PARA_11"}
            else b
            for b in blocks
        ]
        stats2 = write_blocks(conn, "cap-1", rebuilt)
        conn.commit()
        return {
            "blocks": blocks,
            "rebuilt": rebuilt,
            "stats1": stats1,
            "stats2": stats2,
            "old_ids": old_ids,
        }

    def test_old_doc_adjacent_reads_old_set_not_current(self, two_generations, conn):
        """旧 doc_id 邻接：窗口 = 旧集合行（差分形态 = 被替换的 3 块旧文），
        current=False + revision + 历史注记；绝不混入当前集合的新文本。"""
        ctx = two_generations
        old_anchor = ctx["old_ids"]["CH2_PARA_10"]
        result = adjacent(conn, old_anchor, before=3, after=3)
        assert isinstance(result, AdjacentPage)
        assert result.current is False
        assert result.revision == ctx["stats1"].revision
        assert "历史版本" in (result.version_note or "")
        assert str(ctx["stats1"].revision) in (result.version_note or "")
        # 旧集合（revision 2）只剩被替换的 3 行：按 ord 序 9/10/11（全旧文）
        texts = [b.text for b in result.blocks]
        assert texts == [
            "CH2_PARA_9 第二章正文",
            "CH2_PARA_10 第二章正文",
            "CH2_PARA_11 第二章正文",
        ]
        assert all("【新版】" not in t for t in texts)  # 不混入当前集合
        assert result.anchor_doc_id == old_anchor
        assert result.blocks[result.anchor_index].doc_id == old_anchor
        assert all(b.current is False for b in result.blocks)
        assert all(b.revision == ctx["stats1"].revision for b in result.blocks)

    def test_full_rewrite_old_set_is_complete_generation(self, conn):
        """全量改写形态：两代集合各自完整——旧 doc_id 邻接读到旧版整篇上下文
        （±3 窗口全为旧文），当前集合 outline/read_range 只含新文。"""
        seed_capture(conn)
        gen1 = long_article_blocks()
        stats1 = write_blocks(conn, "cap-1", gen1)
        conn.commit()
        old_anchor = doc_by_text(conn, "cap-1", "CH2_PARA_10")
        gen2 = [
            mk(f"REWRITE_V2_{b.ord} 新一代正文", b.ord, kind=b.kind, section=b.section, meta=b.meta)
            for b in gen1
        ]
        stats2 = write_blocks(conn, "cap-1", gen2)
        conn.commit()
        assert stats2.revision > stats1.revision

        result = adjacent(conn, old_anchor, before=3, after=3)
        assert result.current is False
        assert result.revision == stats1.revision
        texts = [b.text for b in result.blocks]
        assert len(texts) == 7
        assert texts[3] == "CH2_PARA_10 第二章正文"  # 锚居中，旧文上下文
        assert texts[2] == "CH2_PARA_9 第二章正文"
        assert texts[4] == "CH2_PARA_11 第二章正文"
        assert all("REWRITE_V2" not in t for t in texts)

        # 当前集合 = 新版整篇；旧文不在当前读取面
        page = read_range(conn, "cap-1", limit=50)
        assert all(b.text.startswith("REWRITE_V2") for b in page.blocks)
        assert all(b.current for b in page.blocks)
        toc = outline(conn, "cap-1")
        assert toc.flat_blocks_count == 205
        assert [s.title for s in toc.sections] == ["第一章 起源", "第二章 演进", "第三章 实践"]
        detail = span_detail(conn, old_anchor)
        assert detail.text == "CH2_PARA_10 第二章正文"
        assert detail.current is False and detail.revision == stats1.revision

    def test_old_doc_span_detail_and_resolve(self, two_generations, conn):
        """旧 doc_id：resolve/span_detail 仍指旧文本 current=False；新文本
        另有新 doc_id（同一 (capture,ord) 不复用——文本已变）。"""
        ctx = two_generations
        old_anchor = ctx["old_ids"]["CH2_PARA_10"]
        resolved = resolve_doc(conn, old_anchor)
        assert resolved is not None
        assert resolved.current is False
        assert resolved.text == "CH2_PARA_10 第二章正文"
        detail = span_detail(conn, old_anchor)
        assert detail.current is False
        assert detail.revision == ctx["stats1"].revision
        assert detail.text == "CH2_PARA_10 第二章正文"
        assert detail.version_note is not None and "历史版本" in detail.version_note

    def test_new_set_adjacent_is_current(self, two_generations, conn):
        """新集合块邻接：current=True，窗口显示新文本（9/10/11【新版】）。"""
        new_doc = doc_by_text(conn, "cap-1", "CH2_PARA_10 第二章正文【新版】")
        result = adjacent(conn, new_doc, before=1, after=1)
        assert result.current is True
        assert result.version_note is None
        texts = [b.text for b in result.blocks]
        assert texts == [
            "CH2_PARA_9 第二章正文【新版】",
            "CH2_PARA_10 第二章正文【新版】",
            "CH2_PARA_11 第二章正文【新版】",
        ]
        assert all(b.current for b in result.blocks)

    def test_new_outline_only_new_blocks(self, two_generations, conn):
        """重抓重索引后：新集合 outline 只含新块（计数不漂移）。"""
        result = outline(conn, "cap-1")
        assert result.flat_blocks_count == 205  # 同块数重建，计数不漂移
        # 新集合首块仍从引言开始，但 intro 首块是新 doc_id
        first = read_range(conn, "cap-1", limit=1).blocks[0]
        assert first.current is True

    def test_adjacent_set_isolation_for_legacy_null_rows(self, conn):
        """legacy NULL 集合成窗：write_document_spans 行的邻接只在 NULL 行
        内（同 capture 的 write_blocks 集合行不混入）。"""
        seed_capture(conn)
        write_document_spans(
            conn, "cap-1", ["LEGACY_A 第一段", "LEGACY_B 第二段", "LEGACY_C 第三段"]
        )
        write_blocks(conn, "cap-1", [mk("BLOCKSET_X 新集合块", 0)])
        conn.commit()
        legacy_doc = conn.execute(
            "SELECT doc_id FROM documents WHERE text LIKE 'LEGACY_B%'"
        ).fetchone()["doc_id"]
        result = adjacent(conn, legacy_doc, before=1, after=1)
        assert [b.text for b in result.blocks] == [
            "LEGACY_A 第一段",
            "LEGACY_B 第二段",
            "LEGACY_C 第三段",
        ]
        assert "BLOCKSET_X" not in [b.text for b in result.blocks]

    def test_adjacent_at_set_edges_bounded(self, conn):
        """集合首尾锚：窗口自然收窄（无负索引、不跨集合补块）。"""
        seed_capture(conn)
        blocks = long_article_blocks()
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        first_doc = read_range(conn, "cap-1", limit=1).blocks[0].doc_id
        head = adjacent(conn, first_doc, before=10, after=1)
        assert len(head.blocks) == 2
        assert head.anchor_index == 0
        last_doc = doc_by_text(conn, "cap-1", "LIST_ITEM_L2")
        tail = adjacent(conn, last_doc, before=2, after=10)
        assert len(tail.blocks) == 3
        assert tail.blocks[-1].doc_id == last_doc
        assert tail.blocks[tail.anchor_index].doc_id == last_doc

    def test_adjacent_nonexistent_doc(self, conn):
        seed_capture(conn)
        missing = "01J8GHOSTDOC00000000000000000"
        with pytest.raises(LookupError, match=f"doc_id 不存在: {missing[:8]}…"):
            adjacent(conn, missing)

    def test_adjacent_validation(self, conn):
        seed_capture(conn)
        blocks = long_article_blocks()
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        anchor = doc_by_text(conn, "cap-1", "CH1_PARA_0")
        for bad in ((11, 3), (3, 11), (-1, 0)):
            with pytest.raises(ValueError, match=r"before|after"):
                adjacent(conn, anchor, before=bad[0], after=bad[1])
        # 默认 ±3；上限 ±10 合法
        assert len(adjacent(conn, anchor).blocks) == 7
        assert len(adjacent(conn, anchor, before=10, after=10).blocks) == 21


# ---------------------------------------------------------------------------
# span_detail：SpanResult 超集
# ---------------------------------------------------------------------------


class TestSpanDetail:
    def test_field_superset_over_span_result(self):
        """字段级超集锁定：SpanResult 的全部字段名 ⊆ SpanDetail 字段名。"""
        span_fields = {f.name for f in dataclasses.fields(SpanResult)}
        detail_fields = {f.name for f in dataclasses.fields(SpanDetail)}
        assert span_fields <= detail_fields
        for extra in (
            "section",
            "anchor",
            "origin",
            "kind",
            "meta",
            "end_ms",
            "timecode_precision",
            "current",
            "revision",
        ):
            assert extra in detail_fields

    def test_plain_block_detail(self, conn):
        seed_capture(conn)
        blocks = long_article_blocks()
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        doc = doc_by_text(conn, "cap-1", "INTRO_PLAIN_P3")
        detail = span_detail(conn, doc)
        assert isinstance(detail, SpanDetail)
        assert detail.doc_id == doc
        assert detail.text == "INTRO_PLAIN_P3 引言段落"
        assert detail.resource_id == "res-1" and detail.capture_id == "cap-1"
        assert detail.ord == 3 and detail.start_ms is None and detail.end_ms is None
        assert detail.kind == "paragraph" and detail.origin == "source"
        assert detail.section == () and detail.meta == {}
        assert detail.anchor == "b-000003"
        assert detail.current is True and detail.revision == 2
        assert detail.version_note is None
        # provenance：旧键全保留 + §4.4 新增键
        assert detail.provenance["adapter"] == "web"
        assert detail.provenance["adapter_revision"] is None
        assert detail.provenance["submitted_url"] == "https://example.com/res-1"
        assert detail.provenance["captured_at"] == "2026-10-06T00:00:00Z"

    def test_timecode_block_detail(self, conn):
        """时间码块：start/end 直读，timecode_precision 从 meta 提取。"""
        seed_capture(conn)
        blocks = [
            mk("TRANS_TITLE 演讲标题", 0, kind="heading"),
            mk(
                "TRANS_SEG_1 第一段转写",
                1,
                kind="timeline_event",
                origin="asr",
                start_ms=1200,
                end_ms=4600,
                meta={"timecode_precision": "segment", "truncated_chars": 0},
            ),
            mk(
                "TRANS_SEG_2 第二段转写",
                2,
                kind="timeline_event",
                origin="ai_subtitle",
                start_ms=4600,
                end_ms=9800,
                meta={"timecode_precision": "cue"},
            ),
        ]
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        seg1 = span_detail(conn, doc_by_text(conn, "cap-1", "TRANS_SEG_1"))
        assert seg1.start_ms == 1200 and seg1.end_ms == 4600
        assert seg1.timecode_precision == "segment"
        assert seg1.kind == "timeline_event" and seg1.origin == "asr"
        assert seg1.meta == {"timecode_precision": "segment", "truncated_chars": 0}
        seg2 = span_detail(conn, doc_by_text(conn, "cap-1", "TRANS_SEG_2"))
        assert seg2.timecode_precision == "cue" and seg2.origin == "ai_subtitle"

    def test_structured_meta_passthrough(self, conn):
        """表格/代码块的 meta 随行返回（上下文展开的数据面）。"""
        seed_capture(conn)
        blocks = [
            mk("TABLE_X 表头 | 值", 0, kind="table_row", meta={"headers": ["表头", "值"]}),
            mk("CODE_X import os", 1, kind="code_block", meta={"language": "python"}),
        ]
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        assert span_detail(conn, doc_by_text(conn, "cap-1", "TABLE_X")).meta == {
            "headers": ["表头", "值"]
        }
        code_detail = span_detail(conn, doc_by_text(conn, "cap-1", "CODE_X"))
        assert code_detail.meta == {"language": "python"}

    @pytest.mark.parametrize(
        ("stored_origin", "expected_origin"),
        [(None, "source"), ("", "source"), ("v1-custom", "v1-custom")],
    )
    def test_legacy_row_detail(self, conn, stored_origin, expected_origin):
        """旧块无来源时显示 source，非空的历史来源按原值显示。"""
        seed_capture(conn)
        write_document_spans(
            conn,
            "cap-1",
            ["LEGACY_PLAIN 旧路径段落"],
        )
        conn.commit()
        doc_id = doc_by_text(conn, "cap-1", "LEGACY_PLAIN")
        conn.execute("UPDATE documents SET origin=? WHERE doc_id=?", (stored_origin, doc_id))
        detail = span_detail(conn, doc_id)
        assert detail.kind == "paragraph" and detail.origin == expected_origin
        assert detail.current is True and detail.revision is None
        assert detail.timecode_precision is None

    def test_nonexistent_doc_raises_with_prefix(self, conn):
        seed_capture(conn)
        missing = "01J8NOSUCHSPAN000000000000000"
        with pytest.raises(LookupError, match=f"doc_id 不存在: {missing[:8]}…"):
            span_detail(conn, missing)


# ---------------------------------------------------------------------------
# 恶意 HTML：数据形态直出（零拼接面）
# ---------------------------------------------------------------------------


class TestMaliciousHtmlDataForm:
    EVIL_TEXT = (
        '<script>alert("xss")</script>正文'
        "<img src=x onerror=alert(1)>"
        '"><svg onload=alert(document.cookie)>'
        "<iframe src=\"javascript:alert('evil')\"></iframe>"
        "</textarea><template><script>fetch('/steal?c='+document.cookie)</script>"
    )
    EVIL_META = {
        "headers": ['<th onclick="alert(1)">列</th>', "'; DROP TABLE documents;--"],
        "language": "python<script>alert(2)</script>",
    }

    def test_read_range_returns_raw_text_verbatim(self, conn):
        """read_range：恶意 text/meta 原始直出（逐字相等）——本模块不做任何
        转义/拼接/清洗，渲染转义归 webui（无注入面 = 无 HTML 构造面）。"""
        seed_capture(conn)
        blocks = [
            mk(self.EVIL_TEXT, 0, kind="table_row", meta=dict(self.EVIL_META)),
            mk("CLEAN 干净段落", 1),
        ]
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        page = read_range(conn, "cap-1")
        evil = page.blocks[0]
        assert evil.text == self.EVIL_TEXT  # 逐字直出：未转义、未剥标签
        assert evil.meta == self.EVIL_META
        # 数据形态可序列化往返（JSON 化不产 HTML、不丢内容）
        payload = dataclasses.asdict(evil)
        assert payload["text"] == self.EVIL_TEXT
        assert payload["meta"]["headers"][0] == self.EVIL_META["headers"][0]

    def test_adjacent_and_span_detail_raw_passthrough(self, conn):
        seed_capture(conn)
        blocks = [mk("BEFORE_EVIL 前块", 0), mk(self.EVIL_TEXT, 1), mk("AFTER_EVIL 后块", 2)]
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        anchor = doc_by_text(conn, "cap-1", "script")
        window = adjacent(conn, anchor, before=1, after=1)
        assert window.blocks[1].text == self.EVIL_TEXT
        assert window.blocks[1].meta == {}
        detail = span_detail(conn, anchor)
        assert detail.text == self.EVIL_TEXT
        assert detail.meta == {}
        assert detail.provenance["submitted_url"] == "https://example.com/res-1"

    def test_evil_section_names_stay_data(self, conn):
        """章节名含恶意 HTML：outline 树只承载字符串（title/path 数据形态）。"""
        seed_capture(conn)
        evil_section = ('<img src=x onerror="alert(1)">', "2 <script>b</script>")
        blocks = [
            mk("EVIL_HEADING 恶意标题", 0, kind="heading", section=evil_section),
            mk("EVIL_BODY 正文", 1, section=evil_section),
        ]
        write_blocks(conn, "cap-1", blocks)
        conn.commit()
        result = outline(conn, "cap-1")
        (root,) = result.sections
        assert root.title == evil_section[0]
        assert root.path == evil_section[:1]
        assert root.block_count == 0 and root.subtree_block_count == 2  # 直接块在子节
        (child,) = root.children
        assert child.title == evil_section[1]
        assert child.path == evil_section
        assert child.block_count == child.subtree_block_count == 2
        evil_doc = doc_by_text(conn, "cap-1", "EVIL_BODY")
        page = read_range(conn, "cap-1", section=evil_section)
        assert [b.doc_id for b in page.blocks] == [
            doc_by_text(conn, "cap-1", "EVIL_HEADING"),
            evil_doc,
        ]


class TestDirtyJsonDegradation:
    """T11 独立审查低级发现补锁：脏 JSON 宽容降级（报告冻结语义第 8 条）。

    写入侧只产合法形态，脏数据只可能来自库文件损坏——单块脏数据
    不炸整页阅读：section 解析失败/形态非法 → 空路径；meta 解析失败/
    非 dict → 空 dict；降级块计入 flat 计数，其余块不受影响。
    """

    def test_dirty_section_and_meta_degrade_to_empty(self, conn):
        seed_capture(conn)
        write_blocks(conn, "cap-1", [mk("CLEAN_P0 干净段落", 0), mk("DIRTY_P1 脏载荷", 1)])
        dirty_doc = doc_by_text(conn, "cap-1", "DIRTY_P1")
        # 直接 SQL 打脏两列（模拟库损坏；绕过写入侧校验——测试专用形态）
        conn.execute(
            "UPDATE documents SET section='{not-json', meta='[1,2,3]' WHERE doc_id=?",
            (dirty_doc,),
        )
        conn.commit()

        page = read_range(conn, "cap-1", limit=10)
        assert page.total == 2
        dirty = next(b for b in page.blocks if "DIRTY_P1" in b.text)
        clean = next(b for b in page.blocks if "CLEAN_P0" in b.text)
        assert dirty.section == ()
        assert dirty.meta == {}
        assert clean.text == "CLEAN_P0 干净段落"

        # outline：脏 section 不炸，归入无章节平铺计数
        result = outline(conn, "cap-1")
        assert result.flat_blocks_count == 2
        assert not result.sections

        # adjacent / span_detail 同样宽容（脏块可读、字段降级）
        adj = adjacent(conn, dirty_doc, before=1, after=0)
        assert [b.doc_id for b in adj.blocks] == [clean.doc_id, dirty_doc]
        detail = span_detail(conn, dirty_doc)
        assert detail.section == ()
        assert detail.meta == {}

    def test_non_string_section_array_degrades(self, conn):
        """合法 JSON 但非字符串数组（如 [1,2]）同样降级为空路径。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", [mk("NUMSEC_P0 数组节", 0, section=("x",))])
        doc = doc_by_text(conn, "cap-1", "NUMSEC_P0")
        conn.execute(
            "UPDATE documents SET section='[1,2]' WHERE doc_id=?",
            (doc,),
        )
        conn.commit()
        page = read_range(conn, "cap-1", limit=5)
        assert page.blocks[0].section == ()
        # 章节过滤不再命中（已降级为无章节块）
        scoped = read_range(conn, "cap-1", section="x", limit=5)
        assert scoped.total == 0
