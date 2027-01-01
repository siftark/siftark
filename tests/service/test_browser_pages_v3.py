"""Tests for v3 rich page clips (structured blocks, remote images, PNG charts, capabilities)."""

from __future__ import annotations

import base64
import io
import json
import struct
from urllib.parse import parse_qsl, urlsplit

import httpx
from PIL import Image

from siftark.desktop.native_host import HEADER, ORIGIN, serve
from siftark.identity.types import CanonicalIdentity
from siftark.plugins import PlatformPlugin, Plugin, register_plugin
from siftark.service import ClipService, LibraryConfig
from siftark.service.browser_pages import save_rich_page_clip
from siftark.service.browser_records import RichPageClip, canonicalize_clip_url


def _png_bytes(color=(30, 144, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    return buf.getvalue()


def _send_host(cfg: LibraryConfig, obj: dict) -> str:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    incoming = io.BytesIO(HEADER.pack(len(raw)) + raw)
    outgoing = io.BytesIO()
    serve(incoming, outgoing, ORIGIN, cfg)
    data = outgoing.getvalue()
    length = struct.unpack("=I", data[:4])[0]
    return json.loads(data[4 : 4 + length])["status"]


def test_capabilities_backward_compatible_v2_and_v3(tmp_path):
    cfg = LibraryConfig(tmp_path / "lib")
    ClipService(cfg)
    assert _send_host(cfg, {"v": 1, "op": "capabilities"}) == "v2"
    assert _send_host(cfg, {"v": 1, "op": "capabilities", "target": "v3"}) == "v3"


def _register_demo_article_plugin() -> None:
    def _canon(url: str) -> str | None:
        parts = urlsplit(url)
        if (parts.hostname or "").lower() != "articles.demo.example":
            return None
        for k, v in parse_qsl(parts.query):
            if k == "sn" and v:
                return f"https://articles.demo.example/s/{v}"
        return None

    def _parse(split):
        segs = [s for s in split.path.split("/") if s]
        if len(segs) >= 2 and segs[0] == "s":
            return CanonicalIdentity("demo_article", segs[1], None, {})
        return None

    register_plugin(
        Plugin(
            name="demo-article-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_article",
                    label="DemoArticle",
                    source_kind="demo_article",
                    hosts=frozenset({"articles.demo.example"}),
                    image_referer_rules=(("*.img.demo.example", "https://articles.demo.example/"),),
                    parse_url=_parse,
                    canonicalize_clip_url=_canon,
                    build_playback=lambda nid, *_a, **_kw: {
                        "watch_url": f"https://articles.demo.example/s/{nid}",
                        "supports_time": False,
                    },
                ),
            ),
        )
    )


def test_plugin_long_url_canonicalization():
    _register_demo_article_plugin()
    raw = "https://articles.demo.example/s?__biz=MzA5&mid=123&idx=1&sn=AbCdEf123456&chksm=deadbeef"
    assert canonicalize_clip_url(raw) == "https://articles.demo.example/s/AbCdEf123456"
    other = "https://example.org/s?sn=AbCdEf123456&token=secret"
    assert canonicalize_clip_url(other) == other


def test_save_rich_page_clip_with_remote_image_and_png_chart(tmp_path, monkeypatch):
    from siftark.policy import network as network_mod

    monkeypatch.setattr(network_mod, "_default_resolver", lambda _h: ["93.184.216.34"])
    _register_demo_article_plugin()
    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)
    remote_url = "https://cdn.img.demo.example/media/remote1/640"
    remote_png = _png_bytes((220, 80, 40))
    chart_png = _png_bytes((20, 180, 90))
    clip = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://articles.demo.example/s?__biz=AAA&sn=RichDemoSn01&chksm=BBB",
            "title": "图文图表测试",
            "author": "测试号",
            "blocks": [
                {"type": "heading", "level": 2, "text": "章节一"},
                {"type": "paragraph", "text": "这是正文内容，包含远程图片和动态图表。"},
                {"type": "figure", "ref": 1, "alt": "远程图"},
                {"type": "figure", "ref": 2, "alt": "折线图"},
            ],
            "media": [
                {"ordinal": 1, "role": "remote_image", "url": remote_url, "alt": "远程图"},
                {
                    "ordinal": 2,
                    "role": "chart",
                    "png_b64": base64.b64encode(chart_png).decode("ascii"),
                    "alt": "折线图",
                },
            ],
            "unavailable": [{"ordinal": 3, "reason": "tainted_canvas"}],
            "truncated": False,
        }
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("referer") == "https://articles.demo.example/"
        return httpx.Response(200, content=remote_png, headers={"Content-Type": "image/png"})

    status = save_rich_page_clip(cfg, clip, transport=httpx.MockTransport(handler))
    assert status == "saved"

    with service.catalog_connection() as db:
        r = db.execute("SELECT resource_id, platform, native_id FROM resources").fetchone()
        assert r["platform"] == "demo_article" and r["native_id"] == "RichDemoSn01"
        imgs = db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='image'").fetchone()[0]
        assert imgs == 2
        cap = db.execute("SELECT coverage_complete, missing FROM captures").fetchone()
        assert cap["coverage_complete"] == 0
        assert "media_3:tainted_canvas" in cap["missing"]
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE kind='summarize'").fetchone()[0] == 0

    # S01: Re-delivering identical page with image returns "exists" (path-independent SHA).
    dup_status = save_rich_page_clip(cfg, clip, transport=httpx.MockTransport(handler))
    assert dup_status == "exists"
    with service.catalog_connection() as db:
        assert db.execute("SELECT COUNT(*) FROM captures").fetchone()[0] == 1


