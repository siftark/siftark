"""类型语义：dedup_key 三元组、frozen 冻结、extra 只读与构造校验。"""

from __future__ import annotations

import dataclasses

import pytest

from siftark.identity.types import CanonicalIdentity, UrlIdentity
from siftark.plugins import PlatformPlugin, Plugin, register_plugin


def test_dedup_key_aligns_resources_unique_triple():
    ident = CanonicalIdentity("youtube", "dQw4w9WgXcQ", "2", {"list": "PL1"})
    assert ident.dedup_key() == ("youtube", "dQw4w9WgXcQ", "2")


def test_dedup_key_ignores_extra():
    a = CanonicalIdentity("youtube", "abc12345678", None, {"list": "PL1"})
    b = CanonicalIdentity("youtube", "abc12345678", None, {})
    assert a.dedup_key() == b.dedup_key()


def test_part_id_none_allowed():
    ident = CanonicalIdentity("web", "https://example.com/", None)
    assert ident.dedup_key() == ("web", "https://example.com/", None)


def test_extra_defaults_to_empty_and_is_readonly():
    ident = CanonicalIdentity("image", "sha256:abc", None)
    assert dict(ident.extra) == {}
    with pytest.raises(TypeError):
        ident.extra["k"] = "v"  # type: ignore[index]


def test_frozen_attribute_assignment_rejected():
    ident = CanonicalIdentity("youtube", "abc", None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        ident.native_id = "x"  # type: ignore[misc]


def test_unknown_platform_rejected_and_plugin_platform_accepted():
    with pytest.raises(ValueError, match="platform"):
        CanonicalIdentity("demo_plugin_plat", "123", None)
    register_plugin(
        Plugin(
            name="test-types-plugin",
            platforms=(PlatformPlugin(id="demo_plugin_plat", label="Demo", source_kind="demo"),),
        )
    )
    ident = CanonicalIdentity("demo_plugin_plat", "123", "1")
    assert ident.dedup_key() == ("demo_plugin_plat", "123", "1")


@pytest.mark.parametrize(
    ("platform", "native_id", "part_id"),
    [
        ("youtube", "", None),
        ("youtube", "", "1"),
        ("youtube", "ok", ""),
        ("web", "https://example.com/", ""),
    ],
)
def test_empty_native_id_or_part_id_rejected(platform, native_id, part_id):
    with pytest.raises(ValueError):
        CanonicalIdentity(platform, native_id, part_id)


def test_extra_non_string_value_rejected():
    with pytest.raises(ValueError, match="strings"):
        CanonicalIdentity("youtube", "1", None, {"n": 2})  # type: ignore[dict-item]


def test_url_identity_holds_fields():
    ident = CanonicalIdentity("youtube", "dQw4w9WgXcQ", None)
    ui = UrlIdentity("https://bit.ly/x", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", ident)
    assert ui.submitted_url == "https://bit.ly/x"
    assert ui.resolved_page_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert ui.identity is ident
