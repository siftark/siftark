"""P2-G2：人工路线产物导入（ego-browser 兜底接线）测试。

全部离线：tmp 假库根 + 真实本地文件（无网络、无真实 ego-browser）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from siftark.search.keyword import search_keyword
from siftark.service import ClipService, ImportFileError, LibraryConfig
from siftark.service.indexing import summary_input_blocks
from siftark.service.reader_nav import read_range


def test_actual_html_import_keeps_recovered_blocks_in_article_order(service, tmp_path):
    html = ("<html><head><title>导入结构验收</title></head><body><article>"
            "<h1>导入结构验收</h1><p>这是一份中文文章。保留足够长的正文以便正文提取。"
            "应该保留标题、段落、列表、代码和表格的阅读顺序。</p>"
            "<h2>开始使用</h2><ul><li>选择一个收藏。</li><li>阅读完整正文。</li></ul>"
            "<h2>代码示例</h2><pre>print(2 ** 10)</pre><h2>结果表格</h2>"
            "<table><tr><th>能力</th><th>状态</th></tr><tr><td>结构保留</td>"
            "<td>可验证</td></tr></table><p>正文结束，列表和表格应留在对应章节。</p>"
            "</article></body></html>")
    src = _write(tmp_path, "order.html", html)
    made = service.import_manual_file(src, "https://example.com/order")
    with service.catalog_connection() as conn:
        cid = conn.execute(
            "SELECT capture_id FROM jobs WHERE job_id=?", (made.job_id,),
        ).fetchone()[0]
        blocks = summary_input_blocks(conn, cid)
    texts = [b["text"] for b in blocks]
    assert texts.index("选择一个收藏。") < texts.index("代码示例")
    assert texts.index("结构保留 | 可验证") < texts.index("正文结束，列表和表格应留在对应章节。")
    header = next(b for b in blocks if b["kind"] == "table_row")
    assert json.loads(header["meta"])["is_header"] is True


@pytest.fixture()
def service(tmp_path: Path) -> ClipService:
    cfg = LibraryConfig(library_root=tmp_path)
    return ClipService(cfg)


_VALID_HTML = """<!DOCTYPE html>
<html><head><title>登录墙后的文章</title></head>
<body><article><h1>登录墙后的文章</h1>
<p>这是用户经 ego-browser 登录态取得的文章正文第一段，足够长以便
可读性算法定位到这里而不是页脚导航。</p>
<p>第二段正文，包含足够信息量：版本号 v2.3.1 与型号 X-100 都应进入全文归档。</p>
</article></body></html>
"""


def _write(tmp_path: Path, name: str, content: str) -> Path:
    f = tmp_path / name
    f.write_text(content, encoding="utf-8")
    return f


class TestImportValidation:
    def test_missing_file(self, service: ClipService, tmp_path: Path):
        with pytest.raises(ImportFileError, match="file_not_found"):
            service.import_manual_file(tmp_path / "nope.html", "https://example.com/a")

    def test_unsupported_suffix(self, service: ClipService, tmp_path: Path):
        f = _write(tmp_path, "dump.pdf", "%PDF-1.4 fake")
        with pytest.raises(ImportFileError, match="unsupported_format"):
            service.import_manual_file(f, "https://example.com/a")

    def test_empty_file_rejected(self, service: ClipService, tmp_path: Path):
        f = tmp_path / "empty.md"
        f.write_bytes(b"")
        with pytest.raises(ImportFileError, match="empty_file"):
            service.import_manual_file(f, "https://example.com/a")

    def test_error_message_has_no_content(self, service: ClipService, tmp_path: Path):
        """脱敏：异常消息不含文件内容（用不支持的 .pdf 后缀触发拒绝）。"""
        secret = "SUPER_SECRET_BODY_TEXT"
        f = _write(tmp_path, "s.pdf", f"%PDF-1.4 {secret}")
        with pytest.raises(ImportFileError) as ei:
            service.import_manual_file(f, "https://example.com/a")
        assert secret not in str(ei.value)


class TestImportPipeline:
    def test_html_import_completed(
        self, service: ClipService, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(tmp_path))
        f = _write(tmp_path, "saved.html", _VALID_HTML)
        result = service.import_manual_file(
            f, "https://example.com/articles/abc123DEF", note="测试导入"
        )
        assert result.state == "completed"
        assert result.duplicate is False

        from siftark.catalog import connect

        conn = connect(tmp_path / "catalog.sqlite")
        row = conn.execute(
            "SELECT capture_id FROM jobs WHERE job_id=?", (result.job_id,)
        ).fetchone()
        cap = conn.execute(
            "SELECT * FROM captures WHERE capture_id=?", (row["capture_id"],)
        ).fetchone()
        assert cap is not None
        assert cap["adapter"] == "browser_clipper"
        assert cap["coverage_mode"] == "full_text"
        kinds = {
            r["kind"]
            for r in conn.execute(
                "SELECT kind FROM artifacts WHERE capture_id=?", (cap["capture_id"],)
            )
        }
        assert {"source_html", "source_text"} <= kinds
        manifest_path = tmp_path / "objects" / result.resource_id / "manifest.json"
        assert manifest_path.is_file()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["provenance"]["method"] == "manual_import"
        assert manifest["coverage"]["complete"] is True
        src = next(a for a in manifest["artifacts"] if a["kind"] == "source_text")
        text_path = tmp_path / "objects" / result.resource_id / src["path"]
        assert "X-100" in text_path.read_text(encoding="utf-8")

    def test_md_import(self, service: ClipService, tmp_path: Path):
        f = _write(tmp_path, "note.md", "# 手记\n\n正文段落。\n")
        result = service.import_manual_file(f, "https://example.com/post/1")
        assert result.state == "completed"

    def test_reimport_same_url_new_capture_not_overwrite(
        self, service: ClipService, tmp_path: Path
    ):
        """同资源二次导入：新 capture 新 job，旧资料包不覆盖（铁律 4）。"""
        url = "https://example.com/post/2"
        f1 = _write(tmp_path, "v1.html", _VALID_HTML)
        r1 = service.import_manual_file(f1, url)
        f2 = _write(tmp_path, "v2.html", _VALID_HTML.replace("v2.3.1", "v9.9.9"))
        r2 = service.import_manual_file(f2, url)
        assert r2.resource_id == r1.resource_id
        assert r2.duplicate is True
        assert r2.job_id != r1.job_id

        from siftark.catalog import connect

        conn = connect(tmp_path / "catalog.sqlite")
        n = conn.execute(
            "SELECT COUNT(*) FROM captures WHERE resource_id=?", (r1.resource_id,)
        ).fetchone()[0]
        assert n == 2  # 两个 capture 并存

    def test_garbage_html_honest_partial(self, service: ClipService, tmp_path: Path):
        """readability 提取失败：保留原始 HTML，coverage 诚实标注。"""
        f = _write(tmp_path, "bad.html", "<div>not much here</div>")
        result = service.import_manual_file(f, "https://example.com/x")
        assert result.state == "completed"
        from siftark.catalog import connect

        conn = connect(tmp_path / "catalog.sqlite")
        cap = conn.execute(
            "SELECT coverage_complete, missing FROM captures WHERE resource_id=?",
            (result.resource_id,),
        ).fetchone()
        # 提取失败 → partial + missing 含 extract_failed；
        # 若正文虽短但提取成功 → full_text 也接受（两种形态都不撒谎）
        if cap["coverage_complete"] == 0:
            assert "extract_failed" in json.loads(cap["missing"])


class TestCliImport:
    def test_cli_import_file(self, tmp_path: Path, monkeypatch, capsys):
        from siftark.cli.app import main

        monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(tmp_path))
        f = _write(tmp_path, "cli.html", _VALID_HTML)
        rc = main(["import-file", str(f), "https://example.com/cli-post"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "job_id:" in out
        assert "状态: completed" in out

    def test_cli_import_missing_file(self, tmp_path: Path, monkeypatch, capsys):
        from siftark.cli.app import main

        monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(tmp_path))
        rc = main(["import-file", str(tmp_path / "nope.md"), "https://example.com/z"])
        err = capsys.readouterr().err
        assert rc == 1
        assert "file_not_found" in err


@pytest.mark.parametrize("suffix", ["html", "md"])
def test_real_manual_import_keeps_structures_in_reading_search_and_summary(
    service, tmp_path, suffix,
):
    html = _VALID_HTML.replace("</article>", """
        <h2>结构章节青鸾</h2><ul><li>列表独有紫电青霜</li></ul>
        <pre><code class="language-python">code_only_token = '玄圃芝田'
