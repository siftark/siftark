"""parse_article 单测：标准件全字段提取、变体宽容、code fence 不当结构节。

全部离线：fixture 文本由 conftest 自制，不读真实库根。
"""

from siftark.backfill import ArticleMeta, ParseFailure, parse_article


class TestStandardArticle:
    def test_full_metadata_fields(self, texts):
        meta = parse_article(texts.standard, "2026-10-04-alpha.md")
        assert isinstance(meta, ArticleMeta)
        assert meta.title == "自制测试文章标题"
        assert meta.url == "https://example.com/posts/alpha"
        assert meta.tags == ("post", "教程")
        assert meta.author == "测试作者"
        assert meta.archived_date == "2026-10-04"
        assert meta.snapshot_path == "../assets/alpha-slug/2026-10-04-顶部.webp"

    def test_published_date_keeps_raw_string_with_annotation(self, texts):
        meta = parse_article(texts.standard, "a.md")
        assert isinstance(meta, ArticleMeta)
        # 注记保留原串，不做日期语义解析
        assert meta.published_raw == "2026-05-21（最后回复 2026-09-19）"

    def test_summary_bullets_extracted(self, texts):
        meta = parse_article(texts.standard, "a.md")
        assert isinstance(meta, ArticleMeta)
        assert meta.summary_bullets == ("**第一要点**：要点一正文。", "第二要点正文。")

    def test_full_text_strips_leading_note_and_separator(self, texts):
        meta = parse_article(texts.standard, "a.md")
        assert isinstance(meta, ArticleMeta)
        assert "以下为归档时全文" not in meta.full_text
        assert "真实分隔线前的说明尾行。" not in meta.full_text
        assert not any(line.strip() == "---" for line in meta.full_text.splitlines())
        assert meta.full_text.startswith("# 原文大标题")
        assert meta.full_text.rstrip().endswith("正文尾段。")

    def test_fence_inside_note_is_not_structural(self, texts):
        """说明段代码块里的 ``---`` 与 ``## 要点摘录`` 不得截断/切换结构。"""
        meta = parse_article(texts.standard, "a.md")
        assert isinstance(meta, ArticleMeta)
        # 若把 fence 里的 --- 当分隔线，正文会被腰斩（只剩 fence 后的尾巴）
        assert "# 原文大标题" in meta.full_text
        assert "正文第一段。" in meta.full_text
        # 若把 fence 里的 ## 要点摘录 当结构节，正文会提前开始（混入说明段）
        assert "以下为归档时全文" not in meta.full_text

    def test_paragraphs_drop_fence_content_keep_original_headings(self, texts):
        meta = parse_article(texts.standard, "a.md")
        assert isinstance(meta, ArticleMeta)
        assert meta.paragraphs == (
            "# 原文大标题",
            "正文第一段。",
            "## 原文小节标题",
            "正文第二段，含[链接](https://example.com/x)。",
            "正文尾段。",
        )
        # code fence 内容在 paragraphs 中剔除，但在 full_text 中逐字保留
        assert all("echo hello" not in p for p in meta.paragraphs)
        assert all("# 代码块里的" not in p for p in meta.paragraphs)
        assert "echo hello" in meta.full_text
        assert "# 代码块里的 # 与 ## 不当结构节" in meta.full_text


class TestVariants:
    def test_missing_snapshot_and_author_tolerated(self, texts):
        meta = parse_article(texts.minimal, "b.md")
        assert isinstance(meta, ArticleMeta)
        assert meta.snapshot_path is None
        assert meta.author is None
        assert meta.tags == ("post",)
        assert meta.summary_bullets == ("唯一要点。",)
        assert meta.paragraphs == ("只有一段正文。",)

    def test_no_structural_sections_tolerated(self, texts):
        meta = parse_article(texts.bare, "c.md")
        assert isinstance(meta, ArticleMeta)
        assert meta.url == "https://example.com/only-meta"
        assert meta.summary_bullets == ()
        assert meta.full_text == ""
        assert meta.paragraphs == ()

    def test_missing_url_is_failure(self, texts):
        assert parse_article(texts.no_url, "no-url.md") == ParseFailure("no-url.md", "no_url")

    def test_empty_and_whitespace_files(self, texts):
        assert parse_article(texts.empty, "e.md") == ParseFailure("e.md", "empty")
        assert parse_article(texts.whitespace, "w.md") == ParseFailure("w.md", "empty")

    def test_first_line_not_h1_is_unparseable(self, texts):
        assert parse_article(texts.not_h1, "x.md") == ParseFailure("x.md", "unparseable")

    def test_bom_prefix_tolerated(self, texts):
        meta = parse_article("\ufeff" + texts.minimal, "bom.md")
        assert isinstance(meta, ArticleMeta)
        assert meta.title == "无快照无作者文章"
