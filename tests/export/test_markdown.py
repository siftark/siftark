"""R03-T21：Markdown 同源生成（独立读回核对 + 转义纪律 + 字节稳定）。

验收（V28 后端半边）：render_markdown 落盘后**用独立文件读回**核对引文
doc_id/quote 与 bundle JSON 逐条一致；恶意样本双扫描零命中/零穿越；
重复输出稳定。
"""

from __future__ import annotations

import json
import re

import pytest
from tests.export.conftest import FIXED_NOW

from siftark.export import ExportScope, build_bundle, find_leaks, render_markdown


def _strip_fences(markdown: str) -> str:
    """剥掉全部代码围栏内容（围栏一律顶格、开闭同 token——markdown.py 约定）。"""
    out: list[str] = []
    fence_token: str | None = None
    for line in markdown.splitlines():
        if fence_token is None and line.startswith("```"):
            fence_token = line.strip()
            continue
        if fence_token is not None and line.strip() == fence_token:
            fence_token = None
            continue
        if fence_token is None:
            out.append(line)
    assert fence_token is None, "markdown 存在未闭合围栏"
    return "\n".join(out)


def _parse_citations(markdown: str) -> list[tuple[str, str]]:
    """从 markdown 的引文节解析 (doc_id, quote) 序列（与渲染结构锁步）。"""
    lines = markdown.splitlines()
    pairs: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        header = re.match(r"^(\d+)\. `([^`]+)` · ", lines[i])
        if header:
            assert lines[i + 1].startswith("```")
            fence = lines[i + 1].strip()
            j = i + 2
            body: list[str] = []
            while lines[j].strip() != fence:
                body.append(lines[j])
                j += 1
            pairs.append((header.group(2), "\n".join(body)))
            i = j + 1
            continue
        i += 1
    return pairs


@pytest.fixture
def full_bundle(conn, library, libroot):
    return build_bundle(
        conn,
        ExportScope(resource_ids=[library.article, library.video, library.removed]),
        library_root=libroot,
        include_blocks=True,
        cite_blocks=True,
        now=FIXED_NOW,
    )


class TestReadbackConsistency:
    def test_markdown_citations_match_bundle_json(
        self, full_bundle, tmp_path, library, conn
    ):
        """独立读回：落盘 → 重新读文件 → 引文 (doc_id, quote) 与 JSON 逐条一致。"""
        md_path = tmp_path / "export.md"
        md_path.write_text(render_markdown(full_bundle), encoding="utf-8")
        read_back = md_path.read_text(encoding="utf-8")

        json_pairs = [
            (c.doc_id, c.quote) for item in full_bundle.items for c in item.citations
        ]
        md_pairs = _parse_citations(read_back)
        assert json_pairs, "fixture 应产出非空引文"
        assert md_pairs == json_pairs

        # 时间码标记也逐条出现在 markdown（含 [[00:07]] / [[00:23]]）
        for cite in full_bundle.items[1].citations:
            if cite.timecode:
                assert cite.timecode in read_back

    def test_blocks_and_summary_readable_offline(self, full_bundle, tmp_path):
        md_path = tmp_path / "export.md"
        md_path.write_text(render_markdown(full_bundle), encoding="utf-8")
        text = md_path.read_text(encoding="utf-8")
        assert "## 1." in text and "## 2." in text and "## 3." in text
        assert "### 摘要" in text
        assert "### 原文块" in text
        assert "写穿透模式下缓存与存储同步更新" in text  # 正文在围栏内逐字可读
        assert "- 来源：" in text
        assert "缺失与排除报告" in text
        assert any("缺原件" in line for line in text.splitlines())

    def test_notes_rendered_with_author_status(self, full_bundle):
        text = render_markdown(full_bundle)
        assert "（user · active" in text
        # C2 审查 P1-1：suggestion 审计行（agent · pending）默认不进导出
        assert "（agent · pending" not in text

    def test_attachments_description_and_sha(self, full_bundle):
        text = render_markdown(full_bundle)
        assert "来源 HTML 快照" in text
        assert "sha256=" in text
        assert "默认描述+哈希，不含内容" in text


