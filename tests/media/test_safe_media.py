"""Tests for shared Pinned-IP safe_media downloader and raster verifier."""

from __future__ import annotations

import io

import httpx
from PIL import Image

from siftark.media.safe_media import (
    STATIC_RASTER_MIME,
    WEB_RASTER_MIME,
    MediaPolicy,
    SafeMediaSession,
    verify_raster_bytes,
)
from siftark.policy import load_policy
from siftark.policy.network import NetworkGuard


def _png_bytes(size=(4, 4), color=(10, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _animated_gif_bytes() -> bytes:
    buf = io.BytesIO()
    f1 = Image.new("RGB", (4, 4), (255, 0, 0))
    f2 = Image.new("RGB", (4, 4), (0, 255, 0))
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


def _single_frame_gif_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (20, 180, 90)).save(buf, format="GIF")
    return buf.getvalue()


def _guard(tmp_path, ips=("93.184.216.34",)):
    from siftark.policy.default import write_default_policy

    policy_path = write_default_policy(tmp_path / "policy.json")
    return NetworkGuard(load_policy(policy_path), resolver=lambda _host: list(ips))


def test_strips_cookie_auth_and_applies_policy_referer(tmp_path):
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["cookie"] = req.headers.get("cookie")
        seen["auth"] = req.headers.get("authorization")
        seen["referer"] = req.headers.get("referer")
        seen["enc"] = req.headers.get("accept-encoding")
        return httpx.Response(200, content=_png_bytes(), headers={"Content-Type": "image/png"})

    policy = MediaPolicy(
        allowed_hosts=frozenset({"mmbiz.qpic.cn"}),
        allowed_mime=STATIC_RASTER_MIME,
        referer_for_url=lambda _u: "https://mp.weixin.qq.com/",
    )
    with SafeMediaSession(
        _guard(tmp_path), policy, transport=httpx.MockTransport(handler)
    ) as session:
        res = session.fetch("https://mmbiz.qpic.cn/mmbiz_png/abc/640")
    assert res.status == "saved"
    assert seen["cookie"] is None
    assert seen["auth"] is None
    assert seen["referer"] == "https://mp.weixin.qq.com/"
    assert seen["enc"] == "identity"


def test_rejects_header_only_fake_png_and_compressed_encoding(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        if "fake" in str(req.url):
            return httpx.Response(
                200,
                content=b"\x89PNG\r\n\x1a\nfake-body",
                headers={"Content-Type": "image/png"},
            )
        return httpx.Response(
            200,
            stream=httpx.ByteStream(_png_bytes()),
            headers={"Content-Type": "image/png", "Content-Encoding": "gzip"},
        )

    policy = MediaPolicy(allowed_mime=STATIC_RASTER_MIME)
    with SafeMediaSession(
        _guard(tmp_path), policy, transport=httpx.MockTransport(handler)
    ) as session:
        fake = session.fetch("https://cdn.example.com/fake.png")
        comp = session.fetch("https://cdn.example.com/comp.png")
    assert fake.status == "failed" and fake.reason == "decode_failed"
    assert comp.status == "failed" and comp.reason == "unsupported_encoding"


def test_single_frame_gif_allowed_but_animated_rejected(tmp_path):
    single = _single_frame_gif_bytes()
    anim = _animated_gif_bytes()
    meta = verify_raster_bytes(single, ".gif", allow_single_frame_gif=True)
    assert meta.frames == 1 and meta.format == "GIF"

    def handler(req: httpx.Request) -> httpx.Response:
        body = anim if "anim" in str(req.url) else single
        return httpx.Response(200, content=body, headers={"Content-Type": "image/gif"})

    policy = MediaPolicy(allowed_mime=WEB_RASTER_MIME, allow_single_frame_gif=True)
    with SafeMediaSession(
        _guard(tmp_path), policy, transport=httpx.MockTransport(handler)
    ) as session:
        ok = session.fetch("https://cdn.example.com/single.gif")
        bad = session.fetch("https://cdn.example.com/anim.gif")
    assert ok.status == "saved" and ok.ext == ".gif"
    assert bad.status == "failed" and bad.reason == "animated_image"


def test_rejects_redirect_to_private_ip_and_streams_byte_cap(tmp_path):
    def handler(req: httpx.Request) -> httpx.Response:
        if "redir" in str(req.url):
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret.png"})
        return httpx.Response(200, content=_png_bytes(), headers={"Content-Type": "image/png"})

    policy = MediaPolicy(allowed_mime=STATIC_RASTER_MIME, max_total_bytes=32)
    with SafeMediaSession(
        _guard(tmp_path), policy, transport=httpx.MockTransport(handler)
    ) as session:
        r1 = session.fetch("https://cdn.example.com/redir.png")
        r2 = session.fetch("https://cdn.example.com/big.png")
    assert r1.status == "failed" and r1.reason == "forbidden_target"
    assert r2.status == "failed" and r2.reason == "too_large"


def test_streaming_deadline_aborts_slow_trickle_chunks_without_buffering(tmp_path, monkeypatch):
    import siftark.media.safe_media as sm

    now = [100.0]
    yielded = [0]

    class TrickleStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(10):
                yielded[0] += 1
                now[0] += 0.6
                yield b"a" * 64

    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "image/png"},
            stream=TrickleStream(),
        )

    policy = MediaPolicy(allowed_mime=STATIC_RASTER_MIME, total_budget=1.0)
    with SafeMediaSession(
        _guard(tmp_path), policy, transport=httpx.MockTransport(handler)
    ) as session:
        res = session.fetch("https://cdn.example.com/slow.png")
    assert res.status == "failed" and res.reason == "budget_exceeded"
    assert yielded[0] <= 2


