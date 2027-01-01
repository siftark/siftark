"""extract_article 单测：元数据提取 + 结构保留 Markdown 转换逐项断言。"""

from __future__ import annotations

from siftark.adapters.web.extract import ExtractedArticle, extract_article

URL = "https://blog.example.com/posts/local-first-library"


class TestMetadata:
    def test_meta_extraction(self, load_fixture):
        article = extract_article(load_fixture("article.html"), URL)
        assert isinstance(article, ExtractedArticle)
        assert article.title == "构建本地优先收藏库：动机、架构与第一步"
        assert article.author == "张三"
        assert article.published_at == "2026-09-01T08:00:00+08:00"

    def test_no_meta_means_none_not_guessed(self):
        """无 meta 时 author/published 为 None（不猜）；标题回退 <title>。"""
        html = (
            "<html><head><title>裸标题</title></head><body>"
            "<article><p>" + "一段足够长的正文内容。" * 20 + "</p></article>"
            "</body></html>"
        )
        article = extract_article(html, URL)
        assert article.author is None
        assert article.published_at is None
        assert article.title == "裸标题"


class TestStructureConversion:
    """p/h1/pre 围栏/ul/table/加粗/链接 逐项断言（任务卡测试要求）。"""

    @classmethod
    def article_md(cls, load_fixture) -> str:
        return extract_article(load_fixture("article.html"), URL).content_md

    def test_h1_heading(self, load_fixture):
        assert "# 构建本地优先收藏库：动机、架构与第一步" in self.article_md(load_fixture)

    def test_paragraph_text(self, load_fixture):
        md = self.article_md(load_fixture)
        assert "这是第一段正文，讲述本地优先收藏库的动机与背景。" in md

    def test_bold(self, load_fixture):
        assert "**政策闸门**" in self.article_md(load_fixture)

    def test_italic(self, load_fixture):
        assert "*身份解析*" in self.article_md(load_fixture)

    def test_link_absolute(self, load_fixture):
        assert "[设计笔记](https://blog.example.com/wiki/clip-design)" in self.article_md(
            load_fixture
        )

    def test_fenced_code_block_with_language(self, load_fixture):
        md = self.article_md(load_fixture)
        assert "```python\ndef capture(url: str) -> str:" in md
        assert '    """把一个链接变成一个资料包。"""' in md
        assert "    return fetch(url).html\n```" in md

    def test_unordered_list(self, load_fixture):
        md = self.article_md(load_fixture)
        assert "- 第一点：视频语音识别与视觉理解必须获得用户明示授权" in md
        assert "- 第二点：文件资源默认只登记不下载" in md

    def test_table(self, load_fixture):
        md = self.article_md(load_fixture)
        assert "| 模块名称 | 规模标注 | 当前状态说明 |" in md
        assert "| --- | --- | --- |" in md
        assert "| policy 政策引擎 | M 中等规模 | 已完成并通过全部离线测试门禁 |" in md

    def test_images_kept_absolute(self, load_fixture):
        md = self.article_md(load_fixture)
        assert "![管道结构示意图](https://cdn.example.com/img/pipeline-diagram.png)" in md
        assert "![资料包目录布局图](https://cdn.example.com/img/package-layout.png)" in md

    def test_embedded_video_placeholder(self, load_fixture):
        md = self.article_md(load_fixture)
        assert "<!-- embedded media: https://www.youtube.com/embed/dQw4w9WgXcQ -->" in md

    def test_relative_link_absolutized(self):
        html = (
            "<html><head><title>t</title></head><body><article>"
            "<p>正文内容足够长足够长足够长足够长足够长，"
            '<a href="/wiki/relative">相对链接</a> 出现在段落里。</p>'
            "</article></body></html>"
        )
        article = extract_article(html, URL)
        assert "[相对链接](https://blog.example.com/wiki/relative)" in article.content_md

    def test_dropped_generic_iframe_readded_as_placeholder(self):
        """readability 会丢非视频站 iframe：原始 article 容器扫描回补占位注释。"""
        html = (
            "<html><head><title>t</title></head><body><article>"
            "<p>正文内容足够长足够长足够长足够长足够长，介绍下面的嵌入播放器。</p>"
            '<iframe src="https://player.example.com/embed/xyz"></iframe>'
            "</article></body></html>"
        )
        article = extract_article(html, URL)
        assert "<!-- embedded media: https://player.example.com/embed/xyz -->" in article.content_md

    def test_blockquote(self):
        html = (
            "<html><head><title>t</title></head><body><article>"
            "<p>正文内容足够长足够长足够长足够长足够长，下面是引文。</p>"
            "<blockquote><p>被引用的一句话。</p></blockquote>"
            "</article></body></html>"
        )
        article = extract_article(html, URL)
        assert "> 被引用的一句话。" in article.content_md

    def test_nested_list_indent(self):
        # 注：readability 会清理文本量 < min_text_length(25) 的列表节点，
        # 嵌套列表的条目文本必须足够长才能在 content_html 里存活
        html = (
            "<html><head><title>t</title></head><body><article>"
            "<p>正文内容必须足够长，可读性算法才会保留后面的嵌套列表结构。"
            "这里补足篇幅：本地优先收藏库的第一原则是数据归属权在自己手里，"
            "第二原则是一切失败必须如实上报，第三原则是敏感操作必须先过政策闸门。"
            "把这些原则展开成带子项的清单正是本文要验证的结构保留能力。</p>"
            "<ul><li>外层第一项：讲数据归属与导出能力的底层要求"
            "<ul><li>内层项甲：导出必须是完整且机器可读的开放格式，不允许私有封存</li>"
            "<li>内层项乙：目录库与文件系统的清单必须双向一致可核对</li></ul></li>"
            "<li>外层第二项：讲失败上报的纪律与脱敏类别表</li></ul>"
            "</article></body></html>"
        )
        article = extract_article(html, URL)
        assert "- 外层第一项：讲数据归属与导出能力的底层要求" in article.content_md
        assert (
            "  - 内层项甲：导出必须是完整且机器可读的开放格式，不允许私有封存" in article.content_md
        )
        assert "- 外层第二项：讲失败上报的纪律与脱敏类别表" in article.content_md


