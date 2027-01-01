"""Tests for explicit WeChat/web image backfill (monotonic gain, immutability, zero AI)."""

from __future__ import annotations

import io

import httpx
import pytest
from PIL import Image

from siftark.jobs import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.plugins import PlatformPlugin, Plugin, register_plugin
from siftark.service import ClipService, LibraryConfig
from siftark.service.article_repair import preview_image_repair, repair_article_images


@pytest.fixture(autouse=True)
def _register_test_mp_plugin() -> None:
    """Register synthetic weixin_mp PlatformPlugin exercising repair_saved_html seam."""
    import re
    from dataclasses import dataclass

    from siftark.adapters.web.extract import extract_article

    @dataclass(frozen=True)
    class _EmbeddedRef:
        kind: str
        platform: str
        native_ref: str
        title: str | None = None
        url: str | None = None

    def _repair_saved_html(html: str, base_url: str, *, mode: str = "extract"):
        del mode
        # Promote lazy data-src attributes into src so extract_article discovers them.
        normalized = re.sub(
            r'(<img\b[^>]*?)\bdata-src=(["\'])([^"\']+)\2',
            r'\1src=\2\3\2',
            html,
            flags=re.IGNORECASE,
        )
        article = extract_article(normalized, base_url)
        embeds: list[_EmbeddedRef] = []
        for match in re.finditer(r"https?://weixin\.qq\.com/sph/([A-Za-z0-9_-]+)", html):
            embeds.append(
                _EmbeddedRef(
                    kind="weixin_channels",
                    platform="weixin_channels",
                    native_ref=f"sph:{match.group(1)}",
                    url=match.group(0),
                )
            )
        if not embeds:
            for match in re.finditer(r'data-mpvid="([^"]+)"|sph:([A-Za-z0-9_-]+)', html):
                ref = match.group(1) or f"sph:{match.group(2)}"
                embeds.append(
                    _EmbeddedRef(
                        kind="weixin_channels",
                        platform="weixin_channels",
                        native_ref=ref,
                    )
                )
        if embeds:
            import dataclasses
            from types import SimpleNamespace

            return SimpleNamespace(
                **dataclasses.asdict(article),
                embedded_media=tuple(embeds),
            )
        return article

    register_plugin(
        Plugin(
            name="test-mp-repair",
            platforms=(
                PlatformPlugin(
                    id="weixin_mp",
                    label="公众号",
                    source_kind="wechat",
                    hosts=frozenset({"mp.weixin.qq.com"}),
                    image_referer_rules=(("mmbiz.qpic.cn", "https://mp.weixin.qq.com/"),),
                    repair_saved_html=_repair_saved_html,
                ),
            ),
        )
    )


def _png_bytes(color=(15, 130, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, format="PNG")
    return buf.getvalue()


def _seed_legacy_mp(service: ClipService, sn: str, img_url: str) -> tuple[str, str]:
    rid = new_ulid()
    cid = new_ulid()
    body_text = (
        "正文段落足够长，用来验证补图时不会破坏既有正文、也不会覆盖旧版本快照、个人笔记与阅读进度，"
        "同时确保通过公众号页面的最小可见文本校验阈值，完整保留原始段落结构与排版信息。"
    )
    html = (
        f'<html><head><title>旧公众号 {sn}</title></head><body>'
        f'<h1 id="activity-name">旧公众号 {sn}</h1>'
        f'<div id="js_name">测试作者</div>'
        f'<div id="js_content">'
        f'<p>{body_text}</p>'
        f'<p><img data-src="{img_url}" src="data:image/svg+xml;base64,PHN2Zz4=" alt="图表"/></p>'
        f'</div></body></html>'
    )
    writer = CaptureWriter(service.cfg.library_root, rid, cid)
    rec = writer.write_artifact(
        kind="source_html", filename="source.html", data=html, mime="text/html"
    )
    with service.catalog_connection() as db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type,title) "
            "VALUES (?,?,?,?,?,?)",
            (rid, "weixin_mp", sn, None, "article", f"旧公众号 {sn}"),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,resolved_page_url,"
            "captured_at,access_state,adapter,adapter_revision,"
            "coverage_mode,coverage_complete,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                f"https://mp.weixin.qq.com/s/{sn}",
                f"https://mp.weixin.qq.com/s/{sn}",
                "2026-11-17T00:00:00Z",
                "public",
                "weixin_mp",
                "1",
                "full_text",
                1,
                f"objects/{rid}/captures/{cid}",
            ),
        )
        db.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (new_ulid(), cid, "source_html", rec.path, rec.mime, rec.bytes, rec.sha256),
        )
        db.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,text,origin) VALUES (?,?,?,?,?)",
            (
                new_ulid(),
                cid,
                0,
                body_text,
                "source",
            ),
        )
        db.execute(
            "INSERT INTO user_notes(note_id,resource_id,kind,body) VALUES (?,?,?,?)",
            (new_ulid(), rid, "note", "我的个人笔记"),
        )
        db.commit()
    return rid, cid


