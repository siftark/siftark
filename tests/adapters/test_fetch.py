"""fetch_page 单测：全部 httpx.MockTransport，零网络。"""

from __future__ import annotations

import socket

import httpx
import pytest

from siftark.adapters.web.fetch import USER_AGENT, FetchedPage, FetchError, fetch_page
from siftark.policy import NetworkForbidden

PAGE_URL = "https://blog.example.com/posts/1"
HTML = "<html><head><title>t</title></head><body><p>hello</p></body></html>"


def _never_reached(request: httpx.Request) -> httpx.Response:
    raise AssertionError("此请求不应发出（guard 应在请求前拒绝）")


def _html_response(html: str = HTML) -> httpx.Response:
    return httpx.Response(
        200, text=html, headers={"Content-Type": "text/html; charset=utf-8"}
    )


class TestHappyPath:
    def test_200_returns_fetched_page(self, public_guard):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return _html_response()

        page = fetch_page(PAGE_URL, guard=public_guard, transport=httpx.MockTransport(handler))
        assert isinstance(page, FetchedPage)
        assert page.status == 200
        assert page.html == HTML
        assert page.final_url == PAGE_URL
        assert page.headers["content-type"] == "text/html; charset=utf-8"
        assert seen, "transport handler must have been called"

    def test_browser_user_agent_sent(self, public_guard):
        uas = []

        def handler(request: httpx.Request) -> httpx.Response:
            uas.append(request.headers.get("user-agent"))
            return _html_response()

        fetch_page(PAGE_URL, guard=public_guard, transport=httpx.MockTransport(handler))
        assert uas == [USER_AGENT]

    def test_result_is_frozen(self, public_guard):
        page = fetch_page(
            PAGE_URL, guard=public_guard, transport=httpx.MockTransport(lambda r: _html_response())
        )
        with pytest.raises(AttributeError):
            page.status = 500  # type: ignore[misc]


class TestErrorCategories:
    def test_http_404(self, public_guard):
        transport = httpx.MockTransport(lambda r: httpx.Response(404, text="not found"))
        with pytest.raises(FetchError) as ei:
            fetch_page(PAGE_URL, guard=public_guard, transport=transport)
        assert ei.value.category == "http_4xx"
        assert ei.value.status == 404

    def test_http_500(self, public_guard):
        transport = httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))
        with pytest.raises(FetchError) as ei:
            fetch_page(PAGE_URL, guard=public_guard, transport=transport)
        assert ei.value.category == "http_5xx"
        assert ei.value.status == 500

    def test_timeout(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("timed out")

        with pytest.raises(FetchError) as ei:
            fetch_page(PAGE_URL, guard=public_guard, transport=httpx.MockTransport(handler))
        assert ei.value.category == "timeout"

    def test_dns_error(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            try:
                raise socket.gaierror(-2, "Name or service not known")
            except socket.gaierror as cause:
                raise httpx.ConnectError("dns failed") from cause

        with pytest.raises(FetchError) as ei:
            fetch_page(PAGE_URL, guard=public_guard, transport=httpx.MockTransport(handler))
        assert ei.value.category == "dns_error"

    def test_network_error(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        with pytest.raises(FetchError) as ei:
            fetch_page(PAGE_URL, guard=public_guard, transport=httpx.MockTransport(handler))
        assert ei.value.category == "network_error"

    def test_error_message_carries_no_body(self, public_guard):
        transport = httpx.MockTransport(lambda r: httpx.Response(403, text="SECRET-BODY-XYZ"))
        with pytest.raises(FetchError) as ei:
            fetch_page(PAGE_URL, guard=public_guard, transport=transport)
        assert "SECRET-BODY-XYZ" not in str(ei.value)
        assert ei.value.category == "http_4xx"

    def test_unknown_category_rejected(self):
        with pytest.raises(ValueError):
            FetchError("catastrophe")


class TestGuardEnforcement:
    def test_internal_ip_forbidden_before_transport(self, public_guard):
        """guard 前置：内网 URL 在任何请求发出前即拒。"""

        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("内网目标不应发出请求")

        with pytest.raises(NetworkForbidden) as ei:
            fetch_page(
                "http://127.0.0.1:8000/admin",
                guard=public_guard,
                transport=httpx.MockTransport(handler),
            )
        assert ei.value.category == "internal_target"

    def test_localhost_name_forbidden(self, public_guard):
        with pytest.raises(NetworkForbidden):
            fetch_page(
                "http://localhost/x",
                guard=public_guard,
                transport=httpx.MockTransport(_never_reached),
            )

    def test_scheme_forbidden(self, public_guard):
        with pytest.raises(NetworkForbidden) as ei:
            fetch_page(
                "ftp://blog.example.com/f",
                guard=public_guard,
                transport=httpx.MockTransport(_never_reached),
            )
        assert ei.value.category == "scheme_forbidden"

    def test_redirect_hop_into_internal_target_forbidden(self, public_guard):
        """公网入口 302 跳内网：逐跳闸门必须拦下。"""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "blog.example.com":
                return httpx.Response(
                    302, headers={"Location": "http://192.168.0.10/evil"}, text=""
                )
            raise AssertionError("内网跳转目标不应收到请求")

        with pytest.raises(NetworkForbidden):
            fetch_page(
                PAGE_URL, guard=public_guard, transport=httpx.MockTransport(handler)
            )


class TestRedirects:
    def test_follows_redirect_to_final_url(self, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/posts/1":
                return httpx.Response(
                    301, headers={"Location": "https://blog.example.com/posts/1-final"}, text=""
                )
            return _html_response()

        page = fetch_page(
            PAGE_URL, guard=public_guard, transport=httpx.MockTransport(handler)
        )
        assert page.final_url == "https://blog.example.com/posts/1-final"
        assert page.status == 200
