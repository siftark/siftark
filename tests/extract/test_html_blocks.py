"""R03-T04 HTML 路径：结构块提取（V04）与 readability 丢弃恢复（GOAT 冻结反例）。

断言依据：
- 契约 §1.1/§2.1（ContentBlock/kind 封闭集）、§8（预算）；
- tests/fixtures/r03/acceptance-matrix.json 的 V04 条目（五独有词进对应 kind 块）；
- tests/fixtures/r03/goat/manifest.json 的 http_frozen_baseline（readability 丢 7 行+4 行
  静态表是 T04 最小反例）。GOAT 断言（如 $70/$40、行数 12）打的是 sha256 冻结
  文件内的字面内容——文件字节不变即稳定；manifest 标注的 volatile 指线上 live
  页面的当日值（价格/行数随日期变），不作断言常量。
"""

from __future__ import annotations

from siftark.contracts.enums import BlockKind
from siftark.extract import (
    extract_blocks,
    extract_document,
)

_KINDS = {kind.value for kind in BlockKind}


def _of_kind(blocks, kind: str):
    return [b for b in blocks if b.kind == kind]


def _texts(blocks, kind: str) -> list[str]:
    return [b.text for b in _of_kind(blocks, kind)]


class TestArticleStructured:
    """V04：article-structured.html 五个独有词各进对应 kind 的块。"""

    def test_returns_list_of_content_blocks(self, article_html):
        blocks = extract_blocks(article_html, base_url="https://example.com/a")
        assert isinstance(blocks, list)
        assert all(b.kind in _KINDS for b in blocks)

    def test_unique_words_in_expected_kinds(self, article_html):
        blocks = extract_blocks(article_html)
        assert any("HEADING_UNIQUE_X7" in t for t in _texts(blocks, "heading"))
        assert any("SECTION_UNIQUE_K3" in t for t in _texts(blocks, "heading"))
        assert any("CODE_UNIQUE_Q9" in t for t in _texts(blocks, "code_block"))
        assert any("TABLE_UNIQUE_V8" in t for t in _texts(blocks, "table_row"))
        assert any("LIST_UNIQUE_M4" in t for t in _texts(blocks, "list_item"))
        # 独有词不串位：TABLE 词不进 code_block，CODE 词不进 paragraph
        assert not any("TABLE_UNIQUE_V8" in t for t in _texts(blocks, "code_block"))
        assert not any("CODE_UNIQUE_Q9" in t for t in _texts(blocks, "paragraph"))

    def test_table_row_headers(self, article_html):
        blocks = extract_blocks(article_html)
        rows = [b for b in _of_kind(blocks, "table_row") if "TABLE_UNIQUE_V8" in b.text]
        assert rows, "数据行块缺失"
        assert rows[0].meta.get("headers") == ["指标", "说明"]

    def test_code_block_no_language_is_none(self, article_html):
        blocks = extract_blocks(article_html)
        codes = [b for b in _of_kind(blocks, "code_block") if "CODE_UNIQUE_Q9" in b.text]
        assert codes
        assert codes[0].meta.get("language") is None

    def test_section_paths(self, article_html):
        """section=最近祖先标题链（外→内）；代码/表格/列表都在 h2 之下。"""
        blocks = extract_blocks(article_html)
        want = ("HEADING_UNIQUE_X7", "SECTION_UNIQUE_K3")
        code = next(b for b in blocks if b.kind == "code_block")
        assert code.section == want
        row = next(b for b in blocks if "TABLE_UNIQUE_V8" in b.text)
        assert row.section == want
        item = next(b for b in blocks if "LIST_UNIQUE_M4" in b.text)
        assert item.section == want

    def test_list_item_level(self, article_html):
        blocks = extract_blocks(article_html)
        item = next(b for b in blocks if "LIST_UNIQUE_M4" in b.text)
        assert item.meta.get("level") == 0

    def test_ord_zero_based_and_anchor_stable(self, article_html):
        blocks = extract_blocks(article_html)
        assert [b.ord for b in blocks] == list(range(len(blocks)))
        assert all(b.anchor == f"b-{b.ord:06d}" for b in blocks)
        assert blocks == extract_blocks(article_html)  # 两次提取稳定

    def test_recovered_elements_counted(self, article_html):
        """readability 丢了表格与列表 → 从原 DOM 正文容器恢复，共 2 个元素。"""
        result = extract_document(article_html)
        assert result.recovered_elements == 2
        recovered = [b for b in result.blocks if b.meta.get("provenance_detail")]
        assert {b.kind for b in recovered} == {"table_row", "list_item"}


class TestCodeNewlinesAndLanguage:
    def test_multiline_code_preserves_newlines_and_language(self):
        html = (
            "<html><body><article><h1>T</h1>"
            "<pre><code class=\"language-python\">def f():\n    return 1\n\n\ndef g():\n"
            "    return 2</code></pre></article></body></html>"
        )
        blocks = extract_blocks(html)
        code = next(b for b in blocks if b.kind == "code_block")
        assert code.text.count("\n") >= 3
        assert "def f():" in code.text and "def g():" in code.text
        assert code.meta.get("language") == "python"

    def test_code_blank_blocks_skipped(self):
        html = (
            "<html><body><article><p>正文段落，足够长。</p>"
            "<pre>  \n \n</pre></article></body></html>"
        )
        blocks = extract_blocks(html)
        assert [b.kind for b in blocks] == ["paragraph"]