def test_preview_and_repair_three_mp_articles_monotonic_and_preserves_old(tmp_path):
    service = ClipService(LibraryConfig(tmp_path / "lib"))
    seeded = [
        _seed_legacy_mp(service, f"LegacySn{i}", f"https://mmbiz.qpic.cn/mmbiz_png/L{i}/640")
        for i in range(3)
    ]
    img_bytes = _png_bytes()

    with service.catalog_connection() as db:
        for rid, cid in seeded:
            preview = preview_image_repair(db, service.cfg.library_root, rid, cid)
            assert preview.can_repair is True
            assert preview.discovered_images == 1
            assert preview.saved_images == 0
            assert preview.missing_images == 1

    # Failure transport yields no_gain without adding a capture.
    fail_res = repair_article_images(
        service,
        seeded[0][0],
        expected_capture_id=seeded[0][1],
        transport=httpx.MockTransport(lambda _r: httpx.Response(404)),
    )
    assert fail_res.status == "no_gain" and fail_res.new_capture_id is None

    # Valid transport repairs all 3 articles cleanly with zero paid AI jobs.
    def ok_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("referer") == "https://mp.weixin.qq.com/"
        return httpx.Response(200, content=img_bytes, headers={"Content-Type": "image/png"})

    for rid, old_cid in seeded:
        res = repair_article_images(
            service,
            rid,
            expected_capture_id=old_cid,
            transport=httpx.MockTransport(ok_handler),
        )
        assert res.status == "repaired"
        assert res.saved_images == 1
        assert res.new_capture_id and res.new_capture_id != old_cid
        # Stale expected_capture_id is rejected safely.
        stale = repair_article_images(
            service,
            rid,
            expected_capture_id=old_cid,
            transport=httpx.MockTransport(ok_handler),
        )
        assert stale.status == "rejected"

    with service.catalog_connection() as db:
        assert db.execute("SELECT COUNT(*) FROM captures").fetchone()[0] == 6
        assert db.execute("SELECT COUNT(*) FROM user_notes WHERE kind='note'").fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM jobs WHERE kind='summarize'").fetchone()[0] == 0


def test_dry_run_repair_images_is_strictly_read_only_even_with_pending_journal(tmp_path):
    import argparse
    import hashlib

    from siftark.cli.app import _cmd_repair_images
    from siftark.service.capture_journal import (
        IMAGE_REPAIR_PENDING_DIR,
        write_pending_journal,
    )

    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)
    rid, cid = _seed_legacy_mp(service, "DryRunSn1", "https://mmbiz.qpic.cn/mmbiz_png/D1/640")
    write_pending_journal(
        cfg.library_root,
        IMAGE_REPAIR_PENDING_DIR,
        resource_id=rid,
        capture_id=new_ulid(),
        previous_capture_id=cid,
        created_resource=False,
        old_manifest_bytes=None,
    )

    def snapshot(root):
        return {
            str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*"))
            if p.is_file() and p.name not in ("catalog.sqlite-wal", "catalog.sqlite-shm")
        }

    before = snapshot(cfg.library_root)
    args = argparse.Namespace(resource_id=None, dry_run=True)
    assert _cmd_repair_images(args, cfg) == 0
    assert snapshot(cfg.library_root) == before


