"""Tests for Native Messaging v2 rich X clips, static media guard, and UI projection."""

from __future__ import annotations

import io
import json
import socket
import time
from contextlib import closing
from io import BytesIO
from types import SimpleNamespace

import httpcore
import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from siftark.application.experience import resource_experience
from siftark.catalog import connect
from siftark.desktop import browser as desktop_browser
from siftark.desktop import views
from siftark.desktop.media_preview import clear_avatar_cache, resolve_x_avatar
from siftark.desktop.native_host import HEADER, ORIGIN, serve
from siftark.policy import NetworkForbidden, NetworkGuard, load_policy, network
from siftark.service import ClipService, default_config, init_library
from siftark.service.browser_clips import (
    _load_existing_snapshot,
    recover_pending_browser_x,
    save_rich_x_clip,
)
from siftark.service.browser_records import RichXClip, XMediaCandidate, is_allowed_x_media_url
from siftark.service.image_archive import ImageArchive
from siftark.service.x_media import _PinnedPublicBackend, download_x_media


def _img_resp(data: bytes, ctype: str = "image/webp") -> httpx.Response:
    return httpx.Response(200, headers={"content-type": ctype}, stream=httpx.ByteStream(data))


def _webp_bytes(size: tuple[int, int] = (128, 128), color: tuple[int, int, int] = (50, 90, 140)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="WEBP")
    return buf.getvalue()


def _frame(obj: dict) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return HEADER.pack(len(raw)) + raw


def _reply(data: bytes) -> str:
    assert HEADER.unpack(data[:4])[0] == len(data) - 4
    body = json.loads(data[4:])
    assert body["v"] == 1
    return body["status"]


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(network, "_default_resolver", lambda _: ["93.184.216.34"])
    clear_avatar_cache()
    result = default_config(tmp_path / "books")
    init_library(result)
    return result


def _rich_payload(**overrides):
    base = {
        "v": 2,
        "op": "save",
        "mode": "bookmark_rich",
        "url": "https://x.com/alice/status/5001",
        "scope": "card",
        "main": {
            "id": "5001",
            "handle": "alice",
            "author_name": "Alice",
            "text": "主帖内容",
            "expanded": True,
        },
        "quote": {
            "id": "5002",
            "url": "https://x.com/bob/status/5002",
            "handle": "bob",
            "author_name": "Bob",
            "text": "引用内容",
        },
        "media": [
            {
                "owner": "5001",
                "role": "avatar",
                "ordinal": 1,
                "url": "https://pbs.twimg.com/profile_images/5001/a.webp",
            },
            {
                "owner": "5001",
                "role": "photo",
                "ordinal": 2,
                "url": "https://pbs.twimg.com/media/pic1.webp?name=orig",
            },
        ],
        "has_video": True,
    }
    base.update(overrides)
    return base


def _mock_ws(cfg):
    return SimpleNamespace(
        sample=False,
        service=ClipService(cfg),
        stages=SimpleNamespace(kick=lambda: None, running=lambda: False),
        runner=SimpleNamespace(paused=lambda: False),
    )


def test_base_fixture_validates():
    clip = RichXClip.model_validate(_rich_payload())
    assert clip.main.id == "5001"
    assert clip.main.handle == "alice"


def test_native_host_capabilities_and_v1_preserved(cfg):
    out = BytesIO()
    serve(BytesIO(_frame({"v": 1, "op": "capabilities"})), out, ORIGIN, cfg)
    assert _reply(out.getvalue()) == "v2"
    out = BytesIO()
    serve(BytesIO(_frame({"v": 1, "op": "ping"})), out, ORIGIN, cfg)
    assert _reply(out.getvalue()) == "ready"
    out = BytesIO()
    serve(BytesIO(_frame({"v": 1, "op": "capabilities"})), out, "https://x.com", cfg)
    assert _reply(out.getvalue()) == "blocked"


