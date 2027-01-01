"""幂等与展开链路：identity 重建 URL 再 parse，dedup_key 稳定；多跳/环路保护。"""

from __future__ import annotations

import pytest

from siftark.identity import CanonicalIdentity, IdentityError, parse
from siftark.plugins import PlatformPlugin, Plugin, register_plugin


def test_plugin_platform_roundtrip():
    def _parse(split):
        segs = [s for s in split.path.split("/") if s]
        return CanonicalIdentity("demo_vid", segs[-1], None, {})

    register_plugin(
        Plugin(
            name="test-idemp-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    hosts=frozenset({"video.demo.example"}),
                    parse_url=_parse,
                ),
            ),
        )
    )
    ident = parse("https://video.demo.example/v/vid999").identity
    rebuilt = parse(f"https://video.demo.example/v/{ident.native_id}").identity
    assert rebuilt.dedup_key() == ident.dedup_key() == ("demo_vid", "vid999", None)


def test_youtube_roundtrip():
    ident = parse("https://www.youtube.com/watch?v=abc12345678&list=PLxyz&index=3").identity
    rebuilt = parse(f"https://www.youtube.com/watch?v={ident.native_id}").identity
    assert rebuilt.dedup_key() == ident.dedup_key()  # extra(list/index) 不参与去重


def test_web_reparse_native_id_stable():
    ident = parse("https://Example.com/docs/?utm_source=x&q=1&z=2#frag").identity
    reparsed = parse(ident.native_id).identity
    assert reparsed.native_id == ident.native_id
    assert reparsed.dedup_key() == ident.dedup_key()


def test_double_hop_expansion():
    final = "https://www.youtube.com/watch?v=abc12345678"

    def expander(url: str) -> str:
        return {
            "https://bit.ly/hop1": "https://bit.ly/hop2",
            "https://bit.ly/hop2": final,
        }[url]

    r = parse("https://bit.ly/hop1", expander=expander)
    assert r.resolved_page_url == final
    assert r.identity.dedup_key() == ("youtube", "abc12345678", None)


def test_expansion_loop_capped():
    def expander(url: str) -> str:
        return url  # 恒等展开器：永不离开短链域

    with pytest.raises(IdentityError, match="terminate"):
        parse("https://bit.ly/loop", expander=expander)


def test_expander_result_with_bad_scheme_rejected():
    def expander(url: str) -> str:
        assert url == "https://t.co/xyz"
        return "ftp://example.com/x"

    with pytest.raises(IdentityError, match="scheme"):
        parse("https://t.co/xyz", expander=expander)
