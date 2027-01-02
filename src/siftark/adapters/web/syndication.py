"""Fetch an explicitly requested feed index. Never follow article links or enclosures."""

from __future__ import annotations

import re
import time
import zlib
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
from siftark.policy.network import FETCH_EXTERNAL, make_pinned_client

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
_SNIFF_XML_PREFIXES = (b"<?xml", b"<rss", b"<feed", b"<rdf:rdf")


class FeedError(Exception):
    """Safe to display. Never retain the URL, response body or HTTP exception."""


def _looks_like_feed_xml(data: bytes) -> bool:
    stripped = data.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return stripped.startswith(_SNIFF_XML_PREFIXES)


def _read_bounded_feed_body(res: httpx.Response, encoding: str, deadline: float) -> bytes:
    if encoding in ("", "identity"):
        data = bytearray()
        for chunk in res.iter_bytes():
            if time.monotonic() >= deadline:
                raise FeedError("读取目录超时，请稍后再试。")
            if len(data) + len(chunk) > MAX_XML:
                raise FeedError("目录超过 2 MiB，请使用条目更少的订阅源。")
            data.extend(chunk)
        return bytes(data)
    if encoding not in ("gzip", "x-gzip", "deflate"):
        raise FeedError("这个订阅源没有提供未压缩的目录。请更换订阅地址。")
    wbits = 16 + zlib.MAX_WBITS if encoding in ("gzip", "x-gzip") else zlib.MAX_WBITS
    decompressor = zlib.decompressobj(wbits)
    raw_seen = 0
    out = bytearray()
    try:
        for chunk in res.iter_raw():
            if time.monotonic() >= deadline:
                raise FeedError("读取目录超时，请稍后再试。")
            raw_seen += len(chunk)
            if raw_seen > MAX_XML:
                raise FeedError("目录超过 2 MiB，请使用条目更少的订阅源。")
            piece = decompressor.decompress(chunk, MAX_XML - len(out) + 1)
            if len(out) + len(piece) > MAX_XML or decompressor.unconsumed_tail:
                raise FeedError("目录超过 2 MiB，请使用条目更少的订阅源。")
            out.extend(piece)
        tail = decompressor.flush(MAX_XML - len(out) + 1)
        if len(out) + len(tail) > MAX_XML:
            raise FeedError("目录超过 2 MiB，请使用条目更少的订阅源。")
        out.extend(tail)
    except zlib.error:
        raise FeedError(_INVALID) from None
    return bytes(out)


def _request(url: str, guard: NetworkGuard, transport) -> tuple[bytes, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": ", ".join(_TYPES),
        "Accept-Encoding": "gzip, identity",
    }
    deadline = time.monotonic() + 24
    client = (
        make_pinned_client(guard, timeout=10.0, headers=headers, follow_redirects=False)
        if transport is None
        else httpx.Client(
            transport=transport,
            trust_env=False,
            timeout=10.0,
            headers=headers,
            follow_redirects=False,
        )
    )
    with client:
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
                is_octet = mime == "application/octet-stream"
                kind = classify_file_link(url, mime)
                if "attachment" in res.headers.get("content-disposition", "").lower():
                    raise FeedError(_INVALID)
                if not is_octet and (
                    mime not in _TYPES
                    or (kind.is_file and kind.matched_by != "no_article_signal")
                ):
                    raise FeedError(_INVALID)
                encoding = res.headers.get("content-encoding", "identity").strip().lower()
                data = _read_bounded_feed_body(res, encoding, deadline)
                if is_octet and not _looks_like_feed_xml(data):
                    raise FeedError(_INVALID)
                return data, str(res.url)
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


def _channel_base(channel, fallback: str, atom: bool) -> str:
    if not atom:
        link_el = channel.find("{*}link")
        if link_el is not None and (link_el.text or "").strip():
            candidate = urljoin(link_el.base or fallback, (link_el.text or "").strip())
            if urlsplit(candidate).scheme.lower() in ("http", "https"):
                return candidate
    return fallback


def _article_url(item, base: str, atom: bool) -> str:
    for link in item.findall("{*}link"):
        if (link.get("rel") or "alternate").strip().lower() != "alternate":
            continue
        link_type = (link.get("type") or "text/html").split(";", 1)[0].strip().lower()
        if atom and link_type not in ("text/html", "application/xhtml+xml"):
            continue
        raw = (link.get("href") if atom else link.text) or ""
        if raw.strip():
            effective_base = link.base if atom and link.base else base
            return urljoin(effective_base, raw.strip())
    guid = item.find("{*}guid")
    is_permalink = (
        (guid.get("isPermaLink") or "true").strip().lower() == "true"
        if guid is not None
        else False
    )
    if not atom and is_permalink:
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
    effective_base = _channel_base(channel, base, atom)
    items = []
    skipped = 0
    seen_ids: set[str] = set()
    truncated = False
    for item in nodes:
        if len(items) == MAX_ENTRIES:
            truncated = True
            break
        guid_text = _text(item, "id" if atom else "guid")
        if guid_text:
            if guid_text in seen_ids:
                skipped += 1
                continue
            seen_ids.add(guid_text)
        try:
            link = _article_url(item, effective_base, atom)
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
        "truncated": truncated,
    }


def read_index(url: str, guard: NetworkGuard, transport: httpx.BaseTransport | None) -> dict:
    try:
        data, final_url = _request(url, guard, transport)
    except NetworkForbidden:
        raise FeedError("只能读取公开网络上的订阅源。") from None
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        raise FeedError("暂时无法读取这个订阅源。请检查地址或网络连接。") from None
    return parse_index(data, final_url)