@pytest.mark.parametrize(
    ("bad", "match"),
    [
        ({"url": "https://x.com/alice/status/9999"}, "main id does not match permalink"),
        ({"url": "https://x.com/mallory/status/5001"}, "main handle does not match permalink"),
        ({"note": "bookmark cannot carry note"}, "unexpected bookmark metadata"),
        ({"tags": ["forbidden"]}, "unexpected bookmark metadata"),
        (
            {"quote": {"id": "5001", "url": "https://x.com/alice/status/5001", "text": "self"}},
            "self-quoting loop rejected",
        ),
        (
            {
                "quote": {
                    "id": "5002",
                    "url": "https://x.com/other/status/5002",
                    "handle": "bob",
                    "text": "mismatched handle",
                }
            },
            "quote handle mismatch",
        ),
        (
            {
                "replies": [
                    {
                        "id": "5003",
                        "url": "https://x.com/evil/status/5003",
                        "handle": "alice",
                        "text": "spoofed handle in reply",
                    }
                ]
            },
            "reply permalink mismatch",
        ),
        (
            {
                "replies": [
                    {
                        "id": "5003",
                        "url": "https://x.com/evil/status/5003",
                        "handle": "evil",
                        "text": "impersonated",
                    }
                ]
            },
            "reply author mismatch",
        ),
        (
            {
                "comments": [
                    {
                        "id": "5004",
                        "url": "https://x.com/evil/status/5004",
                        "handle": "carol",
                        "text": "spoofed comment",
                    }
                ]
            },
            "comment permalink mismatch",
        ),
        (
            {
                "comments": [
                    {
                        "id": "5004",
                        "url": "https://x.com/carol/status/5004",
                        "handle": "carol",
                        "text": "hi",
                    }
                ],
                "media": [
                    {
                        "owner": "5004",
                        "role": "photo",
                        "ordinal": 1,
                        "url": "https://pbs.twimg.com/media/bad.webp",
                    }
                ],
            },
            "invalid media owner",
        ),
        (
            {
                "media": [
                    {
                        "owner": "5001",
                        "role": "photo",
                        "ordinal": 1,
                        "url": "https://evil.example/media/x.webp",
                    }
                ]
            },
            "disallowed x media url",
        ),
        (
            {
                "media": [
                    {
                        "owner": "5001",
                        "role": "photo",
                        "ordinal": 1,
                        "url": "https://pbs.twimg.com/media/x.webp?token%3Ddrop",
                    }
                ]
            },
            "disallowed x media url",
        ),
        (
            {
                "media": [
                    {
                        "owner": "5001",
                        "role": "photo",
                        "ordinal": 1,
                        "url": "https://pbs.twimg.com/media/x.webp?redirect=%2574oken%253Dbad",
                    }
                ]
            },
            "disallowed x media url",
        ),
        (
            {"quote": {"url": "https://x.com/bob/status/5002", "text": "missing quote id"}},
            "quote id mismatch",
        ),
        (
            {"quote": {"url": "https://x.com/alice/status/5001", "text": "self via url"}},
            "quote id mismatch",
        ),
    ],
)
def test_rich_x_clip_rejects_invalid_ownership_and_urls(bad, match):
    with pytest.raises(ValidationError, match=match):
        RichXClip.model_validate(_rich_payload(**bad))
    assert not is_allowed_x_media_url(
        "https://pbs.twimg.com/media/x.webp?redirect=%2574oken%253Dbad"
    )


def test_x_media_downloader_enforces_anonymous_allowlist_cookies_and_redirects(cfg):
    guard = NetworkGuard(load_policy(cfg.policy_path))
    good_img = _webp_bytes((160, 120))
    big_avatar = _webp_bytes((600, 600))
    seen_headers: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        path = request.url.path
        if path == "/media/ok.webp":
            return httpx.Response(
                200,
                headers={"content-type": "image/webp", "set-cookie": "sid=secret; Path=/"},
                stream=httpx.ByteStream(good_img),
            )
        if path == "/media/hop.webp":
            return httpx.Response(
                302,
                headers={
                    "location": "https://pbs.twimg.com/media/hop-final.webp",
                    "set-cookie": "hop=secret; Path=/",
                },
            )
        if path == "/media/hop-final.webp":
            return _img_resp(good_img)
        if path == "/media/redirect-evil.webp":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret.webp"})
        if path == "/media/svg.webp":
            return _img_resp(b"<svg/>", "image/svg+xml")
        if path == "/profile_images/big.webp":
            return _img_resp(big_avatar)
        return httpx.Response(404)

    candidates = [
        XMediaCandidate(owner="1", role="photo", ordinal=1, url="https://pbs.twimg.com/media/ok.webp"),
        XMediaCandidate(owner="1", role="photo", ordinal=2, url="https://pbs.twimg.com/media/hop.webp"),
        XMediaCandidate(
            owner="1", role="photo", ordinal=3, url="https://pbs.twimg.com/media/redirect-evil.webp"
        ),
        XMediaCandidate(owner="1", role="photo", ordinal=4, url="https://pbs.twimg.com/media/svg.webp"),
        XMediaCandidate(
            owner="1", role="avatar", ordinal=5, url="https://pbs.twimg.com/profile_images/big.webp"
        ),
    ]
    results = download_x_media(candidates, guard=guard, transport=httpx.MockTransport(handler))
    # Hop final is duplicate SHA of ok.webp so omitted cleanly after downloading.
    assert [(r.candidate.ordinal, r.status, r.reason) for r in results] == [
        (1, "saved", None),
        (3, "failed", "forbidden_target"),
        (4, "failed", "not_image"),
        (5, "failed", "dimensions_exceeded"),
    ]
    assert len(seen_headers) >= 4
    for headers in seen_headers:
        lower = {k.lower() for k in headers}
        assert not (lower & {"cookie", "authorization", "referer"})