def test_repair_preserves_access_state_missing_existing_image_and_embedded_media(tmp_path):
    import dataclasses
    import json

    service = ClipService(LibraryConfig(tmp_path / "lib"))
    rid = new_ulid()
    old_cid = new_ulid()
    img_a_url = "https://mmbiz.qpic.cn/mmbiz_png/A1/640"
    img_b_url = "https://mmbiz.qpic.cn/mmbiz_png/B1/640"
    img_a = _png_bytes((200, 40, 40))
    img_b = _png_bytes((40, 180, 90))
    body_text = (
        "正文段落足够长，用来验证补图时保留原有鉴权访问状态、保留非图片缺失项、复用已校验的旧图，"
        "并且按唯一 URL 去重统计缺图数量，同时保留公众号文章中的内嵌视频引用与关系元数据。"
    )
    html = (
        f'<html><head><title>鉴权公众号</title></head><body>'
        f'<h1 id="activity-name">鉴权公众号</h1>'
        f'<div id="js_name">作者</div>'
        f'<div id="js_content">'
        f'<p>{body_text}</p>'
        f'<p><img data-src="{img_a_url}" alt="A"/></p>'
        f'<p><img data-src="{img_a_url}" alt="A重复"/></p>'
        f'<p><img data-src="{img_b_url}" alt="B"/></p>'
        f'<iframe data-mpvid="wxv_1234567890" src="https://v.qq.com/txp/iframe/player.html?vid=wxv_1234567890"></iframe>'
        f'</div></body></html>'
    )
    writer = CaptureWriter(service.cfg.library_root, rid, old_cid)
    html_rec = writer.write_artifact("source_html", "source.html", html, mime="text/html")
    img_a_rec = writer.write_artifact(
        "image", "img_a.png", img_a, mime="image/png", subdir="assets"
    )
    manifest_obj = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": old_cid,
        "submitted_url": "https://mp.weixin.qq.com/s/AuthMpSn1",
        "resolved_page_url": "https://mp.weixin.qq.com/s/AuthMpSn1",
        "canonical_identity": {
            "platform": "weixin_mp",
            "native_id": "AuthMpSn1",
            "part_id": None,
        },
        "content_type": "article",
        "access_state": "authenticated",
        "captured_at": "2026-11-17T00:00:00Z",
        "published_at": None,
        "provenance": {"adapter": "weixin_mp", "adapter_revision": "1", "method": "test"},
        "coverage": {
            "mode": "full_text",
            "complete": False,
            "missing": ["body_truncated:8192", "image_2:http_error"],
        },
        "images": [
            {
                "ordinal": 1,
                "source_url": img_a_url,
                "path": img_a_rec.path,
                "status": "saved",
                "reason": None,
            }
        ],
        "permissions": {"asr": False, "vision": False, "cloud_processing": False},
        "artifacts": [dataclasses.asdict(a) for a in writer.artifacts],
        "relations": [],
    }
    writer.write_manifest(manifest_obj)
    writer.finish()
    with service.catalog_connection() as db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type,title) "
            "VALUES (?,?,?,?,?,?)",
            (rid, "weixin_mp", "AuthMpSn1", None, "article", "鉴权公众号"),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,resolved_page_url,"
            "captured_at,access_state,adapter,adapter_revision,coverage_mode,"
            "coverage_complete,missing,dir) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                old_cid,
                rid,
                "https://mp.weixin.qq.com/s/AuthMpSn1",
                "https://mp.weixin.qq.com/s/AuthMpSn1",
                "2026-11-17T00:00:00Z",
                "authenticated",
                "weixin_mp",
                "1",
                "full_text",
                0,
                json.dumps(["body_truncated:8192", "image_2:http_error"]),
                f"objects/{rid}/captures/{old_cid}",
            ),
        )
        for kind, rec in (("source_html", html_rec), ("image", img_a_rec)):
            db.execute(
                "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                "VALUES (?,?,?,?,?,?,?)",
                (new_ulid(), old_cid, kind, rec.path, rec.mime, rec.bytes, rec.sha256),
            )
        db.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,text,origin) VALUES (?,?,?,?,?)",
            (new_ulid(), old_cid, 0, body_text, "source"),
        )
        db.commit()

        preview = preview_image_repair(db, service.cfg.library_root, rid, old_cid)
        assert preview.discovered_images == 2
        assert preview.saved_images == 1
        assert preview.missing_images == 1
        assert preview.can_repair is True

    # Image A now returns 403 remotely, so only B downloads — local verified A must be reused!
    def handler(req: httpx.Request) -> httpx.Response:
        if "A1" in str(req.url):
            return httpx.Response(403, content=b"forbidden")
        return httpx.Response(200, content=img_b, headers={"Content-Type": "image/png"})

    res = repair_article_images(
        service, rid, expected_capture_id=old_cid, transport=httpx.MockTransport(handler)
    )
    assert res.status == "repaired"
    assert res.saved_images == 2
    with service.catalog_connection() as db:
        cap = db.execute(
            "SELECT access_state, coverage_complete, missing FROM captures WHERE capture_id=?",
            (res.new_capture_id,),
        ).fetchone()
        assert cap["access_state"] == "authenticated"
        assert cap["coverage_complete"] == 0
        assert "body_truncated:8192" in json.loads(cap["missing"])
        assert not any(m.startswith("image_") for m in json.loads(cap["missing"]))
        embed_art = db.execute(
            "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='embedded_media'",
            (res.new_capture_id,),
        ).fetchone()
        assert embed_art is not None


