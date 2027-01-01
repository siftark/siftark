"""Plan C backend tests: source classification, pagination, consistency, and media safety."""

from __future__ import annotations

import io
import json

import pytest
from PIL import Image

from siftark.adapters.web.article import register_article_capture
from siftark.adapters.web.extract import ExtractedArticle
from siftark.application.workspace import Workspace
from siftark.desktop import bridge, media_preview, views
from siftark.desktop.sources import classify_source, extract_x_handle, source_badge
from siftark.extract.result import ExtractResult, RawBlock, finalize_blocks
from siftark.jobs import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.service import ClipService, LibraryConfig, organize


@pytest.fixture
def work(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    media_preview.clear_avatar_cache()
    workspace = Workspace(ClipService(LibraryConfig(tmp_path / "library")))
    yield workspace, home
    workspace.close()
    media_preview.clear_avatar_cache()


def call(w, op, **kwargs):
    reply = bridge.respond(w, bridge.Request(id=1, op=op, args=kwargs))
    assert "data" in reply, reply
    return reply["data"]


def _webp_bytes(size=(96, 96), color=(64, 104, 196)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="WEBP")
    return buf.getvalue()


def _insert_file(w, tmp_path, url: str, text: str, name: str = "doc.md") -> dict:
    file = tmp_path / name
    file.write_text(text, encoding="utf-8")
    receipt = call(w, "capture", url=url, note="", file=str(file), intent="page")
    return call(w, "article", rid=receipt["id"], capture=None, doc=None, cursor=None)


def _insert_x_post(
    w: Workspace,
    url: str,
    author: str,
    *,
    main_text: str,
    quote_text: str | None = None,
    replies: tuple[tuple[str, str], ...] = (),
    image_bytes: bytes | None = None,
    bookmark_tag: bool = False,
) -> tuple[str, str]:
    cfg = w.service.cfg
    rid = new_ulid()
    cid = new_ulid()
    writer = CaptureWriter(cfg.library_root, rid, cid)
    blocks = [
        RawBlock(
            main_text,
            "paragraph",
            meta={"x_role": "main", "x_post": url.split("/")[-1]},
        )
    ]
    if quote_text:
        blocks.append(RawBlock(quote_text, "quote", meta={"x_role": "quote", "x_post": "99999"}))
    for reply_id, reply_text in replies:
        blocks.append(
            RawBlock(reply_text, "paragraph", meta={"x_role": "reply", "x_post": reply_id})
        )
    docs, _ = finalize_blocks(blocks)
    photos = []
    if image_bytes:
        art = writer.write_artifact(
            "image", "x-0001.webp", image_bytes, mime="image/webp", subdir="assets"
        )
        photos.append(
            dict(
                ordinal=1,
                path=art.path,
                status="saved",
                format="WEBP",
                width=320,
                height=180,
                frames=1,
            )
        )
    writer.write_artifact("source_text", "source-text.md", main_text, mime="text/plain")
    import dataclasses

    stamp = "2026-12-26T10:00:00Z"
    manifest = dict(
        schema_version=1,
        resource_id=rid,
        capture_id=cid,
        submitted_url=url,
        resolved_page_url=None,
        canonical_identity=dict(platform="web", native_id=url, part_id=None),
        content_type="article",
        access_state="authenticated",
        captured_at=stamp,
        published_at=None,
        provenance=dict(adapter="x_vault", adapter_revision="1", method="offline_archive"),
        coverage=dict(mode="full_text", complete=False, missing=["x_thread_unverified"]),
        permissions=dict(asr=False, vision=False, cloud_processing=False),
        artifacts=[dataclasses.asdict(a) for a in writer.artifacts],
        images=photos,
        relations=[],
    )
    writer.write_manifest(manifest)
    writer.finish()
    with w.service.catalog_connection() as db, db:
        db.execute(
            "INSERT INTO resources("
            "resource_id,platform,native_id,content_type,title,author,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (rid, "web", url, "article", f"{author}: {main_text[:24]}", author, stamp),
        )
        register_article_capture(
            db,
            adapter="x_vault",
            job_id=None,
            resource_id=rid,
            capture_id=cid,
            submitted_url=url,
            resolved_page_url=None,
            captured_at=stamp,
            published_at=None,
            adapter_revision="1",
            coverage_complete=False,
            missing=["x_thread_unverified"],
            capture_rel_dir=f"objects/{rid}/captures/{cid}",
            writer=writer,
            article=ExtractedArticle(
                f"{author}: {main_text[:24]}", author, None, "", main_text, []
            ),
            doc_result=ExtractResult(docs),
            access_state="authenticated",
        )
        if bookmark_tag:
            organize.add_tag(db, rid, "X 书签")
    return rid, cid


def test_source_classification_exact_hosts_and_boundaries():
    from siftark.plugins import PlatformPlugin, Plugin, register_plugin

    assert classify_source("https://x.com/alice/status/123456", "web", "article") == "x"
    assert classify_source("https://twitter.com/alice/status/123456?s=20", "web", "article") == "x"
    assert classify_source("https://x.com/explore", "web", "article") == "web"
    assert classify_source("https://github.com/org/repo", "web", "article") == "github"
    assert classify_source("https://notgithub.com/org/repo", "web", "article") == "web"
    assert classify_source("https://youtu.be/abc123", "web", "video") == "youtube"
    assert classify_source("file:///tmp/photo.png", "image", "image") == "image"
    assert classify_source("http://[::1", "web", "article") == "web"
    assert source_badge("x", "x.com") == "X"
    assert source_badge("web", "example.org") == "example.org"
    assert extract_x_handle("https://x.com/Design_Lab/status/42") == "Design_Lab"
    assert extract_x_handle("https://example.org", "../etc/passwd") is None

    # Plugin platforms extend source classification dynamically.
    register_plugin(
        Plugin(
            name="test-sources-plugin",
            platforms=(
                PlatformPlugin(
                    id="weixin_mp",
                    label="公众号",
                    source_kind="wechat",
                    hosts=frozenset({"mp.weixin.qq.com"}),
                ),
                PlatformPlugin(
                    id="bilibili",
                    label="B站",
                    source_kind="bilibili",
                    hosts=frozenset({"bilibili.com", "b23.tv"}),
                    host_suffixes=frozenset({".bilibili.com"}),
                    is_video=True,
                ),
            ),
        )
    )
    assert classify_source("https://mp.weixin.qq.com/s/abc", "weixin_mp", "article") == "wechat"
    assert classify_source("https://b23.tv/abc123", "web", "video") == "bilibili"


def test_navigation_sources_and_cross_filtered_pagination(work, tmp_path):
    from siftark.plugins import PlatformPlugin, Plugin, register_plugin

    register_plugin(
        Plugin(
            name="test-nav-wechat",
            platforms=(
                PlatformPlugin(
                    id="weixin_mp",
                    label="公众号",
                    source_kind="wechat",
                    hosts=frozenset({"mp.weixin.qq.com"}),
                ),
            ),
        )
    )
    w, _ = work
    _insert_x_post(
        w,
        "https://x.com/alpha/status/1001",
        "@alpha",
        main_text="First X bookmark with rich thread.",
        replies=(("1002", "Follow-up reply from author."),),
        bookmark_tag=True,
    )
    _insert_x_post(
        w,
        "https://x.com/beta/status/2001",
        "@beta",
        main_text="Ordinary X post without bookmark tag.",
    )
    _insert_file(
        w,
        tmp_path,
        "https://mp.weixin.qq.com/s/wx1",
        "# 公众号长文\n\n这里是公众号正文内容。",
        "wx.md",
    )
    for idx in range(42):
        _insert_file(
            w,
            tmp_path,
            f"https://github.com/demo/repo-{idx}",
            f"# Repo {idx}\n\nRepository notes for item {idx}.",
            f"gh-{idx}.md",
        )
    removed = _insert_file(
        w,
        tmp_path,
        "https://youtu.be/removed01",
        "# Removed\n\nHidden video.",
        "yt.md",
    )
    with w.service.catalog_connection() as db, db:
        organize.soft_remove(db, removed["id"])

    nav = call(w, "navigation")
    counts = {item["id"]: item["count"] for item in nav["sources"]}
    assert counts == {"x": 2, "wechat": 1, "github": 42}
    assert "youtube" not in counts

    page1 = call(w, "shelf", section="all", topic=None, page=1, source="github")
    page2 = call(w, "shelf", section="all", topic=None, page=2, source="github")
    assert page1["total"] == 42
    assert page1["pages"] == 2
    assert len(page1["items"]) == 40
    assert len(page2["items"]) == 2
    assert all(row["source_kind"] == "github" for row in page1["items"])

    x_items = call(w, "shelf", section="all", topic=None, page=1, source="x")["items"]
    assert len(x_items) == 2
    tagged = next(row for row in x_items if row["handle"] == "alpha")
    untagged = next(row for row in x_items if row["handle"] == "beta")
    assert tagged["x_bookmark"] is True
    assert tagged["reply_count"] == 1
    assert untagged["x_bookmark"] is False
    assert untagged["reply_count"] == 0

    empty_filtered = call(w, "shelf", section="pinned", topic=None, page=1, source="wechat")
    assert empty_filtered["total"] == 0
    assert empty_filtered["items"] == []


def test_select_captures_consistency_and_x_block_role_whitelist(work):
    w, _ = work
    img = _webp_bytes((320, 180))
    rid, good_cid = _insert_x_post(
        w,
        "https://x.com/craft/status/5001",
        "@craft",
        main_text="Readable main post body.",
        quote_text="Quoted reference text.",
        replies=(("5002", "Author reply one."), ("5003", "Author reply two.")),
        image_bytes=img,
        bookmark_tag=True,
    )
    # Add a newer failed capture with zero document spans.
    failed_cid = new_ulid()
    with w.service.catalog_connection() as db, db:
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "coverage_mode,coverage_complete,missing,dir) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                failed_cid,
                rid,
                "https://x.com/craft/status/5001",
                "2026-12-27T12:00:00Z",
                "failed",
                "metadata_only",
                0,
                json.dumps(["fetch_failed"]),
                f"objects/{rid}/captures/{failed_cid}",
            ),
        )
        # Inject disallowed meta keys onto the first block to verify strict allowlisting.
        db.execute(
            "UPDATE documents SET meta=? WHERE capture_id=? AND ord=0",
            (json.dumps({"x_role": "main", "x_post": "5001", "evil": "/etc/passwd"}), good_cid),
        )

    [card] = views.shelf(w, "all", None, 1)["items"]
    assert card["capture"] == good_cid
    assert card["media_count"] == 1
    assert card["thumbnail"] is not None
    assert card["reply_count"] == 2

    art = call(w, "article", rid=rid, capture=None, doc=None, cursor=None)
    assert art["capture"] == good_cid
    assert art["reply_count"] == 2
    assert [b["x_role"] for b in art["docs"]] == ["main", "quote", "reply", "reply"]
    assert all("evil" not in b for b in art["docs"])


