"""Fetch an explicitly requested feed index. Never follow article links or enclosures."""

from __future__ import annotations

import re
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree

from siftark.adapters.web.fetch import MAX_REDIRECTS, USER_AGENT
from siftark.export.public_text import safe_text
from siftark.identity import classify_file_link, is_file_link_url
from siftark.identity.public import public_link
from siftark.policy import NetworkForbidden, NetworkGuard
from siftark.policy.network import FETCH_EXTERNAL

MAX_XML = 2 * 1024 * 1024
MAX_ENTRIES = 50
_TYPES = (
    "application/rss+xml",
    "application/atom+xml",
    "application/xml",
    "text/xml",
    "application/rdf+xml",
    "text/plain",
    "application/feed+xml",
)
_INVALID = "没有读到 RSS 或 Atom 目录。请粘贴公开订阅地址。"


class FeedError(Exception):
    """Safe to display. Never retain the URL, response body or HTTP exception."""


def _request(url: str, guard: NetworkGuard, transport) -> tuple[bytes, str]:
    headers = {"User-Agent": USER_AGENT, "Accept": ", ".join(_TYPES), "Accept-Encoding": "identity"}
    deadline = time.monotonic() + 24
    with httpx.Client(transport=transport, timeout=10.0, headers=headers) as client:
        for _ in range(MAX_REDIRECTS + 1):
            if not public_link(url) or is_file_link_url(url):
                raise FeedError("请使用不含登录信息的公开订阅地址。")
            if time.monotonic() >= deadline:
                raise FeedError("读取目录超时，请稍后再试。")
            client.cookies.clear()
            # Check the HTTP client's normalized host on every single hop.
            guard.check_url(str(httpx.URL(url)), FETCH_EXTERNAL)
            with client.stream("GET", url, follow_redirects=False) as res:
                if res.is_redirect and res.headers.get("location"):
                    url = urljoin(str(res.url), res.headers["location"])
                    continue
                if res.status_code != 200:
                    raise FeedError(f"订阅源返回 HTTP {res.status_code}，请检查地址或稍后再试。")
                mime = res.headers.get("content-type", "").split(";")[0].lower().strip()
                kind = classify_file_link(url, mime)
                if (
                    mime not in _TYPES
                    or (kind.is_file and kind.matched_by != "no_article_signal")
                    or "attachment" in res.headers.get("content-disposition", "").lower()
                ):
                    raise FeedError(_INVALID)
                # The request asks for identity. Do not let an unexpected decoder
                # inflate data before our size check, or buffer slow partial chunks.
                if res.headers.get("content-encoding", "identity").strip().lower() != "identity":
                    raise FeedError("这个订阅源没有提供未压缩的目录。请更换订阅地址。")
                data = bytearray()
                for chunk in res.iter_bytes():
                    if time.monotonic() >= deadline:
                        raise FeedError("读取目录超时，请稍后再试。")
                    if len(data) + len(chunk) > MAX_XML:
                        raise FeedError("目录超过 2 MiB，请使用条目更少的订阅源。")
                    data.extend(chunk)
                return bytes(data), str(res.url)
    raise FeedError("订阅地址反复跳转，请检查来源。")


def _text(node, *names: str) -> str:
    for name in names:
        item = node.find("{*}" + name)
        if item is not None:
            return "".join(item.itertext()).strip()
    return ""


def _plain(text: str, cap: int) -> str:
    value = unescape(text[:8192])
    value = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", " ", value, flags=re.I | re.S)
    value = re.sub(r"<[!/?a-zA-Z][^>]*>", " ", value)
    return safe_text(" ".join(value.split()))[:cap]


def _date(text: str) -> str:
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text).date().isoformat()
    except ValueError:
        try:
            return parsedate_to_datetime(text).date().isoformat()
        except (TypeError, ValueError, OverflowError):
            return ""


def _article_url(item, base: str, atom: bool) -> str:
    for link in item.findall("{*}link"):
        if link.get("rel", "alternate") != "alternate":
            continue
        if atom and link.get("type", "text/html").split(";")[0] not in (
            "text/html",
            "application/xhtml+xml",
        ):
            continue
        raw = (link.get("href") if atom else link.text) or ""
        if raw.strip():
            return urljoin(link.base or base, raw.strip())
    guid = item.find("{*}guid")
    if not atom and guid is not None and guid.get("isPermaLink", "true") == "true":
        return (guid.text or "").strip()
    return ""


def parse_index(data: bytes, base: str) -> dict:
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False, recover=False
    )
    try:
        root = etree.fromstring(data, parser=parser, base_url=base)
    except (etree.XMLSyntaxError, ValueError):
        raise FeedError(_INVALID) from None
    if root.getroottree().docinfo.doctype:
        raise FeedError(_INVALID)
    kind = etree.QName(root).localname
    atom = kind == "feed"
    if atom:
        channel, nodes = root, root.iterfind("{*}entry")
    elif kind in {"rss", "RDF"} and (channel := root.find("{*}channel")) is not None:
        nodes = (root if kind == "RDF" else channel).iterfind("{*}item")
    else:
        raise FeedError(_INVALID)
    items = []
    skipped = 0
    for item in nodes:
        if len(items) == MAX_ENTRIES:
            break
        try:
            link = _article_url(item, base, atom)
        except ValueError:
            link = ""
        if not public_link(link):
            skipped += 1
            continue
        title = _plain(_text(item, "title"), 180) or urlsplit(link).hostname
        summary = _plain(_text(item, "summary", "description", "content", "encoded"), 150)
        items.append(
            {
                "url": link,
                "title": title,
                "summary": summary if summary != title else "",
                "date": _date(_text(item, "published", "pubDate", "date", "updated")[:96]),
            }
        )
    return {
        "title": _plain(_text(channel, "title"), 100) or urlsplit(base).hostname,
        "items": items,
        "skipped": skipped,
    }


def read_index(url: str, guard: NetworkGuard, transport: httpx.BaseTransport | None) -> dict:
    try:
        data, final_url = _request(url, guard, transport)
    except NetworkForbidden:
        raise FeedError("只能读取公开网络上的订阅源。") from None
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        raise FeedError("暂时无法读取这个订阅源。请检查地址或网络连接。") from None
    return parse_index(data, final_url)
