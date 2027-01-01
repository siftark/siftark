"""classify_file_link 单测（R02-T02）：后缀 ∪ MIME 联合分类。

规则口径（契约 §2.1 / 任务卡）：

- 文件信号（后缀命中扩展集 或 MIME 命中 MIME 集）优先于文章信号——
  保守原则：不确定时宁可只登记，不完整下载；
- 无后缀且无文章 MIME（含 MIME 缺失）→ 不默认文章，按文件登记；
- 无后缀 + text/html / xhtml → 文章（正常网页绝大多数无后缀）；
- is_file_link_url 仅供浏览器快照/渲染层做「打开前」的纯 URL 拦截，
  无后缀不在该层拦（由 HTTP 梯度的响应头分类负责）。
"""

from __future__ import annotations

import pytest

from siftark.identity.files import (
    FILE_SUFFIX_CATEGORIES,
    FileClassification,
    classify_file_link,
    is_file_link_url,
)


class TestSuffixClassification:
    @pytest.mark.parametrize(
        ("url", "label"),
        [
            ("https://example.com/report.pdf", "pdf"),
            ("https://example.com/REPORT.PDF", "pdf"),  # 后缀大小写不敏感
            ("https://example.com/a/b/data.zip?download=1", "archive"),  # 查询串不影响
            ("https://example.com/dataset.parquet#frag", "dataset"),  # fragment 不影响
            ("https://example.com/tarball.tgz", "archive"),
            ("https://example.com/backup.7z", "archive"),
            ("https://example.com/ml/model.gguf", "dataset"),
            ("https://example.com/rows.csv", "dataset"),  # csv-dataset
            ("https://example.com/photo.JPG", "image"),
            ("https://example.com/paper%2Epdf", "pdf"),  # 百分号编码后缀
            ("https://example.com/证书存档.tar.gz", "archive"),  # 多段后缀取最后一段
        ],
    )
    def test_file_suffix(self, url: str, label: str):
        c = classify_file_link(url)
        assert isinstance(c, FileClassification)
        assert c.is_file is True
        assert c.label == label
        assert c.matched_by == "url_suffix"

    def test_article_suffix(self):
        c = classify_file_link("https://example.com/posts/intro.html")
        assert c.is_file is False
        assert c.label == "article"
        assert c.matched_by == "article_suffix"

    def test_trailing_dot_is_no_suffix(self):
        """「report.」这类尾点不算后缀：不能凭空造出文件判定。"""
        c = classify_file_link("https://example.com/report.")
        assert c.matched_by != "url_suffix"

    def test_directory_path_no_suffix(self):
        c = classify_file_link("https://example.com/files/")
        assert c.matched_by == "no_article_signal"


class TestMimeClassification:
    @pytest.mark.parametrize(
        "mime",
        [
            "application/pdf",
            "application/zip",
            "application/octet-stream",
            "application/gzip",
            "application/x-tar",
            "application/x-gtar",  # application/x-.*-tar 模式
            "text/csv",
        ],
    )
    def test_file_mime_no_suffix(self, mime: str):
        c = classify_file_link("https://example.com/download/abc", response_mime=mime)
        assert c.is_file is True
        assert c.matched_by == "response_mime"

    def test_mime_params_stripped(self):
        c = classify_file_link(
            "https://example.com/dl/42", response_mime="application/pdf; name=report.pdf"
        )
        assert c.is_file is True
        assert c.matched_by == "response_mime"

    @pytest.mark.parametrize("mime", ["text/html", "application/xhtml+xml"])
    def test_article_mime(self, mime: str):
        c = classify_file_link("https://example.com/posts/1", response_mime=mime)
        assert c.is_file is False
        assert c.label == "article"
        assert c.matched_by == "article_mime"

    def test_html_mime_with_charset(self):
        c = classify_file_link(
            "https://example.com/posts/1", response_mime="text/html; charset=utf-8"
        )
        assert c.is_file is False

    def test_empty_mime_same_as_missing(self):
        assert classify_file_link("https://example.com/x", response_mime="") == (
            classify_file_link("https://example.com/x")
        )


class TestJointRules:
    def test_file_suffix_beats_html_mime(self):
        """.pdf 后缀 + 服务器误报 text/html：仍按文件（保守不下载）。"""
        c = classify_file_link("https://example.com/a.pdf", response_mime="text/html")
        assert c.is_file is True
        assert c.matched_by == "url_suffix"

    def test_file_mime_beats_article_suffix(self):
        """.html 后缀 + application/pdf：MIME 文件信号优先。"""
        c = classify_file_link("https://example.com/a.html", response_mime="application/pdf")
        assert c.is_file is True
        assert c.matched_by == "response_mime"

    def test_no_suffix_no_mime_not_article(self):
        """铁律：无后缀不默认文章——无任何文章信号即按文件登记。"""
        c = classify_file_link("https://example.com/plain")
        assert c.is_file is True
        assert c.matched_by == "no_article_signal"

    def test_no_suffix_unknown_mime_is_file(self):
        c = classify_file_link("https://example.com/api/data", response_mime="application/json")
        assert c.is_file is True

    def test_content_length_passthrough(self):
        """content_length 只作登记元数据透传，不参与判定。"""
        c = classify_file_link(
            "https://example.com/report.pdf", response_mime="application/pdf", content_length=32777
        )
        assert c.content_length == 32777
        assert c.is_file is True

    def test_frozen(self):
        c = classify_file_link("https://example.com/a.pdf")
        with pytest.raises(AttributeError):
            c.is_file = False  # type: ignore[misc]


class TestSnapshotGateHelper:
    def test_suffix_only_true_for_known_file(self):
        assert is_file_link_url("https://example.com/report.pdf") is True

    def test_false_for_html_suffix(self):
        assert is_file_link_url("https://example.com/post.html") is False

    def test_false_for_no_suffix(self):
        """无后缀不在快照层拦：该形态交给 HTTP 梯度的响应头分类。"""
        assert is_file_link_url("https://example.com/download/abc") is False


class TestCatalog:
    def test_expected_members_present(self):
        """契约点名的形态必须都在扩展集内（防清单意外缩水）。"""
        for suffix in (".pdf", ".zip", ".gz", ".tar", ".parquet", ".csv"):
            assert suffix in FILE_SUFFIX_CATEGORIES