def test_max_dimension_rejected_before_pixel_load(tmp_path, monkeypatch):
    from unittest.mock import patch

    from PIL.Image import Image as PilImage

    big = _png_bytes(size=(600, 600))

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=big, headers={"Content-Type": "image/png"})

    policy = MediaPolicy(allowed_mime=STATIC_RASTER_MIME, max_dimension=512)
    with (
        patch.object(PilImage, "load", side_effect=AssertionError("must not decode")),
        SafeMediaSession(
            _guard(tmp_path), policy, transport=httpx.MockTransport(handler)
        ) as session,
    ):
        res = session.fetch("https://cdn.example.com/avatar.png")
    assert res.status == "failed" and res.reason == "dimensions_exceeded"


def test_url_allowed_by_policy_enforces_domain_boundary_and_encoded_dotdot():
    from siftark.media.safe_media import url_allowed_by_policy

    suffix_policy = MediaPolicy(allowed_host_suffixes=("example.com",))
    assert url_allowed_by_policy("https://example.com/a.png", suffix_policy) is True
    assert url_allowed_by_policy("https://cdn.example.com/a.png", suffix_policy) is True
    assert url_allowed_by_policy("https://evilexample.com/a.png", suffix_policy) is False

    dot_suffix_policy = MediaPolicy(allowed_host_suffixes=(".example.com",))
    assert url_allowed_by_policy("https://example.com/a.png", dot_suffix_policy) is False
    assert url_allowed_by_policy("https://cdn.example.com/a.png", dot_suffix_policy) is True

    path_policy = MediaPolicy(allowed_path_prefixes=("/ok/",))
    assert url_allowed_by_policy("https://example.com/ok/a.png", path_policy) is True
    assert url_allowed_by_policy("https://example.com/ok/%2e%2e/secret.png", path_policy) is False
    assert not url_allowed_by_policy("https://example.com/ok/%252e%252e/secret.png", path_policy)
    assert url_allowed_by_policy("https://example.com/ok/../secret.png", path_policy) is False


def test_verify_raster_bytes_accepts_uppercase_suffix():
    meta = verify_raster_bytes(_png_bytes(), ".PNG")
    assert meta.format == "PNG"
    assert meta.frames == 1


def test_shared_byte_budget_enforces_aggregate_cap_concurrently(tmp_path):
    """6 concurrent 7 MiB downloads under a 32 MiB cap never exceed 32 MiB."""
    import struct
    import threading
    import zlib
    from concurrent.futures import ThreadPoolExecutor

    from siftark.media.safe_media import SharedByteBudget

    base_png = _png_bytes(size=(4, 4))
    # Insert a valid PNG tEXt chunk so the image is 7 MiB yet Pillow decodes instantly.
    target_bytes = 7 * 1024 * 1024
    pad_len = target_bytes - len(base_png) - 12 - 4
    chunk_data = b"pad\x00" + (b"x" * pad_len)
    chunk_crc = zlib.crc32(b"tEXt" + chunk_data) & 0xFFFFFFFF
    text_chunk = (
        struct.pack(">I", len(chunk_data)) + b"tEXt" + chunk_data + struct.pack(">I", chunk_crc)
    )
    big_png = base_png[:-12] + text_chunk + base_png[-12:]
    assert len(big_png) == target_bytes

    cap = 32 * 1024 * 1024
    chunk_size = 256 * 1024
    barrier = threading.Barrier(6, timeout=5.0)
    guard = _guard(tmp_path)
    budget = SharedByteBudget(cap)
    policy = MediaPolicy(
        allowed_mime=STATIC_RASTER_MIME,
        max_per_file_bytes=8 * 1024 * 1024,
        max_total_bytes=cap,
    )

    class _BarrierStream(httpx.SyncByteStream):
        def __iter__(self):
            barrier.wait()
            for off in range(0, len(big_png), chunk_size):
                yield big_png[off : off + chunk_size]

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "image/png"},
            stream=_BarrierStream(),
        )

    transport = httpx.MockTransport(handler)

    def _download(idx: int):
        with SafeMediaSession(guard, policy, transport=transport, budget=budget) as session:
            return session.fetch(f"https://cdn.example.com/big-{idx}.png")

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_download, range(6)))

    saved = [r for r in results if r.status == "saved"]
    accepted_bytes = sum(len(r.data) for r in saved if r.data is not None)
    assert budget.used <= cap
    assert accepted_bytes <= cap
    assert len(saved) <= 4
    assert any(r.reason == "budget_exceeded" for r in results)