print(code_only_token)</code></pre>
        <table><tr><th>型号</th><th>说明</th></tr>
        <tr><td>X-100</td><td>表格独有瑶台琼室</td></tr></table></article>
    """)
    md = """# 手记标题

## 结构章节青鸾

- 列表独有紫电青霜

```python
code_only_token = '玄圃芝田'

print(code_only_token)
```

| 型号 | 说明 |
| --- | --- |
| X-100 | 表格独有瑶台琼室 |
"""
    text = html if suffix == "html" else md
    path = _write(tmp_path, f"structured.{suffix}", text)
    result = service.import_manual_file(path, "https://example.com/structured")
    with service.catalog_connection() as conn:
        cid = conn.execute("SELECT capture_id FROM jobs WHERE job_id=?",
                           (result.job_id,)).fetchone()[0]
        blocks = read_range(conn, cid, limit=50).blocks
        assert {"heading", "list_item", "code_block", "table_row"} <= {b.kind for b in blocks}
        code = next(b for b in blocks if b.kind == "code_block")
        assert code.meta["language"] == "python" and "print(code_only_token)" in code.text
        assert "\n" in code.text
        table = next(b for b in blocks if b.kind == "table_row" and "瑶台琼室" in b.text)
        assert table.meta["headers"] == ["型号", "说明"]
        assert all(b.section and b.anchor for b in blocks if b.kind != "heading")
        for marker in ("紫电青霜", "玄圃芝田", "瑶台琼室"):
            assert search_keyword(conn, marker).hits
            assert any(marker in b["text"] for b in summary_input_blocks(conn, cid))
        quality = conn.execute(
            "SELECT extract,index_status FROM capture_quality WHERE capture_id=?", (cid,),
        ).fetchone()
        assert tuple(quality) == ("ok", "ok")
        record = conn.execute(
            "SELECT path FROM artifacts WHERE capture_id=? AND kind=?",
            (cid, "source_html" if suffix == "html" else "source_text"),
        ).fetchone()
        saved = service.cfg.library_root / "objects" / result.resource_id / record[0]
        assert saved.read_bytes() == path.read_bytes()


def test_frontmatter_only_import_is_not_complete_content(service, tmp_path):
    path = _write(tmp_path, "empty-body.md", '---\ntitle: "空正文"\n---\n')
    result = service.import_manual_file(path, "https://example.com/frontmatter-only")
    with service.catalog_connection() as conn:
        cap = conn.execute("SELECT * FROM captures WHERE resource_id=?",
                           (result.resource_id,)).fetchone()
        assert cap["coverage_complete"] == 0 and cap["coverage_mode"] == "partial_deep_read"
        assert "extract_failed" in json.loads(cap["missing"])
        assert not summary_input_blocks(conn, cap["capture_id"])


def test_manual_import_records_block_budget_without_claiming_complete(
    service, tmp_path, monkeypatch,
):
    monkeypatch.setattr("siftark.extract.result.MAX_BLOCKS_PER_CAPTURE", 2)
    path = _write(tmp_path, "budget.md", "# 标题\n\n正文一\n\n正文二\n\n正文三")
    result = service.import_manual_file(path, "https://example.com/block-budget")
    with service.catalog_connection() as conn:
        cap = conn.execute("SELECT * FROM captures WHERE resource_id=?",
                           (result.resource_id,)).fetchone()
        assert cap["coverage_complete"] == 0 and "blocks_truncated:2" in json.loads(cap["missing"])
        quality = conn.execute("SELECT missing_detail FROM capture_quality WHERE capture_id=?",
                               (cap["capture_id"],)).fetchone()[0]
        assert "块数预算" in quality
        assert len(read_range(conn, cap["capture_id"]).blocks) == 2


def test_imported_original_bytes_are_preserved_even_with_non_utf8_input(service, tmp_path):
    path = tmp_path / "legacy.md"
    original = b'# Legacy\n\nraw byte \xff stays in the source file.\n'
    path.write_bytes(original)
    result = service.import_manual_file(path, "https://example.com/legacy-byte")
    with service.catalog_connection() as conn:
        row = conn.execute(
            "SELECT a.path FROM artifacts a JOIN captures c ON c.capture_id=a.capture_id "
            "WHERE c.resource_id=? AND a.kind='source_text'", (result.resource_id,),
        ).fetchone()
        saved = service.cfg.library_root / "objects" / result.resource_id / row[0]
        assert saved.read_bytes() == original


def test_manual_markdown_keeps_nested_short_fence_as_code_and_escaped_table_cells(
    service, tmp_path,
):
    text = """# Code demonstration