def test_avatar_and_thumbnail_security_boundaries(work):
    from siftark.plugins import Plugin, VaultProvider, register_plugin

    w, home = work
    avatars = home / "vault/data/assets/avatars"
    avatars.mkdir(parents=True)
    valid_path = avatars / "gooduser.webp"
    valid_path.write_bytes(_webp_bytes((96, 96)))
    # OSS default without a VaultProvider returns None.
    assert media_preview.resolve_x_avatar("GoodUser", sample=False) is None

    register_plugin(
        Plugin(
            name="test-avatar-vault",
            vault_provider=VaultProvider(
                id="x_vault",
                display_name="Test Vault",
                is_configured=lambda: True,
                resolve_avatar=lambda handle: avatars / f"{handle}.webp",
            ),
        )
    )
    assert media_preview.resolve_x_avatar("GoodUser", sample=False) == str(valid_path)
    assert media_preview.resolve_x_avatar("GoodUser", sample=True) is None
    assert media_preview.resolve_x_avatar("../gooduser", sample=False) is None
    assert media_preview.resolve_x_avatar("https://x.com/gooduser", sample=False) is None

    # Fake/invalid WebP header rejected.
    (avatars / "badwebp.webp").write_bytes(b"not a webp image")
    assert media_preview.resolve_x_avatar("badwebp", sample=False) is None

    # Oversized (>2 MiB) rejected.
    (avatars / "huge.webp").write_bytes(_webp_bytes((96, 96)) + b"\x00" * (2 * 1024 * 1024))
    assert media_preview.resolve_x_avatar("huge", sample=False) is None

    # Symlink avatar rejected.
    outside = home / "outside.webp"
    outside.write_bytes(_webp_bytes((96, 96)))
    (avatars / "symuser.webp").symlink_to(outside)
    assert media_preview.resolve_x_avatar("symuser", sample=False) is None

    # SVG capture image is excluded from card thumbnails.
    rid = new_ulid()
    cid = new_ulid()
    writer = CaptureWriter(w.service.cfg.library_root, rid, cid)
    svg = writer.write_artifact(
        "image",
        "vector.svg",
        b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
        mime="image/svg+xml",
        subdir="assets",
    )
    with w.service.catalog_connection() as db, db:
        db.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (rid, "web", "https://example.org/svg", "article", "SVG Test", "2026-12-26T10:00:00Z"),
        )
        db.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "coverage_mode,coverage_complete,missing,dir) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                "https://example.org/svg",
                "2026-12-26T10:00:00Z",
                "ok",
                "full_text",
                1,
                "[]",
                f"objects/{rid}/captures/{cid}",
            ),
        )
        db.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES(?,?,?,?,?,?,?)",
            (new_ulid(), cid, "image", svg.path, "image/svg+xml", svg.bytes, svg.sha256),
        )
        thumb, _, count = media_preview.resolve_card_media(db, w.service.cfg.library_root, rid, cid)
    assert thumb is None
    assert count == 0
