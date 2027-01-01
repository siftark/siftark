"""Regression tests for syndication XML sniffing, bounded gzip, and feed metadata."""

from __future__ import annotations

import gzip

import httpx
import pytest

from siftark.adapters.web.syndication import MAX_XML, FeedError, parse_index, read_index


def test_octet_stream_atom_and_non_xml_rejection(public_guard):
    atom = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<feed xmlns="http://www.w3.org/2005/Atom">'
        b"<title>Octet Atom</title>"
        b'<entry><title>Hello</title><link rel="ALTERNATE" type="TEXT/HTML" '
        b'href="https://blog.example/post-1"/></entry></feed>'
    )
    transport = httpx.MockTransport(
        lambda r: httpx.Response(
            200, content=atom, headers={"Content-Type": "application/octet-stream"}
        )
    )
    feed = read_index("https://blog.example/feed", public_guard, transport)
    assert feed["title"] == "Octet Atom"
    assert feed["items"][0]["url"] == "https://blog.example/post-1"
    assert feed["truncated"] is False

    binary = httpx.MockTransport(
        lambda r: httpx.Response(
            200, content=b"\x00\x01binary", headers={"Content-Type": "application/octet-stream"}
        )
    )
    with pytest.raises(FeedError):
        read_index("https://blog.example/blob", public_guard, binary)


def test_bounded_gzip_accepted_and_gzip_bomb_rejected(public_guard):
    rss = (
        b'<rss version="2.0"><channel><title>Gzip Feed</title>'
        b"<item><title>One</title><link>https://blog.example/1</link></item>"
        b"</channel></rss>"
    )
    compressed = gzip.compress(rss)
    ok_transport = httpx.MockTransport(
        lambda r: httpx.Response(
            200,
            stream=httpx.ByteStream(compressed),
            headers={"Content-Type": "application/rss+xml", "Content-Encoding": "gzip"},
        )
    )
    feed = read_index("https://blog.example/rss.xml", public_guard, ok_transport)
    assert feed["title"] == "Gzip Feed" and len(feed["items"]) == 1

    bomb = gzip.compress(b"A" * (MAX_XML + 1024))
    bomb_transport = httpx.MockTransport(
        lambda r: httpx.Response(
            200,
            stream=httpx.ByteStream(bomb),
            headers={"Content-Type": "application/rss+xml", "Content-Encoding": "gzip"},
        )
    )
    with pytest.raises(FeedError):
        read_index("https://blog.example/bomb.xml", public_guard, bomb_transport)


def test_rss_channel_base_guid_dedup_and_truncated_flag():
    rss = (
        b'<rss version="2.0"><channel><title>Base</title>'
        b"<link>https://site.example/blog/</link>"
        b"<item><guid>id-1</guid><title>A</title><link>posts/a</link></item>"
        b"<item><guid>id-1</guid><title>Dup</title><link>posts/a-dup</link></item>"
        b"</channel></rss>"
    )
    feed = parse_index(rss, "https://feeds.other.example/rss.xml")
    assert len(feed["items"]) == 1
    assert feed["items"][0]["url"] == "https://site.example/blog/posts/a"
    assert feed["skipped"] == 1
    assert feed["truncated"] is False

    many = b"<feed>" + b'<entry><link href="https://site.example/p"/></entry>' * 51 + b"</feed>"
    big = parse_index(many, "https://site.example/feed")
    assert len(big["items"]) == 50
    assert big["truncated"] is True
