"""Public Agent network guards; distinct module name from the policy guard tests."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from siftark.agent.network import PublicNetwork, PublicWebError
from siftark.policy import NetworkGuard


def network(policy, handler):
    return PublicNetwork(
        policy,
        guard=NetworkGuard(policy, resolver=lambda host: ["93.184.216.34"]),
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/private",
        "http://localhost",
        "http://10.0.0.1",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]",
        "http://2130706433",
        "file:///etc/passwd",
        "http://[::ffff:127.0.0.1]",
    ],
)
def test_public_reader_refuses_internal_before_request(policy, url):
    requests = []
    net = network(policy, lambda request: requests.append(request))
    with pytest.raises(PublicWebError) as raised:
        asyncio.run(net.read(url))
    assert raised.value.category == "target_refused"
    assert requests == []


def test_public_reader_refuses_dns_internal_and_credential_url(policy):
    net = PublicNetwork(policy, guard=NetworkGuard(policy, resolver=lambda host: ["10.1.2.3"]))
    with pytest.raises(PublicWebError) as raised:
        asyncio.run(net.read("https://evil.example/"))
    assert raised.value.category == "target_refused"
    for url in (
        "https://user:password@example.com",
        "https://example.com?token=abcdefghijklmnopqrst",
    ):
        with pytest.raises(PublicWebError) as raised:
            asyncio.run(net.read(url))
        assert raised.value.category == "credential_url_refused"


@pytest.mark.parametrize(
    "query",
    [
        "%74oken=FAKE-CREDENTIAL",
        "api%5Fkey=FAKE-CREDENTIAL",
        "%63ookie=FAKE-CREDENTIAL",
        "%2574oken=FAKE-CREDENTIAL",
        "access%5Ftoken=",
        "q=token%3DFAKE-CREDENTIAL",
        "X-Amz-%53ignature=FAKE-CREDENTIAL",
        "my-%74oken=FAKE-CREDENTIAL",
    ],
)
def test_decoded_credential_query_keys_and_values_refused_before_request(policy, query):
    requests = []
    net = network(policy, lambda request: requests.append(request))
    with pytest.raises(PublicWebError) as raised:
        asyncio.run(net.read("https://example.com/article?" + query))
    assert raised.value.category == "credential_url_refused"
    assert requests == []


def test_normal_percent_encoded_public_path_and_query_are_preserved(policy):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(
            200, headers={"content-type": "text/html"}, text="<p>公开资料正文。</p>"
        )

    url = "https://example.com/%E4%B8%AD%E6%96%87?q=%E5%B7%A5%E5%85%B7"
    page = asyncio.run(network(policy, handler).read(url))
    assert page.url == url and requests == [url]


def test_encoded_credential_redirect_is_refused_at_next_hop(policy):
    requests = []

    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"location": "/article?%74oken=FAKE-CREDENTIAL"})

    with pytest.raises(PublicWebError) as raised:
        asyncio.run(network(policy, handler).read("https://example.com/start"))
    assert raised.value.category == "credential_url_refused"
    assert requests == ["https://example.com/start"]


def test_each_redirect_is_guarded_before_fetch(policy):
    visited = []

    def handler(request):
        visited.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/private"})

    with pytest.raises(PublicWebError) as raised:
        asyncio.run(network(policy, handler).read("https://example.com/article"))
    assert raised.value.category == "target_refused"
    assert visited == ["https://example.com/article"]


def test_known_file_link_registers_without_network(policy):
    visited = []
    page = asyncio.run(
        network(policy, lambda request: visited.append(request)).read(
            "https://example.com/report.pdf"
        )
    )
    assert page.status == "file_register"
    assert not page.text
    assert visited == []


def test_mime_file_never_iterates_body(policy):
    class NoBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise AssertionError("file body must never be consumed")
            yield b""  # pragma: no cover

    net = network(
        policy,
        lambda request: httpx.Response(
            200, headers={"content-type": "application/pdf"}, stream=NoBody()
        ),
    )
    page = asyncio.run(net.read("https://example.com/asset"))
    assert page.status == "file_register"


def test_html_reading_is_bounded_and_markup_not_model_instructions(policy):
    html = (
        "<html><title>公共资料</title><body><article><p>普通资料正文。</p>"
        + "<p>补充材料</p>" * 100_000
        + "</article></body></html>"
    )
    net = network(
        policy,
        lambda request: httpx.Response(
            200, headers={"content-type": "text/html; charset=utf-8"}, text=html
        ),
    )
    page = asyncio.run(net.read("https://example.com/article"))
    assert page.truncated is True
    assert len(page.text) <= 40_000
    assert page.title == "公共资料"


def test_needs_login_failure_not_disguised_as_content(policy):
    net = network(policy, lambda request: httpx.Response(403, text="private error token=secret"))
    with pytest.raises(PublicWebError) as raised:
        asyncio.run(net.read("https://example.com/article"))
    assert raised.value.category == "needs_login"
    assert "token" not in str(raised.value)


def test_total_time_limit(policy, monkeypatch):
    async def slow(request):
        await asyncio.sleep(0.2)
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<p>正文</p>")

    monkeypatch.setattr("siftark.agent.network.WEB_DEADLINE_SECONDS", 0.01)
    with pytest.raises(PublicWebError) as raised:
        asyncio.run(network(policy, slow).read("https://example.com/article"))
    assert raised.value.category == "timeout"


def test_search_returns_locators_and_filters_internal_results(policy):
    from siftark.plugins import Plugin, SearchProvider, register_plugin

    register_plugin(
        Plugin(
            name="test-search-plugin",
            search_providers=(
                SearchProvider(
                    id="fake",
                    display_name="Fake Search",
                    search=lambda _query, limit=5: [
                        {
                            "url": "https://example.com/guide",
                            "title": "指南",
                            "snippet": "真实搜索摘要",
                        },
                        {
                            "url": "http://127.0.0.1/private",
                            "title": "内网",
                            "snippet": "不应放行",
                        },
                    ],
                ),
            ),
        )
    )
    net = network(policy, lambda _req: httpx.Response(500))
    result = asyncio.run(net.search("工具安全"))
    assert len(result) == 1
    assert result[0]["url"] == "https://example.com/guide"
    assert "引用前需要读取" in result[0]["notice"]


def test_search_unconfigured_is_honest_error(policy):
    net = network(policy, lambda _req: httpx.Response(500))
    with pytest.raises(PublicWebError) as raised:
        asyncio.run(net.search("工具安全"))
    assert raised.value.category == "search_unconfigured"


def test_search_builtin_tavily_keeps_targets_guarded_and_snippets_uncitable(policy, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    requested = []

    def handler(request):
        requested.append(request.url.host)
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": "https://example.com/docs",
                        "title": "官方文档",
                        "content": "工具调用文档与示例。",
                    },
                    {
                        "url": "http://127.0.0.1/private",
                        "title": "内网",
                        "content": "被过滤",
                    },
                ]
            },
        )

    result = asyncio.run(network(policy, handler).search("工具文档"))
    assert requested == ["api.tavily.com"]
    assert [item["url"] for item in result] == ["https://example.com/docs"]
    assert "引用前需要读取" in result[0]["notice"]