def test_table_rows_and_legacy_table_save_via_native_host(tmp_path):
    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)
    packet = {
        "v": 3,
        "op": "save",
        "mode": "page_rich",
        "url": "https://example.org/pricing",
        "title": "表格页",
        "blocks": [
            {"type": "table_row", "text": "| 方案 | 价格 |"},
            {"type": "table_row", "text": "| 免费 | 0 |"},
            {"type": "table", "text": "| A | B |\n| --- | --- |\n| 1 | 2 |"},
        ],
        "media": [],
        "note": "保留备注",
    }
    assert _send_host(cfg, packet) == "saved"
    with service.catalog_connection() as db:
        kinds = [
            r["kind"] for r in db.execute("SELECT kind FROM documents ORDER BY ord").fetchall()
        ]
        assert "table_row" in kinds
        assert "table" not in kinds
        assert db.execute("SELECT COUNT(*) FROM user_notes WHERE kind='note'").fetchone()[0] == 1


def test_image_only_all_failed_returns_needs_content_without_empty_artifact(tmp_path):
    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)
    clip = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/gallery-only",
            "title": "纯图页",
            "blocks": [{"type": "figure", "ref": 1, "alt": "坏图"}],
            "media": [
                {"ordinal": 1, "role": "remote_image", "url": "https://cdn.example.org/403.png"}
            ],
            "note": "图片虽坏但要保住备注",
        }
    )
    transport = httpx.MockTransport(lambda _r: httpx.Response(403, content=b"denied"))
    assert save_rich_page_clip(cfg, clip, transport=transport) == "needs_content"
    with service.catalog_connection() as db:
        cap = db.execute(
            "SELECT adapter, coverage_mode, coverage_complete FROM captures"
        ).fetchone()
        assert cap["coverage_mode"] == "metadata_only"
        assert cap["coverage_complete"] == 0
        note = db.execute("SELECT body FROM user_notes WHERE kind='note'").fetchone()[0]
        assert note == "图片虽坏但要保住备注"


def test_non_wechat_url_preserved_and_spa_hash_routes_distinct(tmp_path):
    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)
    dy_url = "https://www.douyin.com/video/7400000000000000001"
    dy_clip = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": dy_url,
            "blocks": [{"type": "paragraph", "text": "抖音页面文字摘要。"}],
            "media": [],
        }
    )
    assert save_rich_page_clip(cfg, dy_clip) == "saved"
    spa_a = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://spa.example.org/#/articles/alpha",
            "blocks": [{"type": "paragraph", "text": "Alpha route content"}],
            "media": [],
        }
    )
    spa_b = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://spa.example.org/#/articles/beta",
            "blocks": [{"type": "paragraph", "text": "Beta route content"}],
            "media": [],
        }
    )
    assert save_rich_page_clip(cfg, spa_a) == "saved"
    assert save_rich_page_clip(cfg, spa_b) == "saved"
    with service.catalog_connection() as db:
        dy_row = db.execute(
            "SELECT submitted_url FROM captures WHERE submitted_url LIKE '%douyin%'"
        ).fetchone()
        assert dy_row is not None
        assert "mp.weixin.qq.com" not in dy_row["submitted_url"]
        spa_n = db.execute(
            "SELECT COUNT(*) FROM resources WHERE native_id LIKE 'https://spa.example.org/%'"
        ).fetchone()[0]
        assert spa_n == 2


