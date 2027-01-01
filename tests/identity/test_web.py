"""通用网页解析：utm/hash/尾斜杠规则表、未知参数保序保留、host 规范化。"""

from __future__ import annotations

import pytest

from siftark.identity import IdentityError, parse


def test_utm_and_hash_removed():
    r = parse("https://example.com/docs?utm_source=x&utm_campaign=y&id=42#section-3")
    assert r.identity.platform == "web"
    assert r.identity.native_id == "https://example.com/docs?id=42"
    assert r.identity.part_id is None
    assert r.resolved_page_url is None


def test_trailing_slash_rules():
    # 路径非空且非 "/"：去尾斜杠（含带 query 的形态）
    assert parse("https://example.com/docs/").identity.native_id == "https://example.com/docs"
    assert (
        parse("https://example.com/docs/?id=42").identity.native_id
        == "https://example.com/docs?id=42"
    )
    # 根路径保留 "/"；无路径视同根路径
    assert parse("https://example.com/").identity.native_id == "https://example.com/"
    assert parse("https://example.com").identity.native_id == "https://example.com/"


def test_unknown_query_params_preserved_in_order():
    r = parse("https://example.com/search?q=clip&lang=zh&alpha=2&utm_term=skip")
    native = r.identity.native_id
    assert native == "https://example.com/search?q=clip&lang=zh&alpha=2"
    # 保序断言：lang 仍排在 alpha 之前（不排序）
    assert native.index("lang") < native.index("alpha")


def test_all_tracking_params_stripped_no_dangling_mark():
    assert (
        parse("https://example.com/a?from=timeline&share_source=copy").identity.native_id
        == "https://example.com/a"
    )


def test_host_lowercase_default_port_dropped():
    assert (
        parse("https://Example.COM:443/a/").identity.native_id == "https://example.com/a"
    )
    assert (
        parse("http://example.com:80/a").identity.native_id == "http://example.com/a"
    )
    # 非默认端口保留
    assert (
        parse("http://example.com:8080/a").identity.native_id == "http://example.com:8080/a"
    )


def test_userinfo_credentials_never_enter_identity():
    r = parse("https://user:secretpass@example.com/docs/")
    assert r.identity.native_id == "https://example.com/docs"


def test_share_text_extraction_for_web():
    r = parse("看这个 https://example.com/post/123?a=1 很不错，值得收藏")
    assert r.submitted_url == "https://example.com/post/123?a=1"
    assert r.identity.native_id == "https://example.com/post/123?a=1"


def test_wrapped_url_punctuation_stripped():
    r = parse("链接：<https://example.com/page?q=1>。")
    assert r.submitted_url == "https://example.com/page?q=1"


def test_balanced_parens_kept_wiki_style():
    r = parse("见 https://en.wikipedia.org/wiki/Foo_(bar) 一文")
    assert r.submitted_url == "https://en.wikipedia.org/wiki/Foo_(bar)"


def test_unknown_scheme_rejected():
    with pytest.raises(IdentityError):
        parse("ftp://example.com/file")


def test_no_http_url_in_text_rejected():
    with pytest.raises(IdentityError):
        parse("这段话里没有链接，只有 example.com 裸域名")
