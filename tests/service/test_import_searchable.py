"""导入正文可检索端到端（R02-T03 主控接线验收，对应 R01-2）。

HTML/Markdown 手动导入后独有正文词必须可检索（此前 documents=0）；
长文后半段命中；MD 不误标 extract_failed；重复导入不重复计费式堆行。
"""

from __future__ import annotations

import sqlite3

from siftark.service import ClipService

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"

MD_UNIQUE = "斑马纹马达是markdown导入的独有探针词"
MD_TAIL = "长文末段的河马夜航灯应当也能被检索到"
HTML_UNIQUE = "镀铬松果只出现在html导入的正文里"


def _hits(cfg, word: str) -> int:
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM documents WHERE text LIKE ?",
            (f"%{word}%",),
        ).fetchone()[0]
    finally:
        conn.close()


def _coverage(cfg, resource_id: str) -> tuple[str, str]:
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        row = conn.execute(
            "SELECT coverage_mode, missing FROM captures WHERE resource_id=?"
            " ORDER BY captured_at DESC LIMIT 1",
            (resource_id,),
        ).fetchone()
        return row[0], row[1]
    finally:
        conn.close()


class TestMarkdownImportSearchable:
    def test_md_body_indexed_and_coverage_honest(self, cfg, make_transport, tmp_path):
        md = (
            "# 标题\n\n开头段落。\n\n中间包含" + MD_UNIQUE + "。\n\n"
            + "铺垫段落。\n" * 60 + "\n末段：" + MD_TAIL + "。\n"
        )
        page = tmp_path / "note.md"
        page.write_text(md, encoding="utf-8")
        svc = ClipService(cfg, transport=make_transport())
        result = svc.import_manual_file(page, ARTICLE_URL)
        assert _hits(cfg, MD_UNIQUE) == 1
        assert _hits(cfg, MD_TAIL) == 1  # 长文后半段命中
        mode, missing = _coverage(cfg, result.resource_id)
        assert mode == "full_text"  # MD 是已取得正文（R01-2 误标修复）
        assert "extract_failed" not in missing

    def test_reimport_does_not_duplicate(self, cfg, make_transport, tmp_path):
        page = tmp_path / "again.md"
        page.write_text(f"# 标题\n\n重复导入包含{MD_UNIQUE}。\n", encoding="utf-8")
        svc = ClipService(cfg, transport=make_transport())
        first = svc.import_manual_file(page, ARTICLE_URL)
        svc.import_manual_file(page, ARTICLE_URL)  # 新 capture，非同 capture 重写
        # 每个 capture 各自一套 span（无跨 capture 重复堆积进同一 capture）
        conn = sqlite3.connect(cfg.catalog_path)
        try:
            per_capture = conn.execute(
                "SELECT capture_id, COUNT(*) FROM documents GROUP BY capture_id"
            ).fetchall()
        finally:
            conn.close()
        assert len(per_capture) == 2  # 两次导入两个 capture
        # 各 capture 段数一致（同内容同分段；无跨 capture 重复堆积）
        assert len({count for _cid, count in per_capture}) == 1
        assert first.duplicate is False


class TestHtmlImportSearchable:
    def test_html_body_indexed(self, cfg, make_transport, tmp_path, load_fixture):
        html = load_fixture("article.html").replace(
            "</article>", f"<p>{HTML_UNIQUE}</p><p>尾部：{MD_TAIL}</p></article>", 1
        )
        page = tmp_path / "page.html"
        page.write_text(html, encoding="utf-8")
        svc = ClipService(cfg, transport=make_transport())
        svc.import_manual_file(page, ARTICLE_URL)
        assert _hits(cfg, HTML_UNIQUE) >= 1
        assert _hits(cfg, MD_TAIL) >= 1

    def test_extract_failure_keeps_honest_state(self, cfg, make_transport, tmp_path):
        """提取失败=partial+extract_failed；短正文提取成功=full_text——
        两种形态都不撒谎（与既有 test_garbage_html_honest_partial 口径一致）。"""
        page = tmp_path / "bad.html"
        page.write_text("<div>not much here</div>", encoding="utf-8")
        svc = ClipService(cfg, transport=make_transport())
        result = svc.import_manual_file(page, "https://example.com/x")
        assert result.state == "completed"
        mode, missing = _coverage(cfg, result.resource_id)
        import json as _json

        parsed = _json.loads(missing)
        if mode != "full_text":
            assert "extract_failed" in parsed
        else:
            assert parsed == []


class TestWebCaptureIndexed:
    def test_web_capture_spans_written(self, cfg, make_transport, load_fixture):
        """收口回归：web capture 管道经 write_document_spans 仍正常写正文。"""
        svc = ClipService(cfg, transport=make_transport())
        svc.capture_url(ARTICLE_URL)
        conn = sqlite3.connect(cfg.catalog_path)
        try:
            n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        finally:
            conn.close()
        assert n > 0
