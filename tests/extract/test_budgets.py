"""R03-T04 预算（契约 §8 / V17）：单块 4000、代码块 8000、单 capture 20000 块。

切分不丢内容：所有块拼接 == 原文；truncated_chars 记录超出单块预算的字数。
"""

from __future__ import annotations

from siftark.extract import (
    BLOCK_CHAR_LIMIT,
    CODE_BLOCK_CHAR_LIMIT,
    MAX_BLOCKS_PER_CAPTURE,
    extract_document,
    markdown_to_blocks,
)


def _wrap_article(inner: str) -> str:
    return f"<html><body><article><h1>预算样本</h1>{inner}</article></body></html>"


class TestCharBudgets:
    def test_constants_frozen(self):
        assert BLOCK_CHAR_LIMIT == 4000
        assert CODE_BLOCK_CHAR_LIMIT == 8000
        assert MAX_BLOCKS_PER_CAPTURE == 20000

    def test_long_paragraph_split(self):
        text = "长" * 10_000
        result = extract_document(_wrap_article(f"<p>{text}</p>"))
        paras = [b for b in result.blocks if b.kind == "paragraph"]
        assert len(paras) == 3  # 4000 + 4000 + 2000
        assert all(len(b.text) <= BLOCK_CHAR_LIMIT for b in paras)
        assert "".join(b.text for b in paras) == text  # 切分零丢失
        assert all(b.meta.get("truncated_chars") == 10_000 - BLOCK_CHAR_LIMIT for b in paras)
        assert [b.ord for b in result.blocks[1:]] == list(range(1, len(result.blocks)))

    def test_long_code_split_at_newline(self):
        line = "x = 1  # 行\n"  # 11 字符/行
        code_text = (line * 1_000).rstrip("\n")  # 10999 字符（尾换行剥除）
        result = extract_document(_wrap_article(f"<pre>{code_text}\n</pre>"))
        codes = [b for b in result.blocks if b.kind == "code_block"]
        assert len(codes) >= 2
        assert all(len(b.text) <= CODE_BLOCK_CHAR_LIMIT for b in codes)
        assert "".join(b.text for b in codes) == code_text
        assert all(
            b.meta.get("truncated_chars") == len(code_text) - CODE_BLOCK_CHAR_LIMIT
            for b in codes
        )
        assert all(b.text.endswith("\n") for b in codes[:-1])  # 换行边界切

    def test_oversize_table_row_split_keeps_headers(self):
        cell = "格" * 5_000
        result = extract_document(
            _wrap_article(
                "<table><tr><th>甲</th><th>乙</th></tr>"
                f"<tr><td>{cell}</td><td>尾</td></tr></table>"
            )
        )
        rows = [b for b in result.blocks if b.kind == "table_row" and "格" in b.text]
        assert len(rows) >= 2
        assert all(len(b.text) <= BLOCK_CHAR_LIMIT for b in rows)
        assert "".join(b.text for b in rows).endswith("尾")
        assert all(b.meta.get("headers") == ["甲", "乙"] for b in rows)
        # 行文本 = 5000 格 + " | " + 尾 = 5004 字符
        assert all(b.meta.get("truncated_chars") == 5_004 - BLOCK_CHAR_LIMIT for b in rows)
        assert "".join(b.meta["cells"][0] for b in rows) == cell
        assert "".join(b.meta["cells"][1] for b in rows) == "尾"
        for row in rows:
            template = row.meta["cell_template"]
            assert ''.join(row.meta["cells"][p] if type(p) is int else p
                           for p in template) == row.text

    def test_cut_header_displays_only_retained_slices_and_keeps_anchors(self, monkeypatch):
        from siftark.extract import result

        monkeypatch.setattr(result, "MAX_BLOCKS_PER_CAPTURE", 1)
        header = "标题" * 2500 + "不可补回的尾部"
        extracted = markdown_to_blocks(f"| {header} | 第二列 |\n| --- | --- |\n| 行 | 内容 |\n")
        assert extracted.truncated and len(extracted.blocks) == 1
        block = extracted.blocks[0]
        assert "不可补回的尾部" not in block.text
        assert block.anchor == "b-000000"

    def test_within_limit_block_has_no_truncated_marker(self):
        result = extract_document(_wrap_article("<p>" + "短" * 100 + "</p>"))
        assert result.blocks[1].meta.get("truncated_chars") is None


class TestBlockCap:
    def test_over_20000_blocks_truncated(self):
        parts = "".join(f"<p>第{i}段正文内容。</p>" for i in range(20_004))
        result = extract_document(_wrap_article(parts))
        assert len(result.blocks) == MAX_BLOCKS_PER_CAPTURE
        assert result.dropped_blocks == 5
        assert result.blocks[-1].ord == MAX_BLOCKS_PER_CAPTURE - 1
        assert result.blocks[-1].anchor == f"b-{MAX_BLOCKS_PER_CAPTURE - 1:06d}"

    def test_under_cap_not_truncated(self):
        parts = "".join(f"<p>第{i}段。</p>" for i in range(50))
        result = extract_document(_wrap_article(parts))
        assert result.dropped_blocks == 0
        assert len(result.blocks) == 51  # heading + 50 段


class TestMarkdownBudgets:
    def test_long_code_fence_split(self):
        line = "print(1)\n"  # 9 字符/行
        code_text = "\n".join([line.rstrip("\n")] * 1_250)  # 11249 字符
        md = f"# 标题\n\n```python\n{code_text}\n```\n"
        result = markdown_to_blocks(md)
        codes = [b for b in result.blocks if b.kind == "code_block"]
        assert len(codes) >= 2
        assert all(len(b.text) <= CODE_BLOCK_CHAR_LIMIT for b in codes)
        assert "".join(b.text for b in codes) == code_text
        assert all(b.meta.get("language") == "python" for b in codes)
        assert all(
            b.meta.get("truncated_chars") == len(code_text) - CODE_BLOCK_CHAR_LIMIT
            for b in codes
        )
