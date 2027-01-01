"""fetch 层文件闸门与流式上限单测（R02-T02）：全部 MockTransport，零网络。

口径：**应用层 body 迭代**——CountingStream 只在被迭代时计数；「不迭代
文件 body」= 流从未被拉动（consumed_chunks == 0）。这不宣称网络链路
绝对没有传入任何字节（任务卡原话），只断言应用层未消费。
"""

from __future__ import annotations

import httpx
import pytest

from siftark.adapters.web.fetch import (
    MAX_ARTICLE_BYTES,
    FetchedPage,
    FetchOutcome,
    FileHeaders,
    fetch_document,
    fetch_page,
    probe_file_headers,
)
from siftark.policy import NetworkForbidden

PDF_URL = "https://files.example.com/report.pdf"
HTML_URL = "https://blog.example.com/posts/1"
HTML = "<html><head><title>t</title></head><body><p>hello 正文</p></body></html>"


class CountingStream(httpx.SyncByteStream):
    """计数流（复刻 R01 probes.json 的 BinaryStream 形态）。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.consumed_chunks = 0
        self.consumed_bytes = 0

    def __iter__(self):
        for chunk in self._chunks:
            self.consumed_chunks += 1
            self.consumed_bytes += len(chunk)
            yield chunk


def pdf_stream() -> CountingStream:
    return CountingStream([b"%PDF-1.7\n", b"x" * 16384, b"x" * 16384])


def _handler(methods: list[str], stream: CountingStream) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Length": str(9 + 16384 * 2),
                },
            )
        return httpx.Response(
            200, headers={"Content-Type": "application/pdf"}, stream=stream
        )

    return httpx.MockTransport(handler)


class TestFileGateRouting:
    def test_known_suffix_uses_head_only_never_get(self, public_guard):
        """已知文件后缀：只发 HEAD，不发 GET，body 流零消费。"""
        methods: list[str] = []
        stream = pdf_stream()

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(request.method)
            assert request.method == "HEAD", "文件直链不应发出 GET"
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Length": str(9 + 16384 * 2),
                },
            )

        outcome = fetch_document(
            PDF_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert isinstance(outcome, FetchOutcome)
        assert outcome.is_file is True
        assert outcome.page is None
        fh = outcome.file_headers
        assert isinstance(fh, FileHeaders)
        assert fh.method == "head"
        assert fh.status == 200
        assert fh.final_url == PDF_URL
        assert fh.headers["content-type"] == "application/pdf"
        assert fh.headers["content-length"] == str(9 + 16384 * 2)
        assert methods == ["HEAD"]
        assert stream.consumed_chunks == 0

    def test_head_405_falls_back_to_streamed_get(self, public_guard):
        """HEAD 405：流式 GET 取响应头即关，body 迭代 0 次。"""
        methods: list[str] = []
        stream = pdf_stream()

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(request.method)
            if request.method == "HEAD":
                return httpx.Response(405, text="method not allowed")
            return httpx.Response(
                200, headers={"Content-Type": "application/pdf"}, stream=stream
            )

        outcome = fetch_document(
            PDF_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert outcome.is_file is True
        assert outcome.file_headers.method == "get_headers"
        assert methods == ["HEAD", "GET"]
        assert stream.consumed_chunks == 0, "应用层不得迭代文件 body"

    def test_head_501_falls_back_to_streamed_get(self, public_guard):
        methods: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(request.method)
            if request.method == "HEAD":
                return httpx.Response(501, text="not implemented")
            return httpx.Response(
                200, headers={"Content-Type": "application/pdf"}, stream=pdf_stream()
            )

        outcome = fetch_document(
            PDF_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert outcome.file_headers.method == "get_headers"
        assert methods == ["HEAD", "GET"]

    def test_no_suffix_file_detected_from_response_mime(self, public_guard):
        """无后缀文件：GET 响应头 application/octet-stream → 文件，body 零迭代。"""
        stream = pdf_stream()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/octet-stream"},
                stream=stream,
            )

        outcome = fetch_document(
            "https://example.com/download/abc",
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert outcome.is_file is True
        assert outcome.file_headers.method == "get_headers"
        assert outcome.classification.matched_by == "response_mime"
        assert stream.consumed_chunks == 0

    def test_redirect_to_file_body_not_consumed(self, public_guard):
        """无后缀入口 302 跳 .pdf：逐跳跟随到最终文件，body 零迭代。"""
        methods: list[str] = []
        stream = pdf_stream()

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(f"{request.method} {request.url.path}")
            if request.url.path == "/entry":
                return httpx.Response(
                    302, headers={"Location": PDF_URL}, text=""
                )
            return httpx.Response(
                200, headers={"Content-Type": "application/pdf"}, stream=stream
            )

        outcome = fetch_document(
            "https://example.com/entry",
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert outcome.is_file is True
        assert outcome.file_headers.final_url == PDF_URL
        assert methods == ["GET /entry", f"GET {PDF_URL.removeprefix('https://files.example.com')}"]
        assert stream.consumed_chunks == 0

    def test_redirect_hop_into_internal_forbidden(self, public_guard):
        """文件闸门路径同样逐跳过 NetworkGuard：302 跳内网即拒。"""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "example.com":
                return httpx.Response(
                    302, headers={"Location": "http://192.168.0.10/evil"}, text=""
                )
            raise AssertionError("内网跳转目标不应收到请求")

        with pytest.raises(NetworkForbidden):
            fetch_document(
                "https://example.com/entry",
                guard=public_guard,
                transport=httpx.MockTransport(handler),
            )

    def test_article_passes_through_as_page(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, text=HTML, headers={"Content-Type": "text/html; charset=utf-8"}
            )

        outcome = fetch_document(
            HTML_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert outcome.is_file is False
        assert outcome.file_headers is None
        assert isinstance(outcome.page, FetchedPage)
        assert outcome.page.html == HTML
        assert outcome.page.truncated is False

    def test_file_gate_head_errors_map_to_categories(self, public_guard):
        """已知文件链接的探测失败按既有类别折算（404→http_4xx）。"""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="gone")

        outcome = None
        from siftark.adapters.web.fetch import FetchError

        with pytest.raises(FetchError) as ei:
            outcome = fetch_document(
                PDF_URL, guard=public_guard, transport=httpx.MockTransport(handler)
            )
        assert outcome is None
        assert ei.value.category == "http_4xx"
        assert ei.value.status == 404


class TestProbeFileHeaders:
    def test_head_success(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "HEAD"
            return httpx.Response(
                200,
                headers={"Content-Type": "application/pdf", "Content-Length": "32777"},
            )

        fh = probe_file_headers(
            PDF_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert fh.method == "head"
        assert fh.status == 200
        assert fh.headers["content-length"] == "32777"

    def test_head_follows_redirects(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/old.pdf":
                return httpx.Response(
                    301, headers={"Location": PDF_URL}, text=""
                )
            return httpx.Response(200, headers={"Content-Type": "application/pdf"})

        fh = probe_file_headers(
            "https://files.example.com/old.pdf",
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert fh.final_url == PDF_URL

    def test_guard_checked_before_any_request(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("内网目标不应发出请求")

        with pytest.raises(NetworkForbidden):
            probe_file_headers(
                "http://127.0.0.1:8000/x.pdf",
                guard=public_guard,
                transport=httpx.MockTransport(handler),
            )


class TestArticleStreamingCap:
    def test_default_cap_is_8mib(self):
        assert MAX_ARTICLE_BYTES == 8 * 1024 * 1024

    def test_small_page_not_truncated(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, text=HTML, headers={"Content-Type": "text/html; charset=utf-8"}
            )

        page = fetch_page(
            HTML_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert page.html == HTML
        assert page.truncated is False
        assert page.body_bytes == len(HTML.encode("utf-8"))

    def test_oversize_truncated_at_cap(self, public_guard):
        """超过上限（有 Content-Length）：保留恰好上限字节，声明长度足以
        判定截断——读满即停，探测块（c*80）一个字节都不拉。"""
        stream = CountingStream([b"a" * 40, b"b" * 60, b"c" * 80])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "text/html; charset=utf-8",
                    "Content-Length": "180",
                },
                stream=stream,
            )

        page = fetch_page(
            HTML_URL,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
            max_article_bytes=100,
        )
        assert page.truncated is True
        assert page.body_bytes == 100
        assert stream.consumed_bytes == 100, "声明长度已知超限时读满上限即停"
        assert page.html == "a" * 40 + "b" * 60

    def test_oversize_without_content_length_still_capped(self, public_guard):
        """无 Content-Length：截断的发现需要多拉一块（块粒度由发送方
        决定，应用层无法部分拉取），但保留字节严格不超过上限。"""
        stream = CountingStream([b"a" * 60, b"b" * 60])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=stream,
            )

        page = fetch_page(
            HTML_URL,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
            max_article_bytes=100,
        )
        assert page.truncated is True
        assert page.body_bytes == 100
        assert stream.consumed_bytes == 120, "至多多拉探测截断所需的一块"
        assert page.html == "a" * 60 + "b" * 40

    def test_exactly_cap_not_truncated(self, public_guard):
        """恰好等于上限：不算截断。"""
        stream = CountingStream([b"a" * 60, b"b" * 40])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=stream,
            )

        page = fetch_page(
            HTML_URL,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
            max_article_bytes=100,
        )
        assert page.truncated is False
        assert page.body_bytes == 100

    def test_fetch_document_honors_module_cap(self, public_guard, monkeypatch):
        """fetch_document 不传参时读模块常量（monkeypatch 可生效）。"""
        from siftark.adapters.web import fetch as fetch_mod

        monkeypatch.setattr(fetch_mod, "MAX_ARTICLE_BYTES", 50)
        stream = CountingStream([b"x" * 200])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=stream,
            )

        outcome = fetch_document(
            HTML_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert outcome.is_file is False
        assert outcome.page.truncated is True
        assert outcome.page.body_bytes == 50
        assert stream.consumed_bytes == 200, "首块整块拉取（块粒度无法部分拉）"

    def test_error_response_body_not_read(self, public_guard):
        """非 2xx：状态码来自响应头，错误体不读。"""
        stream = CountingStream([b"SECRET-BODY-XYZ" * 10])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                403,
                headers={"Content-Type": "text/html; charset=utf-8"},
                stream=stream,
            )

        from siftark.adapters.web.fetch import FetchError

        with pytest.raises(FetchError) as ei:
            fetch_page(HTML_URL, guard=public_guard, transport=httpx.MockTransport(handler))
        assert ei.value.category == "http_4xx"
        assert stream.consumed_chunks == 0, "错误响应体不应被读入"

    def test_utf8_content_decoded(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=HTML.encode("utf-8"),
                headers={"Content-Type": "text/html; charset=utf-8"},
            )

        page = fetch_page(
            HTML_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert "正文" in page.html