def test_xvault_rehearse_recovers_pending_article_repair_journal(tmp_path):
    import json

    from siftark.objects.writer import atomic_write_bytes
    from siftark.service.capture_journal import (
        IMAGE_REPAIR_PENDING_DIR,
        recover_all_pending_journals,
        write_pending_journal,
    )

    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)
    rid, old_cid = _seed_legacy_mp(service, "CrashSn1", "https://mmbiz.qpic.cn/mmbiz_png/C1/640")
    old_manifest = json.dumps({"capture_id": old_cid}).encode("utf-8")
    new_cid = new_ulid()
    writer = CaptureWriter(cfg.library_root, rid, new_cid)
    writer.capture_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(writer.manifest_path, json.dumps({"capture_id": new_cid}).encode("utf-8"))
    journal = write_pending_journal(
        cfg.library_root,
        IMAGE_REPAIR_PENDING_DIR,
        resource_id=rid,
        capture_id=new_cid,
        previous_capture_id=old_cid,
        created_resource=False,
        old_manifest_bytes=old_manifest,
    )
    with service.catalog_connection() as db:
        recover_all_pending_journals(db, cfg.library_root)
    assert not journal.exists()
    assert not writer.capture_dir.exists()
    assert json.loads(writer.manifest_path.read_text(encoding="utf-8"))["capture_id"] == old_cid


def test_colliding_query_urls_do_not_cross_reuse_existing_image(tmp_path):
    import dataclasses

    from siftark.service.article_repair import _load_verified_existing_images

    service = ClipService(LibraryConfig(tmp_path / "lib"))
    rid, cid = new_ulid(), new_ulid()
    img_a = _png_bytes((10, 20, 240))
    writer = CaptureWriter(service.cfg.library_root, rid, cid)
    rec = writer.write_artifact("image", "a.png", img_a, mime="image/png", subdir="assets")
    manifest = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid,
        "submitted_url": "https://example.org/p",
        "resolved_page_url": None,
        "canonical_identity": {
            "platform": "web",
            "native_id": "https://example.org/p",
            "part_id": None,
        },
        "content_type": "article",
        "access_state": "public",
        "captured_at": "2026-12-28T00:00:00Z",
        "published_at": None,
        "provenance": {"adapter": "web", "adapter_revision": "1", "method": "test"},
        "coverage": {"mode": "full_text", "complete": False, "missing": ["image_2:http_error"]},
        "images": [
            {
                "ordinal": 1,
                "source_url": "https://cdn.example.org/img",
                "path": rec.path,
                "status": "saved",
                "reason": None,
            },
            {
                "ordinal": 2,
                "source_url": "https://cdn.example.org/img",
                "path": None,
                "status": "failed",
                "reason": "http_error",
            },
        ],
        "permissions": {"asr": False, "vision": False, "cloud_processing": False},
        "artifacts": [dataclasses.asdict(a) for a in writer.artifacts],
        "relations": [],
    }
    writer.write_manifest(manifest)
    writer.finish()
    with service.catalog_connection() as db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES (?,?,?,?,?)",
            (rid, "web", "https://example.org/p", None, "article"),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,adapter_revision,coverage_mode,coverage_complete,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                "https://example.org/p",
                "2026-12-28T00:00:00Z",
                "public",
                "web",
                "1",
                "full_text",
                0,
                f"objects/{rid}/captures/{cid}",
            ),
        )
        db.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (new_ulid(), cid, "image", rec.path, rec.mime, rec.bytes, rec.sha256),
        )
        db.commit()
        # R3-S03: Manifest collision alone (even with single MD URL) blocks reuse.
        md_single = "![one](https://cdn.example.org/img?id=1)"
        reusable_manifest, _prov, shas = _load_verified_existing_images(
            db, service.cfg.library_root, rid, cid, article_content_md=md_single
        )
        assert reusable_manifest == {}
        assert rec.sha256 in shas

        # R3-S03: Markdown collision alone (with unique manifest entry) blocks reuse.
        manifest["images"] = [manifest["images"][0]]
        writer.manifest_path.write_text(
            __import__("json").dumps(manifest), encoding="utf-8"
        )
        md_pair = "![one](https://cdn.example.org/img?id=1)\n![two](https://cdn.example.org/img?id=2)"
        reusable_md, _prov2, shas2 = _load_verified_existing_images(
            db, service.cfg.library_root, rid, cid, article_content_md=md_pair
        )
        assert reusable_md == {}
        assert rec.sha256 in shas2