def test_pinned_public_backend_blocks_dns_rebinding_and_connects_by_ip(cfg, monkeypatch):
    from siftark.policy import network as net_mod

    policy = load_policy(cfg.policy_path)
    with monkeypatch.context() as mp:
        clock = [100.0]
        mp.setattr(net_mod.time, "monotonic", lambda: clock[0])
        answers = iter([["93.184.216.34"], ["127.0.0.1"]])
        guard = NetworkGuard(policy, resolver=lambda _host: next(answers))
        connected_hosts: list[tuple[str, int]] = []

        def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
            connected_hosts.append((host, port))
            return object()

        mp.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect)
        backend = _PinnedPublicBackend(guard)
        backend.connect_tcp("pbs.twimg.com", 443)
        # Within 15s TTL: stays pinned to verified public IP (never connects to rebound 127.0.0.1).
        clock[0] += 10.0
        backend.connect_tcp("pbs.twimg.com", 443)
        assert connected_hosts == [("93.184.216.34", 443), ("93.184.216.34", 443)]
        # Once TTL expires: re-resolution detects rebinding to 127.0.0.1 and rejects it.
        clock[0] += 6.0
        with pytest.raises(NetworkForbidden):
            backend.connect_tcp("pbs.twimg.com", 443)
        with pytest.raises(NetworkForbidden):
            backend.connect_tcp("evil.example", 443)
        with pytest.raises(NetworkForbidden):
            backend.connect_tcp("pbs.twimg.com", 8443)
        with pytest.raises(NetworkForbidden):
            backend.connect_unix_socket("/tmp/test.sock")

    # CGNAT 100.64.0.0/10 and IPv4-mapped CGNAT must be rejected as non-global.
    for non_public in ("100.64.0.1", "::ffff:100.64.0.1", "192.0.2.1"):
        cg_guard = NetworkGuard(policy, resolver=lambda _host, ip=non_public: [ip])
        with pytest.raises(NetworkForbidden):
            _PinnedPublicBackend(cg_guard).connect_tcp("pbs.twimg.com", 443)

    # Multi-IP connect honors shared monotonic deadline.
    multi_guard = NetworkGuard(policy, resolver=lambda _host: ["93.184.216.34", "93.184.216.35"])
    seen_timeouts: list[float | None] = []

    def slow_fail(self, host, port, timeout=None, local_address=None, socket_options=None):
        seen_timeouts.append(timeout)
        time.sleep(0.08)
        raise httpcore.ConnectTimeout("timeout")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", slow_fail)
    dl_backend = _PinnedPublicBackend(multi_guard, deadline=time.monotonic() + 0.05)
    with pytest.raises(httpcore.ConnectTimeout):
        dl_backend.connect_tcp("pbs.twimg.com", 443, timeout=8.0)
    assert len(seen_timeouts) == 1 and seen_timeouts[0] is not None and seen_timeouts[0] <= 0.06


def test_x_media_dns_failure_degrades_without_blocking_post(cfg, monkeypatch):
    photo = _webp_bytes((160, 120))

    def fail_once(host):
        raise socket.gaierror("temporary dns failure")

    monkeypatch.setattr(network, "_default_resolver", fail_once)
    clip = RichXClip.model_validate(_rich_payload())
    assert save_rich_x_clip(cfg, clip, transport=httpx.MockTransport(
        lambda _req: _img_resp(photo)
    )) == "saved"
    with closing(connect(cfg.catalog_path)) as db:
        rid = db.execute("SELECT resource_id FROM resources").fetchone()[0]
        cid = db.execute("SELECT capture_id FROM captures").fetchone()[0]
        snap = _load_existing_snapshot(db, cfg, rid, cid)
        assert snap is not None
        assert snap["image_saved"] == 0
        assert snap["image_failed"] == 1
        assert snap["image_failures"][0]["reason"] == "dns_error"


