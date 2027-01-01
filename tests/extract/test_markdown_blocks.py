"""R03-T04 Markdown 导入路径（V11）：markdown_to_blocks 与 HTML 路径同构。"""

from __future__ import annotations

from siftark.extract import ExtractResult, extract_blocks, markdown_to_blocks

MD_SAMPLE = """---
title: 手动导入样本
---

# HEADING_UNIQUE_X7

第一段正文，说明结构与索引语义。

## SECTION_UNIQUE_K3

```
CODE_UNIQUE_Q9 = example_function()
```

| 指标 | 说明 |
| --- | --- |
| TABLE_UNIQUE_V8 | 仅表格出现 |

- LIST_UNIQUE_M4 列表专有内容
  - 嵌套第二层

> 引用的一行文字。
"""

HTML_EQUIVALENT = """<html><body><article>
<h1>HEADING_UNIQUE_X7</h1><p>第一段正文，说明结构与索引语义。</p>
<h2>SECTION_UNIQUE_K3</h2>
<pre><code>CODE_UNIQUE_Q9 = example_function()</code></pre>
<table><tr><th>指标</th><th>说明</th></tr>
<tr><td>TABLE_UNIQUE_V8</td><td>仅表格出现</td></tr></table>
<ul><li>LIST_UNIQUE_M4 列表专有内容<ul><li>嵌套第二层</li></ul></li></ul>
<blockquote><p>引用的一行文字。</p></blockquote>
</article></body></html>"""


def _texts(blocks, kind: str) -> list[str]:
    return [b.text for b in blocks if b.kind == kind]


class TestMarkdownToBlocks:
    def test_returns_extract_result(self):
        result = markdown_to_blocks(MD_SAMPLE)
        assert isinstance(result, ExtractResult)
        assert result.blocks and result.dropped_blocks == 0

    def test_frontmatter_and_bom_not_blocks(self):
        result = markdown_to_blocks("\ufeff" + MD_SAMPLE)
        joined = "\n".join(b.text for b in result.blocks)
        assert "title: 手动导入样本" not in joined
        assert "手动导入样本" not in joined

    def test_unique_words_same_kinds_as_html(self):
        """同等内容：HTML 与 Markdown 产出块集合语义一致（V11）。"""
        md_blocks = markdown_to_blocks(MD_SAMPLE).blocks
        html_blocks = extract_blocks(HTML_EQUIVALENT)
        for blocks in (md_blocks, html_blocks):
            assert any("HEADING_UNIQUE_X7" in t for t in _texts(blocks, "heading"))
            assert any("SECTION_UNIQUE_K3" in t for t in _texts(blocks, "heading"))
            assert any("CODE_UNIQUE_Q9" in t for t in _texts(blocks, "code_block"))
            assert any("TABLE_UNIQUE_V8" in t for t in _texts(blocks, "table_row"))
            assert any("LIST_UNIQUE_M4" in t for t in _texts(blocks, "list_item"))
            assert any("引用的一行文字" in t for t in _texts(blocks, "quote"))
        # 表头语义一致
        md_row = next(b for b in md_blocks if "TABLE_UNIQUE_V8" in b.text)
        html_row = next(b for b in html_blocks if "TABLE_UNIQUE_V8" in b.text)
        assert md_row.meta.get("headers") == html_row.meta.get("headers") == ["指标", "说明"]
        # 代码语言语义一致（均未声明语言 → None）
        md_code = next(b for b in md_blocks if "CODE_UNIQUE_Q9" in b.text)
        html_code = next(b for b in html_blocks if "CODE_UNIQUE_Q9" in b.text)
        assert md_code.meta.get("language") is None
        assert html_code.meta.get("language") is None

    def test_section_paths_same_as_html(self):
        want = ("HEADING_UNIQUE_X7", "SECTION_UNIQUE_K3")
        for blocks in (markdown_to_blocks(MD_SAMPLE).blocks, extract_blocks(HTML_EQUIVALENT)):
            code = next(b for b in blocks if b.kind == "code_block")
            assert code.section == want
            item = next(b for b in blocks if "LIST_UNIQUE_M4" in b.text)
            assert item.section == want

    def test_gfm_table_rows_and_header_block(self):
        result = markdown_to_blocks(MD_SAMPLE)
        rows = [b for b in result.blocks if b.kind == "table_row"]
        assert len(rows) == 2  # 表头行 + 1 数据行
        assert rows[0].text == "指标 | 说明"
        assert rows[1].text == "TABLE_UNIQUE_V8 | 仅表格出现"
        assert all(b.meta.get("headers") == ["指标", "说明"] for b in rows)

    def test_list_nesting_levels(self):
        result = markdown_to_blocks(MD_SAMPLE)
        top = next(b for b in result.blocks if "LIST_UNIQUE_M4" in b.text)
        nested = next(b for b in result.blocks if "嵌套第二层" in b.text)
        assert top.meta.get("level") == 0
        assert nested.meta.get("level") == 1

    def test_code_fence_language_parsed(self):
        md = "# t\n\n```python\nx = 1\n```\n\n```js\ny = 2\n```\n"
        result = markdown_to_blocks(md)
        codes = [b for b in result.blocks if b.kind == "code_block"]
        assert [c.meta.get("language") for c in codes] == ["python", "js"]
        assert codes[0].text == "x = 1"

    def test_code_fence_preserves_newlines(self):
        md = "# t\n\n```\na\n\nb\n```\n"
        result = markdown_to_blocks(md)
        code = next(b for b in result.blocks if b.kind == "code_block")
        assert code.text == "a\n\nb"

    def test_empty_markdown_yields_empty_blocks(self):
        for md in ("", "   ", "---\nfoo: bar\n---\n"):
            result = markdown_to_blocks(md)
            assert result.blocks == [], repr(md)

    def test_ord_and_anchor_assigned(self):
        result = markdown_to_blocks(MD_SAMPLE)
        assert [b.ord for b in result.blocks] == list(range(len(result.blocks)))
        assert all(b.anchor == f"b-{b.ord:06d}" for b in result.blocks)

    def test_paragraph_kept_as_paragraph(self):
        result = markdown_to_blocks(MD_SAMPLE)
        assert any("第一段正文" in t for t in _texts(result.blocks, "paragraph"))