def test_unmatched_figure_marks_incomplete_file_link_no_network_and_v1_spa_and_xsec_token(tmp_path):
    from siftark.export.public_text import url_has_credentials
    from siftark.identity import parse
    from siftark.service.browser_clips import save_clip
    from siftark.service.browser_records import Clip

    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)

    # R2-B05: Unmatched figure ref sets coverage_complete=0 honestly.
    clip_missing_fig = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/missing-fig",
            "blocks": [
                {"type": "paragraph", "text": "正文"},
                {"type": "figure", "ref": 9, "alt": "被过滤图"},
            ],
            "media": [],
        }
    )
    assert save_rich_page_clip(cfg, clip_missing_fig) == "saved"
    with service.catalog_connection() as db:
        cap = db.execute(
            "SELECT coverage_complete, missing FROM captures "
            "WHERE submitted_url='https://example.org/missing-fig'"
        ).fetchone()
        assert cap["coverage_complete"] == 0
        assert "media_9:missing_media" in cap["missing"]

    # R2-B06: Direct file URL registers metadata only with zero network fetches.
    def fail_transport(_req):
        raise AssertionError("file link must not fetch media")

    file_clip = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/photo.png",
            "blocks": [{"type": "figure", "ref": 1, "alt": "原图"}],
            "media": [
                {"ordinal": 1, "role": "remote_image", "url": "https://example.org/photo.png"}
            ],
        }
    )
    assert (
        save_rich_page_clip(cfg, file_clip, transport=httpx.MockTransport(fail_transport))
        == "file_registered"
    )

    # R2-B07: v1 link clips preserve distinct SPA hash routes.
    assert (
        save_clip(
            cfg, Clip(v=1, op="save", mode="link", url="https://v1spa.example.org/#/a")
        )
        == "linked"
    )
    assert (
        save_clip(
            cfg, Clip(v=1, op="save", mode="link", url="https://v1spa.example.org/#/b")
        )
        == "linked"
    )
    with service.catalog_connection() as db:
        n = db.execute(
            "SELECT COUNT(*) FROM resources WHERE native_id LIKE 'https://v1spa.example.org/%'"
        ).fetchone()[0]
        assert n == 2

    # R2-B08 / R3-S02: xsec_token rejected with valid 26-char ULIDs plus clean control case.
    import pytest

    from siftark.jobs import new_ulid
    from siftark.objects.manifest import ManifestInvalid, validate_manifest

    dirty = "https://www.xiaohongshu.com/explore/66aa11bb22cc33dd44ee55ff?xsec_token=SECRET_VAL"
    assert url_has_credentials(dirty) is True
    assert "xsec_token" not in parse(dirty).identity.native_id
    base_manifest = {
        "schema_version": 1,
        "resource_id": new_ulid(),
        "capture_id": new_ulid(),
        "submitted_url": "https://example.org/clean",
        "resolved_page_url": None,
        "canonical_identity": {"platform": "web", "native_id": "x", "part_id": None},
        "content_type": "article",
        "access_state": "public",
        "captured_at": "2026-12-28T00:00:00Z",
        "published_at": None,
        "provenance": {"adapter": "web", "adapter_revision": "1", "method": "test"},
        "coverage": {"mode": "metadata_only", "complete": False, "missing": []},
        "permissions": {"asr": False, "vision": False, "cloud_processing": False},
        "artifacts": [],
        "relations": [],
    }
    validate_manifest(base_manifest)
    with pytest.raises(ManifestInvalid):
        validate_manifest({**base_manifest, "submitted_url": dirty})