def test_preview_counts_distinct_query_urls_and_blocks_lazy_src_cross_reuse(tmp_path):
    import dataclasses

    from siftark.service.article_repair import _load_verified_existing_images

    service = ClipService(LibraryConfig(tmp_path / "lib"))
    img_a = _png_bytes((10, 20, 240))
    img_b = _png_bytes((240, 20, 10))
    img_c = _png_bytes((20, 200, 80))

    # R3-S01: /img?id=1 saved and /img?id=2 failed -> preview reports discovered=2, saved=1.
    rid1, cid1 = new_ulid(), new_ulid()
    body_text = (
        "这是一段足够长的测试正文，用于验证图片补图预览和跨版本防串图逻辑，"
        "确保在查询参数不同的图片地址映射到同一脱敏路径时，不会漏报缺图也不会错误复用旧图片。"
    )
    html_s01 = (
        "<html><head><title>双图查询参数</title></head><body>"
        f"<article><p>{body_text}</p>"
        '<p><img src="https://cdn.example.org/img?id=1" alt="图一"/></p>'
        '<p><img src="https://cdn.example.org/img?id=1" alt="图一重复"/></p>'
        '<p><img src="https://cdn.example.org/img?id=2" alt="图二"/></p>'
        "</article></body></html>"
    )
    w1 = CaptureWriter(service.cfg.library_root, rid1, cid1)
    h1 = w1.write_artifact("source_html", "source.html", html_s01, mime="text/html")
    a1 = w1.write_artifact("image", "a.png", img_a, mime="image/png", subdir="assets")
    w1.write_manifest(
        {
            "schema_version": 1,
            "resource_id": rid1,
            "capture_id": cid1,
            "submitted_url": "https://example.org/s01",
            "resolved_page_url": None,
            "canonical_identity": {
                "platform": "web",
                "native_id": "https://example.org/s01",
                "part_id": None,
            },
            "content_type": "article",
            "access_state": "public",
            "captured_at": "2026-12-28T00:00:00Z",
            "published_at": None,
            "provenance": {"adapter": "web", "adapter_revision": "1", "method": "test"},
            "coverage": {"mode": "full_text", "complete": False, "missing": ["image_3:http_error"]},
            "images": [
                {
                    "ordinal": 1,
                    "source_url": "https://cdn.example.org/img",
                    "path": a1.path,
                    "status": "saved",
                    "reason": None,
                },
                {
                    "ordinal": 2,
                    "source_url": "https://cdn.example.org/img",
                    "path": a1.path,
                    "status": "saved",
                    "reason": None,
                },
                {
                    "ordinal": 3,
                    "source_url": "https://cdn.example.org/img",
                    "path": None,
                    "status": "failed",
                    "reason": "http_error",
                },
            ],
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [dataclasses.asdict(a) for a in w1.artifacts],
            "relations": [],
        }
    )
    w1.finish()
    with service.catalog_connection() as db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES (?,?,?,?,?)",
            (rid1, "web", "https://example.org/s01", None, "article"),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,adapter_revision,coverage_mode,coverage_complete,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid1,
                rid1,
                "https://example.org/s01",
                "2026-12-28T00:00:00Z",
                "public",
                "web",
                "1",
                "full_text",
                0,
                f"objects/{rid1}/captures/{cid1}",
            ),
        )
        for kind, rec in (("source_html", h1), ("image", a1)):
            db.execute(
                "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                "VALUES (?,?,?,?,?,?,?)",
                (new_ulid(), cid1, kind, rec.path, rec.mime, rec.bytes, rec.sha256),
            )
        db.commit()
        preview = preview_image_repair(db, service.cfg.library_root, rid1, cid1)
        assert preview.discovered_images == 2
        assert preview.saved_images == 1
        assert preview.missing_images == 1
        assert preview.can_repair is True

    # R3-B02: Old src=?id=1 vs new data-src=?id=2 MUST NOT cross-reuse image A for B.
    rid2, cid2 = new_ulid(), new_ulid()
    html_b02 = (
        "<html><head><title>懒加载地址变更</title></head><body>"
        f"<article><p>{body_text}</p>"
        '<p><img src="https://93.184.216.34/img?id=1" '
        'data-src="https://93.184.216.34/img?id=2" alt="图B"/></p>'
        '<p><img data-src="https://93.184.216.34/extra.png" alt="新图C"/></p>'
        "</article></body></html>"
    )
    w2 = CaptureWriter(service.cfg.library_root, rid2, cid2)
    h2 = w2.write_artifact("source_html", "source.html", html_b02, mime="text/html")
    a2 = w2.write_artifact("image", "a.png", img_a, mime="image/png", subdir="assets")
    w2.write_manifest(
        {
            "schema_version": 1,
            "resource_id": rid2,
            "capture_id": cid2,
            "submitted_url": "https://example.org/b02",
            "resolved_page_url": None,
            "canonical_identity": {
                "platform": "web",
                "native_id": "https://example.org/b02",
                "part_id": None,
            },
            "content_type": "article",
            "access_state": "public",
            "captured_at": "2026-12-28T00:00:00Z",
            "published_at": None,
            "provenance": {"adapter": "web", "adapter_revision": "1", "method": "test"},
            "coverage": {"mode": "full_text", "complete": True, "missing": []},
            "images": [
                {
                    "ordinal": 1,
                    "source_url": "https://93.184.216.34/img",
                    "path": a2.path,
                    "status": "saved",
                    "reason": None,
                },
            ],
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [dataclasses.asdict(a) for a in w2.artifacts],
            "relations": [],
        }
    )
    w2.finish()
    with service.catalog_connection() as db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,part_id,content_type) "
            "VALUES (?,?,?,?,?)",
            (rid2, "web", "https://example.org/b02", None, "article"),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,adapter,adapter_revision,coverage_mode,coverage_complete,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid2,
                rid2,
                "https://example.org/b02",
                "2026-12-28T00:00:00Z",
                "public",
                "web",
                "1",
                "full_text",
                1,
                f"objects/{rid2}/captures/{cid2}",
            ),
        )
        for kind, rec in (("source_html", h2), ("image", a2)):
            db.execute(
                "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                "VALUES (?,?,?,?,?,?,?)",
                (new_ulid(), cid2, kind, rec.path, rec.mime, rec.bytes, rec.sha256),
            )
        db.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,text,origin) VALUES (?,?,?,?,?)",
            (new_ulid(), cid2, 0, body_text, "source"),
        )
        db.commit()
        reusable, _keys, shas = _load_verified_existing_images(
            db,
            service.cfg.library_root,
            rid2,
            cid2,
            article_content_md="![图B](https://93.184.216.34/img?id=2)",
            source_html=html_b02,
            base_url="https://example.org/b02",
        )
        assert reusable == {}
        assert a2.sha256 in shas

    requested: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requested.append(str(req.url))
        payload = img_b if "id=2" in str(req.url) else img_c
        return httpx.Response(200, content=payload, headers={"Content-Type": "image/png"})

    outcome = repair_article_images(
        service,
        rid2,
        expected_capture_id=cid2,
        transport=httpx.MockTransport(handler),
    )
    assert any("id=2" in u for u in requested)
    assert outcome.status == "no_gain"
    assert outcome.new_capture_id is None