class TestGoatHttpRecovery:
    """GOAT 冻结 HTTP 版：恢复被 readability 丢弃的静态表（manifest http_frozen_baseline）。

    冻结事实：7 行套餐表（含表头）+ cat-tbl 仅 1 行表头 + 4 行 OC 口径表；
    其余 6 表为 0 行空壳。恢复后 table_row 总数 = 7+1+4 = 12，不虚构行。
    """

    def test_static_tables_recovered(self, goat_http_html):
        blocks = extract_blocks(goat_http_html)
        rows = _texts(blocks, "table_row")
        # 7 行套餐表（冻结内容：GOAT 档 $10 / $70）
        assert any("GOAT" in t and "$10" in t and "$70" in t for t in rows)
        # 4 行口径表（冻结内容：Go Plus 档 $40）
        assert any("Go Plus" in t and "$40" in t for t in rows)
        # 表头行也进入块（两张静态表的表头都含“套餐”与“月费”）
        assert sum(1 for t in rows if "套餐" in t and "月费" in t) == 2

    def test_table_row_count_exact_no_fabrication(self, goat_http_html):
        blocks = extract_blocks(goat_http_html)
        assert len(_of_kind(blocks, "table_row")) == 12

    def test_cat_tbl_header_only_no_data_rows(self, goat_http_html):
        """cat-tbl 仅表头：产出表头信息，不虚构数据行（表头行只出现 1 次）。"""
        blocks = extract_blocks(goat_http_html)
        rows = [b for b in _of_kind(blocks, "table_row") if "厂商" in b.text]
        assert len(rows) == 1
        assert rows[0].meta.get("headers") and rows[0].meta["headers"][0].startswith("模型")

    def test_readability_part_still_present(self, goat_http_html):
        """readability 定位到的附录三节不因恢复而丢失。"""
        blocks = extract_blocks(goat_http_html)
        assert any("官方口径原文" in t for t in _texts(blocks, "heading"))
        assert any("派生指标公式" in t for t in _texts(blocks, "heading"))

    def test_recovered_blocks_marked(self, goat_http_html):
        result = extract_document(goat_http_html)
        recovered = [b for b in result.blocks if b.meta.get("provenance_detail")]
        assert {b.kind for b in recovered} == {"table_row", "list_item"}
        # 3 张表（7 行套餐 + cat-tbl 表头 + 4 行口径）+ main[2] 附录 2 张被丢列表
        assert result.recovered_elements == 5

    def test_nav_and_footer_not_indexed(self, goat_http_html):
        """恢复范围不含导航/页脚（nav 品牌文案与 footer 落款只各出现一次于冻结文件）。"""
        blocks = extract_blocks(goat_http_html)
        all_text = "\n".join(b.text for b in blocks)
        assert "都是 $10/月" not in all_text  # 仅 nav
        assert "谁的 $10 更值" not in all_text  # 仅 nav tab 按钮
        assert "数据：commandcode.ai" not in all_text  # 仅 footer

    def test_recovered_rows_carry_section(self, goat_http_html):
        """恢复块带原 DOM 章节路径（cat-tbl 在「62 个模型，一张表算清」节内）。"""
        blocks = extract_blocks(goat_http_html)
        cat = next(b for b in _of_kind(blocks, "table_row") if "厂商" in b.text)
        assert any("一张表算清" in s for s in cat.section)