def test_rejected_single_media_downgrades_preserving_text_and_note_and_truncated_flag(tmp_path):
    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)

    # R3-B03: /~alice/ image URL is downgraded to unavailable without rejecting whole packet.
    tilde_packet = {
        "v": 3,
        "op": "save",
        "mode": "page_rich",
        "url": "https://example.org/tilde-media",
        "title": "包含用户路径图的网页",
        "blocks": [
            {"type": "paragraph", "text": "必须保留的正文内容。"},
            {"type": "figure", "ref": 1, "alt": "问题图片"},
        ],
        "media": [
            {
                "ordinal": 1,
                "role": "remote_image",
                "url": "https://cdn.example.org/chart.png?token=SECRET",
                "alt": "问题图片",
            }
        ],
        "note": "不能丢的备注",
        "tags": ["重要"],
    }
    assert _send_host(cfg, tilde_packet) == "saved"
    with service.catalog_connection() as db:
        cap = db.execute(
            "SELECT coverage_complete, missing FROM captures "
            "WHERE submitted_url='https://example.org/tilde-media'"
        ).fetchone()
        assert cap["coverage_complete"] == 0
        assert "media_1:filtered" in cap["missing"]
        doc_text = db.execute(
            "SELECT text FROM documents WHERE origin='source' AND text LIKE '%必须保留%'"
        ).fetchone()
        assert doc_text is not None
        note = db.execute("SELECT body FROM user_notes WHERE kind='note'").fetchone()[0]
        assert note == "不能丢的备注"
        tag = db.execute(
            "SELECT body FROM user_notes WHERE kind='tag' AND body='重要'"
        ).fetchone()
        assert tag is not None

    # Zero HTTP fetch check for downgraded remote image via direct save_rich_page_clip call.
    def fail_transport(_req):
        raise AssertionError("rejected remote image must never be fetched")

    clip2 = RichPageClip.model_validate(
        {
            **tilde_packet,
            "url": "https://example.org/tilde-media-2",
        }
    )
    assert save_rich_page_clip(cfg, clip2, transport=httpx.MockTransport(fail_transport)) == "saved"

    # R3-B04: Redacted inline text saves cleanly, and truncated=true marks incomplete coverage.
    trunc_packet = {
        "v": 3,
        "op": "save",
        "mode": "page_rich",
        "url": "https://example.org/truncated-page",
        "blocks": [{"type": "paragraph", "text": "前文 <redacted> 后文"}],
        "media": [],
        "truncated": True,
    }
    assert _send_host(cfg, trunc_packet) == "saved"
    with service.catalog_connection() as db:
        cap = db.execute(
            "SELECT coverage_complete, missing FROM captures "
            "WHERE submitted_url='https://example.org/truncated-page'"
        ).fetchone()
        assert cap["coverage_complete"] == 0
        assert "truncated" in cap["missing"]

    # R3-B04: Raw packet with empty-value xsec_token= sample saves cleanly without losing note.
    empty_cred_packet = {
        "v": 3,
        "op": "save",
        "mode": "page_rich",
        "url": "https://example.org/empty-cred-host",
        "blocks": [
            {"type": "paragraph", "text": "必须保留的正文段落。"},
            {"type": "paragraph", "text": "示例：?xsec_token= 留空"},
            {"type": "paragraph", "text": "xsec_token="},
        ],
        "media": [],
        "note": "空值示例也不丢备注",
    }
    assert _send_host(cfg, empty_cred_packet) == "saved"
    with service.catalog_connection() as db:
        cap = db.execute(
            "SELECT capture_id, resource_id, coverage_complete, missing FROM captures "
            "WHERE submitted_url='https://example.org/empty-cred-host'"
        ).fetchone()
        assert cap["coverage_complete"] == 0
        assert "truncated" in cap["missing"]
        docs = [
            r[0]
            for r in db.execute(
                "SELECT text FROM documents WHERE capture_id=? AND origin='source'",
                (cap["capture_id"],),
            ).fetchall()
        ]
        joined = "\n".join(docs)
        assert "必须保留的正文段落。" in joined
        assert "示例：?<redacted>" in joined
        assert "xsec_token=" not in joined
        note = db.execute(
            "SELECT body FROM user_notes WHERE resource_id=? AND kind='note'",
            (cap["resource_id"],),
        ).fetchone()[0]
        assert note == "空值示例也不丢备注"

    # R3-B04: Encoded credential inside v3 text block is redacted cleanly via host.
    encoded_block_packet = {
        "v": 3,
        "op": "save",
        "mode": "page_rich",
        "url": "https://example.org/encoded-block-host",
        "blocks": [
            {
                "type": "paragraph",
                "text": "正文 https://www.xiaohongshu.com/#/explore/abc?xsec%5Ftoken=DEMO123 结束",
            },
            {
                "type": "paragraph",
                "text": r'日志 ?xsec%5Ftoken=\"NOTE_VAL_999\" 完成率100%',
            },
        ],
        "media": [],
    }
    assert _send_host(cfg, encoded_block_packet) == "saved"
    with service.catalog_connection() as db:
        cap = db.execute(
            "SELECT capture_id FROM captures "
            "WHERE submitted_url='https://example.org/encoded-block-host'"
        ).fetchone()
        docs = [
            r[0]
            for r in db.execute(
                "SELECT text FROM documents WHERE capture_id=? AND origin='source'",
                (cap["capture_id"],),
            ).fetchall()
        ]
        joined = "\n".join(docs)
        assert "正文" in joined and "结束" in joined
        assert "日志" in joined and "完成率100%" in joined
        assert (
            "DEMO123" not in joined
            and "NOTE_VAL_999" not in joined
            and "xsec%5Ftoken" not in joined
        )