def test_x_media_budgets_charge_redirect_ignored_and_failed_bytes(cfg):
    guard = NetworkGuard(load_policy(cfg.policy_path))
    good_img = _webp_bytes((160, 120))

    class GiantRedirectStream(httpx.SyncByteStream):
        def __iter__(self):
            raise AssertionError("redirect body must not be read")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/media/redir.webp":
            return httpx.Response(
                302,
                headers={"location": "https://pbs.twimg.com/media/after.webp"},
                stream=GiantRedirectStream(),
            )
        if request.url.path == "/media/after.webp":
            return _img_resp(good_img)
        if request.url.path == "/media/bad1.webp":
            return _img_resp(b"x" * 2048)
        if request.url.path == "/media/gzip.webp":
            return httpx.Response(
                200,
                headers={"content-type": "image/webp", "content-encoding": "gzip"},
                stream=httpx.ByteStream(b"\x1f\x8b\x08\x00"),
            )
        if request.url.path == "/media/slow.webp":
            class SlowStream(httpx.SyncByteStream):
                def __iter__(self):
                    yield b"a" * 64
                    time.sleep(0.2)
                    yield b"b" * 64

            return httpx.Response(200, headers={"content-type": "image/webp"}, stream=SlowStream())
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    r_redir = download_x_media(
        [XMediaCandidate(owner="1", role="photo", ordinal=1, url="https://pbs.twimg.com/media/redir.webp")],
        guard=guard,
        transport=transport,
    )
    assert r_redir[0].status == "saved"

    r_budget = download_x_media(
        [
            XMediaCandidate(owner="1", role="photo", ordinal=1, url="https://pbs.twimg.com/media/bad1.webp"),
            XMediaCandidate(owner="1", role="photo", ordinal=2, url="https://pbs.twimg.com/media/after.webp"),
        ],
        guard=guard,
        transport=transport,
        max_total_bytes=2048,
    )
    assert [r.reason for r in r_budget] == ["decode_failed", "budget_exceeded"]

    r_deadline = download_x_media(
        [XMediaCandidate(owner="1", role="photo", ordinal=1, url="https://pbs.twimg.com/media/slow.webp")],
        guard=guard,
        transport=transport,
        total_budget=0.05,
    )
    assert r_deadline[0].reason == "budget_exceeded"

    r_enc = download_x_media(
        [XMediaCandidate(owner="1", role="photo", ordinal=1, url="https://pbs.twimg.com/media/gzip.webp")],
        guard=guard,
        transport=transport,
    )
    assert r_enc[0].reason == "unsupported_encoding"


def test_rich_x_lifecycle_comments_isolated_and_capture_avatar_projected(cfg):
    avatar = _webp_bytes((128, 128), (40, 120, 200))
    photo = _webp_bytes((320, 200), (120, 140, 160))
    poster = _webp_bytes((320, 180), (90, 90, 110))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/profile_images/"):
            return _img_resp(avatar)
        if request.url.path.startswith("/ext_tw_video_thumb/"):
            return _img_resp(poster)
        return _img_resp(photo)

    transport = httpx.MockTransport(handler)
    card_clip = RichXClip.model_validate(_rich_payload())
    assert save_rich_x_clip(cfg, card_clip, transport=transport) == "saved"
    assert save_rich_x_clip(cfg, card_clip, transport=transport) == "exists"

    detail_clip = RichXClip.model_validate(
        _rich_payload(
            scope="detail",
            replies=[
                {
                    "id": "5003",
                    "url": "https://x.com/alice/status/5003",
                    "handle": "alice",
                    "author_name": "Alice",
                    "text": "作者补充楼层",
                }
            ],
            comments=[
                {
                    "id": "5004",
                    "url": "https://x.com/carol/status/5004",
                    "handle": "carol",
                    "author_name": "Carol",
                    "text": "普通路人评论，不该进正文",
                }
            ],
            media=[
                *_rich_payload()["media"],
                {
                    "owner": "5001",
                    "role": "video_poster",
                    "ordinal": 3,
                    "url": "https://pbs.twimg.com/ext_tw_video_thumb/5001/pu/img/p.webp",
                },
            ],
        )
    )
    assert save_rich_x_clip(cfg, detail_clip, transport=transport) == "updated"
    assert save_rich_x_clip(cfg, detail_clip, transport=transport) == "exists"

    with closing(connect(cfg.catalog_path)) as db:
        rid = db.execute("SELECT resource_id FROM resources").fetchone()[0]
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 2
        latest = db.execute(
            "SELECT capture_id FROM captures ORDER BY captured_at DESC, capture_id DESC LIMIT 1"
        ).fetchone()[0]
        docs = [
            r[0]
            for r in db.execute(
                "SELECT text FROM documents WHERE capture_id=? AND origin='source'", (latest,)
            )
        ]
        assert all("普通路人评论" not in t for t in docs)
        assert any("作者补充楼层" in t for t in docs)
        local_avatar = resolve_x_avatar(
            "alice", sample=False, db=db, root=cfg.library_root, rid=rid, cid=latest
        )
        assert local_avatar is not None and local_avatar.endswith("avatar.webp")
        exp = resource_experience(db, ClipService(cfg), rid)
        assert "视频仅保存封面" in exp["coverage_note"]
        assert "可见评论（独立展示）" in exp["coverage_note"]

    ws = _mock_ws(cfg)
    art = views.article(ws, rid=rid, capture=latest, doc=None, cursor=None)
    assert art["avatar"] is not None
    assert art["reply_count"] == 1
    assert len(art["comments"]) == 1 and art["comments"][0]["handle"] == "carol"
    assert "普通路人评论" in art["comments"][0]["text"]
    assert "仅保存当时已展开的帖子文字" not in (art["version_note"] or "")
    manifest = json.loads((cfg.objects_root / rid / "manifest.json").read_text(encoding="utf-8"))
    assert all("?" not in (img.get("source_url") or "") for img in manifest.get("images", []))