class TestEdgeCases:
    def test_empty_html_yields_empty_blocks(self):
        for html in ("", "   ", "\n\t", "<html><body></body></html>", "<p> </p>"):
            result = extract_document(html)
            assert result.blocks == [], repr(html)
            assert result.dropped_blocks == 0

    def test_chinese_paragraph_and_list(self):
        html = (
            "<html><body><article><h1>中文标题样本</h1>"
            "<p>这是一段纯中文正文，用于验证空白折叠与分块。</p>"
            "<ul><li>第一项<ul><li>嵌套项</li></ul></li></ul>"
            "</article></body></html>"
        )
        blocks = extract_blocks(html)
        assert any("纯中文正文" in t for t in _texts(blocks, "paragraph"))
        top = next(b for b in blocks if "第一项" in b.text)
        nested = next(b for b in blocks if "嵌套项" in b.text)
        assert top.meta.get("level") == 0 and nested.meta.get("level") == 1

    def test_script_style_never_in_blocks(self):
        html = (
            "<html><head><style>.x{color:red}</style></head><body><article>"
            "<h1>标题</h1><p>正文 SECRET_SHOULD_NOT_APPEAR 前。</p>"
            "<script>var secret = 'SCRIPT_TOKEN_XYZ';</script>"
            "</article></body></html>"
        )
        blocks = extract_blocks(html)
        joined = "\n".join(b.text for b in blocks)
        assert "SCRIPT_TOKEN_XYZ" not in joined
        assert ".x{color:red}" not in joined

    def test_table_inside_list_item(self):
        html = (
            "<html><body><article><h1>嵌套</h1>"
            "<ul><li>列表项甲<table><tr><th>列一</th></tr><tr><td>表在列表里</td></tr>"
            "</table></li></ul></article></body></html>"
        )
        blocks = extract_blocks(html)
        item = next(b for b in blocks if "列表项甲" in b.text)
        assert "表在列表里" not in item.text  # 列表项文本不含被拆出的表格内容
        row = next(b for b in blocks if "表在列表里" in b.text)
        assert row.kind == "table_row" and row.meta.get("headers") == ["列一"]
        # 文档序：列表项 → 表头行 → 数据行（readability 丢了整个 ul，经恢复仍保序）
        assert row.ord == item.ord + 2
        assert all(b.ord == i for i, b in enumerate(blocks))

    def test_wrapper_between_li_and_nested_structures(self):
        """li > div > table / li > div > ul：包裹层不吞嵌套结构（审查 Important-1）。"""
        html = (
            "<html><body><article><h1>包裹层</h1>"
            "<ul>"
            "<li>列表项包裹"
            "<div><table><tr><th>列甲</th></tr><tr><td>表在包裹层里</td></tr></table></div>"
            "</li>"
            "<li>第二项<div><ul><li>深一层列表</li></ul></div></li>"
            "</ul></article></body></html>"
        )
        blocks = extract_blocks(html)
        item1 = next(b for b in blocks if "列表项包裹" in b.text)
        assert "表在包裹层里" not in item1.text  # 表格内容不重复进 li 文本
        row = next(b for b in blocks if "表在包裹层里" in b.text)
        assert row.kind == "table_row" and row.meta.get("headers") == ["列甲"]
        item2 = next(b for b in blocks if "第二项" in b.text)
        nested = next(b for b in blocks if "深一层列表" in b.text)
        assert nested.kind == "list_item" and nested.meta.get("level") == 1
        assert "深一层列表" not in item2.text
        # 文档序：嵌套结构块在各自 li 文本块之后
        assert row.ord > item1.ord and nested.ord > item2.ord

    def test_code_inside_blockquote(self):
        html = (
            "<html><body><article><h1>引用代码</h1>"
            "<blockquote><p>引用的引言文字。</p>"
            "<pre><code>quoted_code_line()\nsecond_line()</code></pre></blockquote>"
            "</article></body></html>"
        )
        blocks = extract_blocks(html)
        assert any("引用的引言文字" in t for t in _texts(blocks, "quote"))
        code = next(b for b in blocks if b.kind == "code_block")
        assert "quoted_code_line()" in code.text and "\n" in code.text

    def test_table_without_header_row_has_no_headers_meta(self):
        html = (
            "<html><body><article><h1>无表头</h1>"
            "<table><tr><td>甲</td><td>乙</td></tr></table>"
            "</article></body></html>"
        )
        blocks = extract_blocks(html)
        row = next(b for b in blocks if b.kind == "table_row")
        assert "甲" in row.text
        assert "headers" not in row.meta

    def test_deeply_nested_table_rows_not_duplicated(self):
        """表内嵌表再嵌表：每行只产一次（直接嵌套归属父表，更深层各自负责）。"""
        html = (
            "<html><body><article><h1>嵌套表</h1>"
            "<table><tr><th>外</th></tr>"
            "<tr><td><table><tr><th>中</th></tr>"
            "<td></td></table></td></tr>"
            "<tr><td><table><tr><td>内层甲</td></tr>"
            "<tr><td><table><tr><td>最深层</td></tr></table></td></tr>"
            "</table></td></tr></table>"
            "</article></body></html>"
        )
        blocks = extract_blocks(html)
        rows = [b for b in blocks if b.kind == "table_row"]
        joined = [b.text for b in rows]
        assert joined.count("最深层") == 1
        assert joined.count("内层甲") == 1
        assert joined.count("中") == 1

    def test_non_string_input_raises_type_error(self):
        import pytest

        from siftark.extract import markdown_to_blocks

        with pytest.raises(TypeError):
            extract_blocks(None)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            markdown_to_blocks(12345)  # type: ignore[arg-type]

    def test_quote_kind_for_blockquote_text(self):
        html = (
            "<html><body><article><h1>q</h1>"
            "<blockquote>直接引用的一句话。</blockquote>"
            "</article></body></html>"
        )
        blocks = extract_blocks(html)
        assert any("直接引用的一句话" in t for t in _texts(blocks, "quote"))


def test_recovered_order_does_not_guess_which_repeated_paragraph_survived():
    from siftark.extract.html import _restore_order
    from siftark.extract.result import RawBlock

    original = [RawBlock("Repeated", "paragraph"), RawBlock("A", "paragraph"),
                RawBlock("B", "paragraph"), RawBlock("Repeated", "paragraph")]
    retained = original[1:]
    assert _restore_order(retained, original) == retained
