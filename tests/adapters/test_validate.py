"""classify_page 单测（HTTP 200 ≠ 正文，铁律 6）：五个 fixture 各归其位。"""

from __future__ import annotations

import pytest

from siftark.adapters.web.validate import PAGE_FAILURES, PageVerdict, classify_page

URL = "https://blog.example.com/posts/1"


class TestFixtureClassification:
    def test_article_ok(self, load_fixture):
        verdict = classify_page(load_fixture("article.html"), URL)
        assert verdict == PageVerdict(ok=True, failure=None)

    def test_captcha_page(self, load_fixture):
        verdict = classify_page(load_fixture("captcha.html"), URL)
        assert verdict.ok is False
        assert verdict.failure == "captcha_page"

    def test_login_wall(self, load_fixture):
        verdict = classify_page(load_fixture("login_wall.html"), URL)
        assert verdict.ok is False
        assert verdict.failure == "login_wall"

    def test_preview_page(self, load_fixture):
        verdict = classify_page(load_fixture("preview.html"), URL)
        assert verdict.ok is False
        assert verdict.failure == "preview_page"

    def test_empty_shell(self, load_fixture):
        verdict = classify_page(load_fixture("shell.html"), URL)
        assert verdict.ok is False
        assert verdict.failure == "empty_shell"


class TestHeuristicEdges:
    def test_too_short_with_structure(self):
        """有结构但正文 < 50 字符：too_short（而非 empty_shell）。"""
        verdict = classify_page("<html><body><p><b>太短</b></p></body></html>", URL)
        assert verdict.failure == "too_short"

    def test_long_page_with_captcha_word_is_ok(self):
        """长文里偶现验证关键词不误伤：无表单 + 文本量超阈值。"""
        long_text = "正常正文，" * 300
        html = f"<html><body><div><p>{long_text}</p></div></body></html>"
        assert classify_page(html, URL).ok is True

    def test_long_page_with_login_word_is_ok(self):
        """长文导航里出现「登录」但不带登录表单特征：不判登录墙。"""
        long_text = "正常正文，" * 300
        html = (
            "<html><body><nav><a href='/l'>登录</a></nav>"
            f"<article><p>{long_text}</p></article></body></html>"
        )
        assert classify_page(html, URL).ok is True

    def test_long_page_with_preview_word_is_ok(self):
        """超阈值的页面含预览关键词不误伤（预览判定有文本量上限）。"""
        long_text = "这是一篇很长的正文内容，里面顺带提到「预览」这个词，" * 60
        html = f"<html><body><article><p>{long_text}</p></article></body></html>"
        assert classify_page(html, URL).ok is True

    def test_form_without_login_feature_is_ok(self):
        """有表单（如搜索框）但无登录特征 + 足够正文：不判登录墙。"""
        long_text = "正常正文，" * 300
        html = (
            "<html><body><form action='/search'><input type='text' name='q'></form>"
            f"<article><p>{long_text}</p></article></body></html>"
        )
        assert classify_page(html, URL).ok is True

    def test_shell_with_structural_element_is_not_empty_shell(self):
        """JS 壳但带一个有内容的 p：不判 empty_shell（落 too_short）。"""
        html = (
            "<html><head><script>var a=1;</script></head>"
            "<body><div id='app'></div><p>载入中</p></body></html>"
        )
        verdict = classify_page(html, URL)
        assert verdict.failure == "too_short"

    def test_failure_enum_complete(self):
        assert {
            "captcha_page", "login_wall", "preview_page", "empty_shell", "too_short"
        } == PAGE_FAILURES

    @pytest.mark.parametrize(
        "html",
        [
            "<html><body><div id='app'></div></body></html>",
            "",
        ],
        ids=["bare-empty-div", "empty-string"],
    )
    def test_nothing_usable_is_empty_shell(self, html):
        assert classify_page(html, URL).failure == "empty_shell"

    def test_noscript_style_stripped_when_head_style_present(self):
        """ADAPT-BUG-01: drop_tree during iter must not skip <noscript><style>."""
        css = "body{color:red;background:white;}" * 10
        html = (
            f"<html><head><style>x{{}}</style></head>"
            f"<body><noscript><style>{css}</style>JS required</noscript></body></html>"
        )
        assert classify_page(html, URL) == PageVerdict(ok=False, failure="empty_shell")

    def test_spa_shell_with_header_and_nav_is_empty_shell(self):
        """ADAPT-BUG-17: site chrome (<header>/<nav>) does not count as article content."""
        html = (
            "<html><body><header><h1>MyApp</h1><nav><a href='/'>Home</a></nav></header>"
            "<div id='root'></div></body></html>"
        )
        assert classify_page(html, URL) == PageVerdict(ok=False, failure="empty_shell")

    def test_short_docs_not_false_positive_captcha_login_or_preview(self):
        """ADAPT-BUG-17: benign short docs mentioning verify/author/preview pass."""
        verify_doc = (
            "<html><body><form action='/search'><input name='q'></form>"
            "<article><p>Use sha256sum to verify your download checksum after installing "
            "the release archive on your workstation cleanly.</p></article></body></html>"
        )
        assert classify_page(verify_doc, URL).ok is True

        author_doc = (
            "<html><body><form id='author-search' action='/authors'><input name='q'></form>"
            "<article><p>Browse documentation guides and release notes written by "
            "project maintainers across every supported platform.</p></article></body></html>"
        )
        assert classify_page(author_doc, URL).ok is True

        preview_doc = (
            "<html><body><article><p>这个编辑器提供实时 Markdown 预览能力，"
            "输入标题、列表和代码块后右侧会同步更新排版效果，方便写作校对。</p></article></body></html>"
        )
        assert classify_page(preview_doc, URL).ok is True
