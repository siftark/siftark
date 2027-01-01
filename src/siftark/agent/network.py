"""Bounded public HTTP and opt-in Search API seam, with NetworkGuard on every redirect.

No platform credentials, browser cookies, media fetching, HTML search scraping,
or document downloads are available here. Search results are locators, not
evidence in the Agent registry.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
import lxml.html

from siftark.agent.types import safe_text, url_has_credentials
from siftark.extract.html import extract_document
from siftark.identity.files import classify_file_link, is_file_link_url
from siftark.plugins import iter_search_providers
from siftark.policy import NetworkForbidden, NetworkGuard, Policy
from siftark.policy.chat import is_loopback_http_url
from siftark.policy.network import FETCH_EXTERNAL
from siftark.policy.secrets import resolve_env_secret

MAX_WEB_BYTES = 512_000
MAX_WEB_CHARS = 40_000
WEB_DEADLINE_SECONDS = 20.0
MAX_REDIRECTS = 5

TAVILY_SEARCH_ENDPOINT = "https://api.tavily.com/search"
BRAVE_SEARCH_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
SEARCH_RESULT_NOTICE = "搜索摘要仅用于定位，引用前需要读取目标网页。"


class PublicWebError(Exception):
    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(category)


@dataclass(frozen=True)
class PublicPage:
    url: str
    title: str
    text: str
    status: str = "read"
    truncated: bool = False
    html: str = ""


class PublicNetwork:
    def __init__(
        self,
        policy: Policy,
        *,
        guard: NetworkGuard | None = None,
        transport: httpx.AsyncBaseTransport | httpx.BaseTransport | None = None,
        cancel_event: Any = None,
    ) -> None:
        self.guard = guard or NetworkGuard(policy)
        self.transport = transport
        self.cancel_event = cancel_event

    def _cancelled(self) -> bool:
        return bool(self.cancel_event is not None and self.cancel_event.is_set())

    async def _check(self, url: str) -> None:
        if self._cancelled():
            raise PublicWebError("cancelled")
        try:
            # Public URL tools never carry credentials in userinfo or signed queries.
            if url_has_credentials(url):
                raise PublicWebError("credential_url_refused")
            await asyncio.to_thread(self.guard.check_url, url, FETCH_EXTERNAL)
        except NetworkForbidden:
            raise PublicWebError("target_refused") from None
        except (ValueError, OSError):
            raise PublicWebError("unavailable") from None

    async def read(self, url: str) -> PublicPage:
        return await self._bounded_read(url, require_body=True)

    async def _bounded_read(self, url: str, *, require_body: bool) -> PublicPage:
        try:
            return await asyncio.wait_for(
                self._read(url, require_body=require_body), timeout=WEB_DEADLINE_SECONDS
            )
        except TimeoutError:
            raise PublicWebError("timeout") from None
        except httpx.HTTPError:
            raise PublicWebError("unavailable") from None

    async def _read(self, url: str, *, require_body: bool = True) -> PublicPage:
        await self._check(url)
        if is_file_link_url(url):
            return PublicPage(url=url, title="文件链接", text="", status="file_register")
        async with httpx.AsyncClient(
            transport=self.transport,
            follow_redirects=False,
            timeout=8.0,
            trust_env=self.transport is None,
            headers={"User-Agent": "Siftark/0.1", "Accept": "text/html"},
        ) as client:
            current = url
            for _ in range(MAX_REDIRECTS + 1):
                await self._check(current)
                if is_file_link_url(current):
                    return PublicPage(
                        url=current, title="文件链接", text="", status="file_register"
                    )
                async with client.stream("GET", current) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise PublicWebError("unavailable")
                        current = urljoin(current, location)
                        continue
                    if response.status_code in (401, 403):
                        raise PublicWebError("needs_login")
                    if not response.is_success:
                        raise PublicWebError("unavailable")
                    verdict = classify_file_link(
                        str(response.url), response.headers.get("content-type")
                    )
                    if verdict.is_file:
                        return PublicPage(
                            url=current, title="文件链接", text="", status="file_register"
                        )
                    data = bytearray()
                    truncated = False
                    async for chunk in response.aiter_bytes(chunk_size=16_384):
                        if self._cancelled():
                            raise PublicWebError("cancelled")
                        remaining = MAX_WEB_BYTES - len(data)
                        data.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            truncated = True
                            break
                    html = bytes(data).decode(response.encoding or "utf-8", errors="replace")
                    return _page(current, html, truncated, require_body=require_body)
            raise PublicWebError("too_many_redirects")

    async def search(self, query: str, *, limit: int = 5) -> list[dict[str, str]]:
        """Search via a ``SearchProvider`` plugin or opt-in HTTP API (Tavily/Brave/SearXNG).

        Never scrapes HTML search result pages. When no search provider is
        configured, raises ``PublicWebError("search_unconfigured")``.
        """
        cleaned = query.strip()
        if not cleaned or len(cleaned) > 300:
            raise PublicWebError("invalid_query")
        bounded_limit = min(max(int(limit), 1), 5)

        # 1. Plugin SearchProviders take precedence when configured.
        for provider in iter_search_providers():
            if provider.is_configured is not None and not provider.is_configured():
                continue
            raw_items = provider.search(cleaned, limit=bounded_limit)
            if inspect.isawaitable(raw_items):
                raw_items = await raw_items
            return await self._sanitize_search_results(raw_items, bounded_limit)

        # 2. Built-in opt-in HTTP JSON search APIs (Tavily / Brave / SearXNG).
        backend = self._resolve_builtin_search()
        if backend is None:
            raise PublicWebError("search_unconfigured")
        kind, config_value = backend
        try:
            if kind == "tavily":
                raw = await self._search_tavily(cleaned, config_value, limit=bounded_limit)
            elif kind == "brave":
                raw = await self._search_brave(cleaned, config_value, limit=bounded_limit)
            else:
                raw = await self._search_searxng(cleaned, config_value, limit=bounded_limit)
        except TimeoutError:
            raise PublicWebError("timeout") from None
        except httpx.HTTPError:
            raise PublicWebError("search_unavailable") from None
        return await self._sanitize_search_results(raw, bounded_limit)

    def _resolve_builtin_search(self) -> tuple[str, str] | None:
        preferred = os.environ.get("SIFTARK_SEARCH_PROVIDER", "").strip().lower()
        generic_key = resolve_env_secret("SIFTARK_SEARCH_API_KEY")
        tavily_key = resolve_env_secret("TAVILY_API_KEY") or (
            generic_key if preferred == "tavily" else None
        )
        brave_key = resolve_env_secret("BRAVE_API_KEY") or (
            generic_key if preferred == "brave" else None
        )
        searxng_url = os.environ.get("SIFTARK_SEARXNG_URL", "").strip()

        if preferred == "tavily" and tavily_key:
            return ("tavily", tavily_key)
        if preferred == "brave" and brave_key:
            return ("brave", brave_key)
        if preferred == "searxng" and searxng_url:
            return ("searxng", searxng_url)
        if tavily_key:
            return ("tavily", tavily_key)
        if brave_key:
            return ("brave", brave_key)
        if searxng_url:
            return ("searxng", searxng_url)
        return None

    async def _search_tavily(self, query: str, api_key: str, *, limit: int) -> list[dict[str, Any]]:
        await self._check(TAVILY_SEARCH_ENDPOINT)
        async with httpx.AsyncClient(
            transport=self.transport,
            follow_redirects=False,
            timeout=10.0,
            trust_env=self.transport is None,
            headers={"User-Agent": "Siftark/0.1", "Accept": "application/json"},
        ) as client:
            response = await client.post(
                TAVILY_SEARCH_ENDPOINT,
                json={
                    "api_key": api_key,
                    "query": query,
                    "max_results": limit,
                    "include_answer": False,
                },
            )
        if not response.is_success:
            raise PublicWebError("search_unavailable")
        try:
            payload = response.json()
        except ValueError:
            raise PublicWebError("search_unavailable") from None
        items = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        return [
            {
                "url": str(item.get("url") or ""),
                "title": str(item.get("title") or ""),
                "snippet": str(item.get("content") or item.get("snippet") or ""),
            }
            for item in items
            if isinstance(item, dict)
        ]

    async def _search_brave(self, query: str, api_key: str, *, limit: int) -> list[dict[str, Any]]:
        url = f"{BRAVE_SEARCH_ENDPOINT}?{urlencode({'q': query, 'count': limit})}"
        await self._check(url)
        async with httpx.AsyncClient(
            transport=self.transport,
            follow_redirects=False,
            timeout=10.0,
            trust_env=self.transport is None,
            headers={
                "User-Agent": "Siftark/0.1",
                "Accept": "application/json",
                "X-Subscription-Token": api_key,
            },
        ) as client:
            response = await client.get(url)
        if not response.is_success:
            raise PublicWebError("search_unavailable")
        try:
            payload = response.json()
        except ValueError:
            raise PublicWebError("search_unavailable") from None
        web_block = payload.get("web") if isinstance(payload, dict) else None
        items = web_block.get("results") if isinstance(web_block, dict) else None
        if not isinstance(items, list):
            return []
        return [
            {
                "url": str(item.get("url") or ""),
                "title": str(item.get("title") or ""),
                "snippet": str(item.get("description") or ""),
            }
            for item in items
            if isinstance(item, dict)
        ]

    async def _search_searxng(
        self, query: str, base_url: str, *, limit: int
    ) -> list[dict[str, Any]]:
        clean_base = base_url.rstrip("/")
        parsed = urlsplit(clean_base)
        search_base = (
            clean_base
            if parsed.path.rstrip("/").endswith("/search")
            else f"{clean_base}/search"
        )
        url = f"{search_base}?{urlencode({'q': query, 'format': 'json'})}"
        if not is_loopback_http_url(clean_base):
            if parsed.scheme != "https":
                raise PublicWebError("target_refused")
            await self._check(url)
        async with httpx.AsyncClient(
            transport=self.transport,
            follow_redirects=False,
            timeout=10.0,
            trust_env=self.transport is None,
            headers={"User-Agent": "Siftark/0.1", "Accept": "application/json"},
        ) as client:
            response = await client.get(url)
        if not response.is_success:
            raise PublicWebError("search_unavailable")
        try:
            payload = response.json()
        except ValueError:
            raise PublicWebError("search_unavailable") from None
        items = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return []
        return [
            {
                "url": str(item.get("url") or ""),
                "title": str(item.get("title") or ""),
                "snippet": str(item.get("content") or item.get("snippet") or ""),
            }
            for item in items
            if isinstance(item, dict)
        ]

    async def _sanitize_search_results(
        self, raw_items: Any, limit: int
    ) -> list[dict[str, str]]:
        results: list[dict[str, str]] = []
        if not raw_items:
            raise PublicWebError("search_unavailable")
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            href = str(item.get("url") or "").strip()
            if not href:
                continue
            try:
                await self._check(href)
            except PublicWebError:
                continue
            results.append(
                {
                    "url": href,
                    "title": safe_text(str(item.get("title") or ""))[:300],
                    "snippet": safe_text(str(item.get("snippet") or ""))[:700],
                    "notice": SEARCH_RESULT_NOTICE,
                }
            )
            if len(results) >= limit:
                break
        if not results:
            raise PublicWebError("search_unavailable")
        return results


def _page(url: str, html: str, truncated: bool, *, require_body: bool = True) -> PublicPage:
    try:
        root = lxml.html.fromstring(html)
        titles = root.xpath("//title/text()")
        title = str(titles[0]) if titles else "公共网页"
        text = (
            "\n".join(block.text for block in extract_document(html).blocks)
            if require_body
            else ""
        )
    except (ValueError, lxml.etree.ParserError):
        raise PublicWebError("unavailable") from None
    if require_body and not text.strip():
        raise PublicWebError("body_unavailable")
    truncated = truncated or len(text) > MAX_WEB_CHARS
    return PublicPage(
        url=url,
        title=safe_text(title)[:300],
        text=safe_text(text)[:MAX_WEB_CHARS],
        truncated=truncated,
        html=html,
    )