````markdown
```python
do_not_translate = 'English text inside code must stay unchanged'
```
    ````
still_inside_the_outer_code_block = True
````

| value\\|unit | description |
| --- | --- |
| a\\|b | table_only_token |
"""
    path = _write(tmp_path, "syntax.md", text)
    result = service.import_manual_file(path, "https://example.com/markdown-syntax")
    with service.catalog_connection() as conn:
        cid = conn.execute("SELECT capture_id FROM jobs WHERE job_id=?",
                           (result.job_id,)).fetchone()[0]
        blocks = read_range(conn, cid, limit=50).blocks
        code = [b for b in blocks if b.kind == "code_block"]
        assert len(code) == 1 and "still_inside_the_outer_code_block" in code[0].text
        assert "```python" in code[0].text and "    ````" in code[0].text
        assert not any("do_not_translate" in b.text for b in blocks if b.kind != "code_block")
        table = next(b for b in blocks if b.kind == "table_row" and "table_only_token" in b.text)
        assert table.meta["headers"] == ["value|unit", "description"]
        assert table.meta["cells"] == ["a|b", "table_only_token"]
        assert "a|b" in table.text and "table_only_token" in table.text

def test_import_refuses_oversize_before_any_catalog_write(service, tmp_path, monkeypatch):
    page = tmp_path / "over.md"
    page.write_bytes(b"x" * 19)
    monkeypatch.setattr(service, "IMPORT_MAX_BYTES", 18)

    def unbounded(*args):
        raise AssertionError("manual import must bound the file read")

    monkeypatch.setattr(Path, "read_bytes", unbounded)
    with pytest.raises(ImportFileError, match="too_large"):
        service.import_manual_file(page, "https://archive.example/over")
    with service.catalog_connection() as db:
        assert db.execute("SELECT count(*) FROM resources").fetchone()[0] == 0
