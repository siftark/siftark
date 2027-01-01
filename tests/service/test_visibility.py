"""Tests for embedded_in stub hiding, Tier 3 weixin_channels promotion, and taxonomy."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import pytest

from siftark.application import collection
from siftark.application.experience import list_experiences
from siftark.application.workspace import Workspace
from siftark.desktop import views
from siftark.desktop.sources import classify_archetype, classify_source
from siftark.identity import CanonicalIdentity, parse
from siftark.jobs import new_ulid
from siftark.plugins import PlatformPlugin, Plugin, register_plugin
from siftark.service import ClipService, LibraryConfig, organize


@pytest.fixture(autouse=True)
def _register_test_visibility_plugins() -> None:
    def _parse_channels(split):
        segs = [s for s in split.path.split("/") if s]
        if len(segs) >= 2 and segs[0] == "sph":
            return CanonicalIdentity("weixin_channels", f"sph:{segs[1]}", None, {})
        return None

    def _canon_mp(url: str) -> str | None:
        parts = urlsplit(url)
        if (parts.hostname or "").lower() != "mp.weixin.qq.com":
            return None
        for k, v in parse_qsl(parts.query):
            if k == "sn" and v:
                return f"https://mp.weixin.qq.com/s/{v}"
        return None

    def _parse_mp(split):
        segs = [s for s in split.path.split("/") if s]
        if len(segs) >= 2 and segs[0] == "s":
            return CanonicalIdentity("weixin_mp", segs[1], None, {})
        return None

    register_plugin(
        Plugin(
            name="test-visibility-plugins",
            platforms=(
                PlatformPlugin(
                    id="weixin_mp",
                    label="公众号",
                    source_kind="wechat",
                    hosts=frozenset({"mp.weixin.qq.com"}),
                    parse_url=_parse_mp,
                    canonicalize_clip_url=_canon_mp,
                ),
                PlatformPlugin(
                    id="weixin_channels",
                    label="视频号",
                    source_kind="weixin_channels",
                    hosts=frozenset({"weixin.qq.com"}),
                    is_video=True,
                    hide_when_embedded=True,
                    client_required_bookmark=True,
                    parse_url=_parse_channels,
                ),
                PlatformPlugin(
                    id="xiaohongshu",
                    label="小红书",
                    source_kind="xiaohongshu",
                    hosts=frozenset({"xiaohongshu.com", "www.xiaohongshu.com"}),
                ),
                PlatformPlugin(
                    id="douyin",
                    label="抖音",
                    source_kind="douyin",
                    hosts=frozenset({"douyin.com", "www.douyin.com"}),
                    is_video=True,
                ),
            ),
        )
    )


def _seed_mp_with_stub(service: ClipService):
    parent_id = new_ulid()
    stub_id = new_ulid()
    parent_cid = new_ulid()
    with service.catalog_connection() as db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type,title) "
            "VALUES (?,?,?,?,?,?)",
            (parent_id, "weixin_mp", "TestMpSn01", None, "article", "测试公众号文章"),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,adapter_revision,coverage_mode,coverage_complete,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                parent_cid,
                parent_id,
                "https://mp.weixin.qq.com/s/TestMpSn01",
                "2026-12-28T00:00:00Z",
                "public",
                "weixin_mp",
                "1",
                "full_text",
                1,
                "",
            ),
        )
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES (?,?,?,?,?)",
            (stub_id, "weixin_channels", "sph:AbCdEf123", None, "video"),
        )
        db.execute(
            "INSERT INTO relations(src_resource_id,dst_resource_id,type) VALUES (?,?,?)",
            (stub_id, parent_id, "embedded_in"),
        )
        db.commit()
    return parent_id, stub_id


def test_zero_capture_embedded_stub_hidden_across_all_surfaces_and_shown_in_parent(tmp_path):
    service = ClipService(LibraryConfig(tmp_path / "lib"))
    ws = Workspace(service)
    parent_id, stub_id = _seed_mp_with_stub(service)

    with service.catalog_connection() as db:
        listing = organize.list_resources(db)
        assert [i.resource_id for i in listing.items] == [parent_id]
        assert listing.total == 1
        exps, exp_total = list_experiences(db, service)
        assert [e["resource_id"] for e in exps] == [parent_id]
        assert exp_total == 1

    nav = views.navigation(ws)
    assert nav["total"] == 1
    assert [s["id"] for s in nav["sources"]] == ["wechat"]

    # Duplicate check treats zero-capture stub as clippable ("new").
    checked = collection.check_links(ws, ["https://weixin.qq.com/sph/AbCdEf123"])
    assert checked[0]["status"] == "new"

    parent_art = views.article(ws, parent_id, None, None, None)
    assert len(parent_art["embedded_media"]) == 1
    assert parent_art["embedded_media"][0]["platform"] == "weixin_channels"
    assert parent_art["embedded_media"][0]["has_capture"] is False

    # Explicit save promotes the existing stub into a visible Tier 3 bookmark!
    res = service.capture_url("https://weixin.qq.com/sph/AbCdEf123")
    assert res.resource_id == stub_id
    assert res.state == "needs_client"
    assert res.duplicate is False

    nav_after = views.navigation(ws)
    assert nav_after["total"] == 2
    assert {s["id"] for s in nav_after["sources"]} == {"wechat", "weixin_channels"}

    parent_after = views.article(ws, parent_id, None, None, None)
    assert parent_after["embedded_media"][0]["has_capture"] is True
    assert parent_after["embedded_media"][0]["resource_id"] == stub_id


def test_source_taxonomy_and_archetypes():
    assert classify_source("https://www.xiaohongshu.com/explore/abc", "web") == "xiaohongshu"
    assert classify_source("https://www.douyin.com/video/123", "douyin", "video") == "douyin"
    assert (
        classify_source("https://weixin.qq.com/sph/Abc", "weixin_channels", "video")
        == "weixin_channels"
    )
    assert parse("https://weixin.qq.com/sph/XyZ987?foo=bar").identity.platform == "weixin_channels"
    assert (
        classify_archetype(
            "weixin_channels",
            "video",
            access_state="client_required",
            coverage_mode="metadata_only",
        )
        == "link_bookmark"
    )
    assert classify_archetype("github", "article") == "code_repo"
    assert (
        classify_archetype("weixin_channels", "video", coverage_mode="metadata_only")
        == "link_bookmark"
    )


def test_extension_link_clip_promotes_channels_stub_and_respects_removed_and_long_wechat(tmp_path):
    from siftark.service.browser_clips import save_clip
    from siftark.service.browser_records import Clip

    service = ClipService(LibraryConfig(tmp_path / "lib"))
    ws = Workspace(service)
    parent_id, stub_id = _seed_mp_with_stub(service)

    status = save_clip(
        service.cfg,
        Clip(v=1, op="save", mode="link", url="https://weixin.qq.com/sph/AbCdEf123"),
    )
    assert status == "linked"
    with service.catalog_connection() as db:
        cap = db.execute(
            "SELECT adapter, access_state, coverage_mode FROM captures WHERE resource_id=?",
            (stub_id,),
        ).fetchone()
        assert cap["adapter"] == "social_bookmark"
        assert cap["access_state"] == "client_required"
        assert cap["coverage_mode"] == "metadata_only"

    # S04: Soft-removing the child stub hides its "view" link inside parent WeChat article.
    with service.catalog_connection() as db:
        db.execute(
            "INSERT INTO resource_user_state(resource_id, removed_at) "
            "VALUES (?, '2026-12-28T01:00:00Z')",
            (stub_id,),
        )
        db.commit()
    parent_art = views.article(ws, parent_id, None, None, None)
    assert parent_art["embedded_media"][0]["has_capture"] is False

    # S09: Long WeChat URL passes check_links via canonicalization.
    mp_long = "https://mp.weixin.qq.com/s?__biz=MzA5&mid=123&idx=1&sn=CheckLongSn1&chksm=abc"
    checked = collection.check_links(ws, [mp_long])
    assert checked[0]["status"] == "new"
    assert checked[0]["url"] == "https://mp.weixin.qq.com/s/CheckLongSn1"