def test_rich_x_updates_on_reply_expand_quote_add_avatar_and_same_count_media(cfg):
    avatar = _webp_bytes((96, 96), (20, 40, 60))
    photo_a = _webp_bytes((200, 150), (10, 20, 30))
    photo_b = _webp_bytes((200, 150), (200, 180, 160))

    def make_transport(img_bytes, include_avatar=True):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/profile_images/"):
                if not include_avatar:
                    return httpx.Response(404)
                return _img_resp(avatar)
            return _img_resp(img_bytes)

        return httpx.MockTransport(handler)

    base = _rich_payload(
        scope="detail",
        quote=None,
        replies=[
            {
                "id": "5003",
                "url": "https://x.com/alice/status/5003",
                "handle": "alice",
                "text": "短回复",
            }
        ],
    )
    clip0 = RichXClip.model_validate(base)
    no_av = make_transport(photo_a, include_avatar=False)
    with_av = make_transport(photo_a, include_avatar=True)
    assert save_rich_x_clip(cfg, clip0, transport=no_av) == "saved"

    # Reply text expands (same count) -> updated
    expanded_reply = RichXClip.model_validate(
        {**base, "replies": [{**base["replies"][0], "text": "短回复展开后的完整补充内容"}]}
    )
    assert save_rich_x_clip(cfg, expanded_reply, transport=no_av) == "updated"

    # Newly added quote -> updated
    with_quote = RichXClip.model_validate(
        {
            **base,
            "replies": [{**base["replies"][0], "text": "短回复展开后的完整补充内容"}],
            "quote": {
                "id": "5002",
                "url": "https://x.com/bob/status/5002",
                "handle": "bob",
                "text": "新增引用正文",
            },
        }
    )
    assert save_rich_x_clip(cfg, with_quote, transport=no_av) == "updated"

    # Newly obtained avatar -> updated
    assert save_rich_x_clip(cfg, with_quote, transport=with_av) == "updated"

    # Adding a second image strictly expands media -> updated.
    two_photos = RichXClip.model_validate(
        {
            **base,
            "replies": [{**base["replies"][0], "text": "短回复展开后的完整补充内容"}],
            "quote": {
                "id": "5002",
                "url": "https://x.com/bob/status/5002",
                "handle": "bob",
                "text": "新增引用正文",
            },
            "media": [
                *base["media"],
                {
                    "owner": "5001",
                    "role": "photo",
                    "ordinal": 3,
                    "url": "https://pbs.twimg.com/media/pic2.webp",
                },
            ],
        }
    )

    def handler_two(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/profile_images/"):
            return _img_resp(avatar)
        if request.url.path.endswith("pic2.webp"):
            return _img_resp(photo_b)
        return _img_resp(photo_a)

    res = save_rich_x_clip(cfg, two_photos, transport=httpx.MockTransport(handler_two))
    assert res == "updated"


def test_rich_x_rejects_degraded_detail_and_media_only_all_failed(cfg):
    photo = _webp_bytes((200, 150))
    ok_transport = httpx.MockTransport(
        lambda _req: _img_resp(photo)
    )
    fail_transport = httpx.MockTransport(lambda _req: httpx.Response(503))

    card = RichXClip.model_validate(_rich_payload(scope="card"))
    assert save_rich_x_clip(cfg, card, transport=ok_transport) == "saved"

    # Detail visit where image download fails MUST return "kept" and keep card capture.
    degraded_detail = RichXClip.model_validate(_rich_payload(scope="detail"))
    assert save_rich_x_clip(cfg, degraded_detail, transport=fail_transport) == "kept"
    with closing(connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 1

    # Shorter bookmark_rich card over longer legacy browser_clip returns "kept".
    from siftark.service.browser_clips import Clip, save_clip

    save_clip(
        cfg,
        Clip(
            v=1,
            op="save",
            mode="bookmark_visible",
            url="https://x.com/alice/status/6501",
            text="这是一段非常完整的旧版浏览器可见正文内容，绝不能被更短的折叠卡片覆盖。",
        ),
    )
    shorter_card = RichXClip.model_validate(
        _rich_payload(
            url="https://x.com/alice/status/6501",
            main={"id": "6501", "handle": "alice", "text": "短摘要", "expanded": False},
            quote=None,
            media=[],
            has_video=False,
        )
    )
    assert save_rich_x_clip(cfg, shorter_card, transport=ok_transport) == "kept"

    # Quote identity enrichment (same quote text length, adding url+id) updates.
    no_qurl = RichXClip.model_validate(
        _rich_payload(
            url="https://x.com/alice/status/6601",
            main={"id": "6601", "handle": "alice", "text": "正文", "expanded": True},
            quote={"text": "引用同长正文"},
            comments=[
                {
                    "id": "6602",
                    "url": "https://x.com/carol/status/6602",
                    "handle": "carol",
                    "text": "完整的一段路人评论内容",
                }
            ],
            media=[],
            has_video=False,
        )
    )
    assert save_rich_x_clip(cfg, no_qurl) == "saved"
    # Shortened comment text must be rejected as "kept", not treated as improvement.
    short_comment = RichXClip.model_validate(
        {
            **no_qurl.model_dump(),
            "comments": [
                {
                    "id": "6602",
                    "url": "https://x.com/carol/status/6602",
                    "handle": "carol",
                    "text": "短评",
                }
            ],
        }
    )
    assert save_rich_x_clip(cfg, short_comment) == "kept"
    with_qurl = RichXClip.model_validate(
        {
            **no_qurl.model_dump(),
            "quote": {
                "id": "6603",
                "url": "https://x.com/bob/status/6603",
                "handle": "bob",
                "text": "引用同长正文",
            },
        }
    )
    assert save_rich_x_clip(cfg, with_qurl) == "updated"

    # Collapsed -> expanded re-downloads and keeps images.
    collapsed = RichXClip.model_validate(
        _rich_payload(
            url="https://x.com/alice/status/6001",
            main={"id": "6001", "handle": "alice", "text": "截断正文", "expanded": False},
            quote=None,
            media=[
                {
                    "owner": "6001",
                    "role": "photo",
                    "ordinal": 1,
                    "url": "https://pbs.twimg.com/media/c1.webp",
                }
            ],
            has_video=False,
        )
    )
    assert save_rich_x_clip(cfg, collapsed, transport=ok_transport) == "saved"
    expanded = RichXClip.model_validate(
        _rich_payload(
            url="https://x.com/alice/status/6001",
            main={"id": "6001", "handle": "alice", "text": "截断正文", "expanded": True},
            quote=None,
            media=[
                {
                    "owner": "6001",
                    "role": "photo",
                    "ordinal": 1,
                    "url": "https://pbs.twimg.com/media/c1.webp",
                }
            ],
            has_video=False,
        )
    )
    assert save_rich_x_clip(cfg, expanded, transport=ok_transport) == "updated"
    with closing(connect(cfg.catalog_path)) as db:
        row = db.execute(
            "SELECT resource_id, capture_id FROM captures ORDER BY captured_at DESC LIMIT 1"
        ).fetchone()
        snap = _load_existing_snapshot(db, cfg, row[0], row[1])
        assert snap is not None and snap["expanded"] is True and snap["image_saved"] == 1

    # Textless video post with failed poster writes no placeholder into origin='source'.
    media_only = RichXClip.model_validate(
        {
            "v": 2,
            "op": "save",
            "mode": "bookmark_rich",
            "url": "https://x.com/alice/status/7001",
            "scope": "card",
            "main": {"id": "7001", "handle": "alice", "text": "", "expanded": True},
            "media": [
                {
                    "owner": "7001",
                    "role": "video_poster",
                    "ordinal": 1,
                    "url": "https://pbs.twimg.com/ext_tw_video_thumb/7001/p.webp",
                }
            ],
            "has_video": True,
        }
    )
    assert save_rich_x_clip(cfg, media_only, transport=fail_transport) == "needs_content"
    with closing(connect(cfg.catalog_path)) as db:
        rid = db.execute(
            "SELECT resource_id FROM resources WHERE native_id='https://x.com/alice/status/7001'"
        ).fetchone()[0]
        docs = db.execute(
            "SELECT d.text FROM documents d JOIN captures c USING(capture_id) "
            "WHERE c.resource_id=? AND d.origin='source'",
            (rid,),
        ).fetchall()
        assert docs == []


def test_honest_coverage_and_browser_shelf_labels_for_text_only_rich_x(cfg):
    clip = RichXClip.model_validate(
        _rich_payload(
            url="https://x.com/alice/status/8001",
            main={"id": "8001", "handle": "alice", "text": "纯文字加视频标记", "expanded": True},
            quote=None,
            media=[],
            has_video=True,
        )
    )
    assert save_rich_x_clip(cfg, clip) == "saved"
    with closing(connect(cfg.catalog_path)) as db:
        rid = db.execute("SELECT resource_id FROM resources").fetchone()[0]
        exp = resource_experience(db, ClipService(cfg), rid)
        assert "原视频未下载" in exp["coverage_note"]
        assert "视频仅保存封面" not in exp["coverage_note"]
    inbox = desktop_browser.browser_inbox(_mock_ws(cfg))
    assert inbox["list"]["items"][0]["label"] == "已收正文"


def test_read_paths_reject_traversal_and_symlinks(cfg, tmp_path):
    photo = _webp_bytes((120, 120))
    clip = RichXClip.model_validate(_rich_payload())
    assert save_rich_x_clip(
        cfg,
        clip,
        transport=httpx.MockTransport(
            lambda _req: _img_resp(photo)
        ),
    ) == "saved"
    secret = tmp_path / "secret.json"
    secret.write_text('{"comments":[{"id":"1","handle":"x","url":"https://x.com/x/status/1","text":"leak"}]}')
    with closing(connect(cfg.catalog_path)) as db:
        rid, cid = db.execute("SELECT resource_id, capture_id FROM captures").fetchone()
        link = cfg.objects_root / rid / "captures" / cid / "escape.json"
        link.symlink_to(secret)
        db.execute(
            "UPDATE artifacts SET path=? WHERE capture_id=? AND kind='x_snapshot'",
            (f"captures/{cid}/../../escape.json", cid),
        )
        assert _load_existing_snapshot(db, cfg, rid, cid) is None
        db.execute(
            "UPDATE artifacts SET path=? WHERE capture_id=? AND kind='x_avatar'",
            (f"captures/{cid}/escape.json", cid),
        )
        assert (
            resolve_x_avatar("alice", sample=False, db=db, root=cfg.library_root, rid=rid, cid=cid)
            is None
        )
        db.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,sha256,bytes,mime) "
            "VALUES ('art-bad',?,'x_discussion',?,'0',1,'application/json')",
            (cid, f"captures/{cid}/escape.json"),
        )
        assert views._load_discussion_comments(db, cfg.library_root, rid, cid) == []