class TestEscapingDiscipline:
    def test_script_and_handlers_only_inside_fences(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=[library.evil]),
            library_root=libroot,
            include_blocks=True,
            now=FIXED_NOW,
        )
        md = render_markdown(bundle)
        outside = _strip_fences(md)
        assert "<script" not in outside
        assert "onerror=" not in outside
        # 标题经实体转义显示（数据保真但不执行）
        assert "&lt;script&gt;" in outside

    def test_javascript_url_never_a_link(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=[library.evil]),
            library_root=libroot,
            now=FIXED_NOW,
        )
        md = render_markdown(bundle)
        assert "](javascript:" not in md
        assert "](data:" not in md
        # javascript: URL 以纯文本形态出现（原样但不进链接位）
        assert "javascript:alert(1)" in md

    def test_http_url_is_a_link(self, full_bundle):
        md = render_markdown(full_bundle)
        assert "](https://example.com/" in md

    def test_no_control_chars_outside_newline_tab(self, full_bundle):
        md = render_markdown(full_bundle)
        bad = [ch for ch in md if ord(ch) < 0x20 and ch not in "\n\t"]
        assert not bad

    def test_fence_escape_when_content_contains_backticks(self, conn, library, libroot):
        from siftark.contracts import ContentBlock
        from siftark.service.indexing import write_blocks

        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, content_type, title) "
            "VALUES ('res_bt', 'web', 'u-bt', 'article', '反引号正文')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, dir) VALUES ('cap_bt', 'res_bt', "
            "'https://example.com/bt', '2026-10-01T00:00:00Z', 'public', 'web', 'full_text', 'd')"
        )
        write_blocks(
            conn,
            "cap_bt",
            [
                ContentBlock(
                    text="内含 ``` 围栏 与 `` 双反引号的正文", kind="paragraph", ord=0
                )
            ],
        )
        conn.commit()
        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=["res_bt"]),
            library_root=libroot,
            include_blocks=True,
            now=FIXED_NOW,
        )
        md = render_markdown(bundle)
        outside = _strip_fences(md)  # 围栏未闭合/逃逸会直接断言失败
        assert "```" not in outside

    def test_markdown_zero_leaks_scan(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=[library.evil, library.article]),
            library_root=libroot,
            include_blocks=True,
            now=FIXED_NOW,
        )
        md = render_markdown(bundle)
        assert find_leaks(md, libroot) == []
        assert "~/.secrets" not in md
        assert "Bearer AAAABBBB" not in md


class TestDeterminism:
    def test_render_twice_identical(self, full_bundle):
        assert render_markdown(full_bundle) == render_markdown(full_bundle)

    def test_json_and_markdown_same_source(self, full_bundle):
        """markdown 引文计数 == JSON 引文计数（同源不二次查库）。"""
        md = render_markdown(full_bundle)
        md_pairs = _parse_citations(md)
        json_citations = [c for item in full_bundle.items for c in item.citations]
        assert len(md_pairs) == len(json_citations)
        dumped = json.dumps(full_bundle.to_dict(), ensure_ascii=False)
        assert all(c.quote in dumped for c in json_citations)


def test_submitted_url_query_stripped_and_dangerous_md_links_neutralized(conn, libroot):
    from siftark.contracts import ContentBlock
    from siftark.service.indexing import write_blocks

    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, content_type, title) "
        "VALUES ('res_sec10', 'web', 'u-sec10', 'article', "
        "'Title [click](javascript:alert(1)) [d](data:text/html,hi) [v](vbscript:msg)')"
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
        "access_state, adapter, coverage_mode, dir) VALUES ('cap_sec10', 'res_sec10', "
        "'https://example.com/path?utm=1&code=secretcode#frag', '2026-10-01T00:00:00Z', "
        "'public', 'web', 'full_text', 'd')"
    )
    conn.execute(
        "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status, created_at) "
        "VALUES ('note_sec10', 'res_sec10', 'note', '[x](javascript:alert(2))', "
        "'user', 'active', '2026-10-02T00:00:00Z')"
    )
    write_blocks(
        conn,
        "cap_sec10",
        [ContentBlock(text="body", kind="paragraph", origin="source", ord=0)],
    )
    conn.commit()
    bundle = build_bundle(
        conn,
        ExportScope(resource_ids=["res_sec10"]),
        library_root=libroot,
        include_blocks=True,
        now=FIXED_NOW,
    )
    assert bundle.items[0].submitted_url == "https://example.com/path"
    from dataclasses import replace

    # Simulate legacy/corrupted block metadata containing control chars.
    item = bundle.items[0]
    assert item.origin_blocks is not None
    dirty_block = replace(item.origin_blocks[0], kind="para\x07graph", origin="web\x00clip")
    bundle = replace(bundle, items=(replace(item, origin_blocks=(dirty_block,)),))
    md = render_markdown(bundle)
    assert "secretcode" not in md
    assert "utm=1" not in md
    assert "](javascript:" not in md
    assert "](data:" not in md
    assert "](vbscript:" not in md
    assert "\x07" not in md
    assert "\x00" not in md