class TestParagraphs:
    def test_paragraphs_are_plain_text_in_order(self, load_fixture):
        article = extract_article(load_fixture("article.html"), URL)
        assert article.paragraphs, "article fixture must yield paragraphs"
        assert article.paragraphs[0].startswith("这是第一段正文")
        for para in article.paragraphs:
            # 纯文本：不含任何 Markdown 语法标记
            assert "**" not in para and "[" not in para and "`" not in para

    def test_content_html_is_readability_summary(self, load_fixture):
        article = extract_article(load_fixture("article.html"), URL)
        assert "readabilityBody" in article.content_html or "<h1>" in article.content_html

    def test_image_title_preserved_and_standalone_figure_img_survives(self):
        """R14-T03/REV08：img@title 随图保留；figure/div 直挂图（无 p
        包裹）不再被静默丢弃，figcaption 图注保留为邻近文本块。"""
        img = "https://cdn.example.com/img/x.png"
        html = (
            "<html><head><title>t</title></head><body><article><h1>H</h1>"
            "<p>足够长的正文段落，确保可读性判定不触发过短分支正常工作。</p>"
            f'<figure><img src="{img}" alt="替代文字" title="图题文字">'
            "<figcaption>可靠图注</figcaption></figure>"
            "<p>收尾段落文字。</p></article></body></html>"
        )
        article = extract_article(html, "https://x.example/p")
        assert f'![替代文字]({img} "图题文字")' in article.content_md
        assert "可靠图注" in article.content_md
        no_title = extract_article(
            "<html><body><article><h1>H</h1><p>足够长的正文内容确保判定正常。</p>"
            f'<p><img src="{img}" alt="无题图"></p></article></body></html>',
            "https://x.example/p",
        )
        assert f"![无题图]({img})" in no_title.content_md
        assert f'![无题图]({img} "' not in no_title.content_md  # 无 title 不虚构

    def test_li_with_p_and_pre_preserves_content(self):
        """ADAPT-BUG-02: <p> and <pre> children inside <li> must not be dropped."""
        import lxml.html

        from siftark.adapters.web.extract import _render_children

        html = (
            "<div><ul>"
            "<li><p>First list item wrapped in a paragraph tag with useful details.</p></li>"
            "<li><p>Second item with code sample.</p><pre><code>print(1)</code></pre></li>"
            "<li>Plain third item with regular inline text content.</li>"
            "</ul></div>"
        )
        md = _render_children(lxml.html.fromstring(html), URL)
        assert "- First list item wrapped in a paragraph tag with useful details." in md
        assert "- Second item with code sample." in md
        assert "print(1)" in md
        assert "- Plain third item with regular inline text content." in md

    def test_nested_fence_br_in_pre_and_nested_table(self):
        """ADAPT-BUG-15: dynamic fence length, <br> -> newline, no nested table row hoisting."""
        import lxml.html

        from siftark.adapters.web.extract import _render_children

        html = (
            "<div>"
            "<pre><code>```md\nhello\n```</code></pre>"
            "<pre>line1<br/>line2<br/>line3</pre>"
            "<table><tr><th>K</th><th>V</th></tr>"
            "<tr><td>outer</td><td><table><tr><td>inner1</td></tr></table></td></tr>"
            "</table></div>"
        )
        md = _render_children(lxml.html.fromstring(html), URL)
        assert "````\n```md\nhello\n```\n````" in md
        assert "line1\nline2\nline3" in md
        table_lines = [line for line in md.splitlines() if line.startswith("|")]
        assert len(table_lines) == 3  # header + sep + 1 outer row (inner row not hoisted)
        assert "inner1" in table_lines[2]

    def test_empty_html_and_relative_embed_resolution(self):
        """ADAPT-BUG-24: empty HTML never crashes; relative embeds resolve against page URL."""
        empty = extract_article("", URL)
        assert empty.title == "" and empty.content_md == "" and empty.paragraphs == []
        html = (
            "<html><head><title>t</title></head><body><article>"
            "<p>Long enough article text to make readability keep the container while "
            "dropping the non-video iframe below so fallback recovery resolves it.</p>"
            '<iframe src="/embed/demo-player"></iframe>'
            "</article></body></html>"
        )
        md = extract_article(html, "https://blog.example.com/posts/1").content_md
        assert "<!-- embedded media: https://blog.example.com/embed/demo-player -->" in md