def test_publish_failure_restores_previous_manifest_and_leaves_no_orphan_capture(cfg, monkeypatch):
    photo = _webp_bytes((160, 120))
    transport = httpx.MockTransport(
        lambda _req: _img_resp(photo)
    )
    card = RichXClip.model_validate(_rich_payload())
    assert save_rich_x_clip(cfg, card, transport=transport) == "saved"
    with closing(connect(cfg.catalog_path)) as db:
        rid, prev_cid = db.execute("SELECT resource_id, capture_id FROM captures").fetchone()
    manifest_path = cfg.objects_root / rid / "manifest.json"
    before_bytes = manifest_path.read_bytes()
    pending_dir = cfg.library_root / "cache" / "browser-x-pending"

    def boom(self, conn, resource_id, capture_id, writer, manifest):
        writer.write_manifest(dict(manifest))
        return ("write_failed", "InjectedError")

    monkeypatch.setattr(ImageArchive, "publish_latest", boom)
    detail = RichXClip.model_validate(_rich_payload(scope="detail"))
    with pytest.raises(RuntimeError, match="write_failed"):
        save_rich_x_clip(cfg, detail, transport=transport)

    assert manifest_path.read_bytes() == before_bytes
    assert not list(pending_dir.glob("*.json"))
    with closing(connect(cfg.catalog_path)) as db:
        cids = [r[0] for r in db.execute("SELECT capture_id FROM captures").fetchall()]
        assert cids == [prev_cid]
    capture_dirs = [p.name for p in (cfg.objects_root / rid / "captures").iterdir()]
    assert capture_dirs == [prev_cid]

    # Simulated SIGKILL on brand-new resource leaves pending journal + orphan dir.
    fake_rid, fake_cid = "01AAAAAAAAAAAAAAAAAAAAAAAA", "01BBBBBBBBBBBBBBBBBBBBBBBB"
    orphan_dir = cfg.objects_root / fake_rid / "captures" / fake_cid
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "source-text.md").write_text("uncommitted")
    (cfg.objects_root / fake_rid / "manifest.json").write_text(
        json.dumps({"capture_id": fake_cid})
    )
    pending_dir.mkdir(parents=True, exist_ok=True)
    (pending_dir / f"{fake_cid}.json").write_text(
        json.dumps(
            {
                "resource_id": fake_rid,
                "capture_id": fake_cid,
                "previous": None,
                "created_resource": True,
                "manifest": None,
            }
        )
    )
    with closing(connect(cfg.catalog_path)) as db:
        recover_pending_browser_x(db, cfg.library_root)
    assert not (cfg.objects_root / fake_rid).exists()
    assert not list(pending_dir.glob("*.json"))


def test_store_rejects_symlinked_objects_before_creating_dirs(cfg, tmp_path):
    from siftark.objects.layout import UnsafePathError

    outside = tmp_path / "outside"
    outside.mkdir()
    cfg.objects_root.rmdir()
    cfg.objects_root.symlink_to(outside)
    clip = RichXClip.model_validate(_rich_payload(quote=None, media=[], has_video=False))
    with pytest.raises(UnsafePathError):
        save_rich_x_clip(cfg, clip)
    assert list(outside.iterdir()) == []


def test_backup_after_rich_x_has_no_deadlock_and_recovers_pending(cfg, tmp_path):
    from siftark.service.backup import create_backup

    photo = _webp_bytes((120, 120))
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200, headers={"content-type": "image/webp"}, stream=httpx.ByteStream(photo)
        )
    )
    clip = RichXClip.model_validate(_rich_payload())
    assert save_rich_x_clip(cfg, clip, transport=transport) == "saved"
    pending_dir = cfg.library_root / "cache" / "browser-x-pending"
    assert pending_dir.is_dir()
    svc = ClipService(cfg)
    bk1 = create_backup(svc, tmp_path / "bk1")
    assert bk1.ok, bk1.error

    # Simulated uncommitted crash journal is recovered cleanly before backup.
    fake_rid, fake_cid = "01CCCCCCCCCCCCCCCCCCCCCCCC", "01DDDDDDDDDDDDDDDDDDDDDDDD"
    orphan = cfg.objects_root / fake_rid / "captures" / fake_cid
    orphan.mkdir(parents=True)
    (orphan / "source-text.md").write_text("orphan")
    (pending_dir / f"{fake_cid}.json").write_text(
        json.dumps(
            {
                "resource_id": fake_rid,
                "capture_id": fake_cid,
                "previous": None,
                "created_resource": True,
                "manifest": None,
            }
        )
    )
    bk2 = create_backup(svc, tmp_path / "bk2")
    assert bk2.ok, bk2.error
    assert not (cfg.objects_root / fake_rid).exists()
    assert not list(pending_dir.glob("*.json"))


def test_linkless_quote_does_not_borrow_main_id_in_documents_meta(cfg):
    clip = RichXClip.model_validate(
        _rich_payload(
            url="https://x.com/alice/status/8101",
            main={"id": "8101", "handle": "alice", "text": "主帖", "expanded": True},
            quote={"text": "无链接引用正文"},
            media=[],
            has_video=False,
        )
    )
    assert save_rich_x_clip(cfg, clip) == "saved"
    with closing(connect(cfg.catalog_path)) as db:
        rows = db.execute(
            "SELECT meta, text FROM documents WHERE origin='source' AND kind='quote'"
        ).fetchall()
        assert len(rows) >= 1
        assert all(json.loads(meta) == {"x_role": "quote"} for meta, _ in rows)
        assert any("无链接引用正文" in txt for _, txt in rows)


def test_pure_image_repeat_snapshot_returns_exists(cfg):
    photo = _webp_bytes((160, 120))
    transport = httpx.MockTransport(lambda _req: _img_resp(photo))
    clip = RichXClip.model_validate(
        {
            "v": 2,
            "op": "save",
            "mode": "bookmark_rich",
            "url": "https://x.com/alice/status/8151",
            "scope": "card",
            "main": {"id": "8151", "handle": "alice", "text": "", "expanded": True},
            "media": [
                {
                    "owner": "8151",
                    "role": "photo",
                    "ordinal": 1,
                    "url": "https://pbs.twimg.com/media/only.webp",
                }
            ],
            "has_video": False,
        }
    )
    assert save_rich_x_clip(cfg, clip, transport=transport) == "saved"
    assert save_rich_x_clip(cfg, clip, transport=transport) == "exists"


def test_legacy_browser_clip_protects_main_text_against_quote_or_reply_padding(cfg):
    from siftark.service.browser_clips import Clip, save_clip

    url = "https://x.com/alice/status/8201"
    save_clip(
        cfg,
        Clip(
            v=1,
            op="save",
            mode="bookmark_visible",
            url=url,
            text="这是非常完整的一段旧版主帖正文内容，绝不能被引用帖或回复凑长度覆盖掉。",
        ),
    )
    with_long_quote = RichXClip.model_validate(
        _rich_payload(
            url=url,
            main={"id": "8201", "handle": "alice", "text": "折叠短主帖", "expanded": False},
            quote={
                "id": "8202",
                "url": "https://x.com/bob/status/8202",
                "handle": "bob",
                "text": "非常长的引用正文内容" * 10,
            },
            media=[],
            has_video=False,
        )
    )
    assert save_rich_x_clip(cfg, with_long_quote) == "kept"

    with_long_reply = RichXClip.model_validate(
        _rich_payload(
            url=url,
            main={"id": "8201", "handle": "alice", "text": "折叠短主帖", "expanded": False},
            quote=None,
            replies=[
                {
                    "id": "8203",
                    "url": "https://x.com/alice/status/8203",
                    "handle": "alice",
                    "text": "非常长的作者回复内容" * 10,
                }
            ],
            media=[],
            has_video=False,
        )
    )
    assert save_rich_x_clip(cfg, with_long_reply) == "kept"


def test_pinned_backend_rejects_multicast(cfg):
    guard = NetworkGuard(load_policy(cfg.policy_path), resolver=lambda _host: ["224.0.0.1"])
    with pytest.raises(NetworkForbidden):
        _PinnedPublicBackend(guard).connect_tcp("pbs.twimg.com", 443)
