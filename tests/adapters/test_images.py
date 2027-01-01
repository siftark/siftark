"""localize_images 单测：MockTransport 提供图片字节，全部离线。"""

from __future__ import annotations

import base64
import hashlib
import io

import httpx
import pytest
from PIL import Image

from siftark.adapters.web.images import (
    MAX_DATA_URI_BYTES,
    MAX_IMAGE_BYTES,
    images_manifest_entries,
    localize_images,
    safe_provenance_url,
)
from siftark.objects.writer import CaptureWriter


def _make_image(fmt: str, color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, format=fmt)
    return buf.getvalue()


PNG_BYTES = _make_image("PNG", (24, 120, 200))
JPEG_BYTES = _make_image("JPEG", (220, 80, 40))

# 合法 ULID（Crockford Base32，26 字符）
RESOURCE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CAPTURE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"

PAGE_URL = "https://blog.example.com/posts/1"
PNG_URL = "https://cdn.example.com/img/a.png"
MISSING_URL = "https://cdn.example.com/img/missing.png"
JPEG_URL = "https://cdn.example.com/img/b.jpg"


@pytest.fixture
def writer(tmp_path) -> CaptureWriter:
    return CaptureWriter(tmp_path, RESOURCE_ID, CAPTURE_ID)


def _png_name() -> str:
    return hashlib.sha256(PNG_BYTES).hexdigest()[:16] + ".png"


def _jpeg_name() -> str:
    return hashlib.sha256(JPEG_BYTES).hexdigest()[:16] + ".jpg"


def _serve(images: dict[str, tuple[int, bytes, str]]):
    """images: url -> (status, body, content_type)。"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in images:
            status, body, ctype = images[url]
            return httpx.Response(status, content=body, headers={"Content-Type": ctype})
        return httpx.Response(404, text="nope")

    return httpx.MockTransport(handler)


class TestHappyLocalization:
    def test_images_saved_and_rewritten(self, tmp_path, writer, public_guard):
        md = f"前文\n\n![甲]({PNG_URL})\n\n中间\n\n![乙]({JPEG_URL})\n\n后文"
        transport = _serve(
            {
                PNG_URL: (200, PNG_BYTES, "image/png"),
                JPEG_URL: (200, JPEG_BYTES, "image/jpeg"),
            }
        )
        new_md, outcomes = localize_images(
            md, PAGE_URL, writer=writer, guard=public_guard, transport=transport
        )
        assert [o.status for o in outcomes] == ["saved", "saved"]
        png_rel = f"captures/{CAPTURE_ID}/assets/{_png_name()}"
        jpeg_rel = f"captures/{CAPTURE_ID}/assets/{_jpeg_name()}"
        assert outcomes[0].path == png_rel
        assert outcomes[1].path == jpeg_rel
        assert f"![甲]({png_rel})" in new_md
        assert f"![乙]({jpeg_rel})" in new_md
        assert PNG_URL not in new_md and JPEG_URL not in new_md
        # 文件真实落盘 + writer 登记（kind=image，subdir=assets）
        png_on_disk = (
            tmp_path / "objects" / RESOURCE_ID / "captures" / CAPTURE_ID / "assets" / _png_name()
        )
        assert png_on_disk.read_bytes() == PNG_BYTES
        kinds = {r.kind for r in writer.artifacts}
        assert kinds == {"image"}
        assert len(writer.artifacts) == 2

    def test_referer_header_sent(self, writer, public_guard):
        from siftark.plugins import PlatformPlugin, Plugin, register_plugin

        register_plugin(
            Plugin(
                name="test-img-referer",
                platforms=(
                    PlatformPlugin(
                        id="demo_img",
                        label="DemoImg",
                        source_kind="demo_img",
                        image_referer_rules=(("cdn.demo.example", "https://demo.example/"),),
                    ),
                ),
            )
        )
        seen: dict[str, str | None] = {}
        same_host = "https://blog.example.com/img/local.png"
        plugin_cdn = "https://cdn.demo.example/media/ABC/640"

        def handler(request: httpx.Request) -> httpx.Response:
            seen[str(request.url)] = request.headers.get("referer")
            return httpx.Response(200, content=PNG_BYTES, headers={"Content-Type": "image/png"})

        localize_images(
            f"![cross]({PNG_URL})\n![same]({same_host})\n![plug]({plugin_cdn})",
            f"{PAGE_URL}?token=SECRET",
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert seen[PNG_URL] is None
        assert seen[same_host] == "https://blog.example.com/"
        assert seen[plugin_cdn] == "https://demo.example/"

    def test_title_preserved_and_ordinal_document_order(self, writer, public_guard):
        """R14-T03/REV08：重写保留 ``"title"``；同图两处不同图注各自保留；
        ordinal 为文档序（成功与失败都计数）。"""
        md = (
            f'前文\n\n![甲]({PNG_URL} "甲图题")\n\n中间\n\n'
            f'![甲复用]({PNG_URL} "乙图题")\n\n![坏]({MISSING_URL})\n\n后文'
        )
        transport = _serve(
            {
                PNG_URL: (200, PNG_BYTES, "image/png"),
                MISSING_URL: (403, b"", "text/plain"),
            }
        )
        new_md, outcomes = localize_images(
            md, PAGE_URL, writer=writer, guard=public_guard, transport=transport
        )
        assert [o.ordinal for o in outcomes] == [1, 2, 3]
        assert [o.status for o in outcomes] == ["saved", "saved", "failed"]
        assert outcomes[2].reason == "http_error" and outcomes[2].path is None
        png_rel = outcomes[0].path
        assert f'![甲]({png_rel} "甲图题")' in new_md
        assert f'![甲复用]({png_rel} "乙图题")' in new_md
        assert f"![坏]({MISSING_URL})" in new_md  # 失败保留原 URL

    def test_same_url_deduplicated_single_download(self, writer, public_guard):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(200, content=PNG_BYTES, headers={"Content-Type": "image/png"})

        md = f"![a]({PNG_URL}) 和 ![b]({PNG_URL})"
        new_md, outcomes = localize_images(
            md,
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert len(calls) == 1
        assert [o.status for o in outcomes] == ["saved", "saved"]
        assert outcomes[0].path == outcomes[1].path
        assert new_md.count(f"captures/{CAPTURE_ID}/assets/") == 2

    def test_non_http_untouched(self, writer, public_guard):
        md = "![x](cid:part1.abc) 与 ![y](assets/local.png)"
        new_md, outcomes = localize_images(
            md,
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        )
        assert new_md == md
        assert outcomes == []


class TestDataUri:
    def test_small_data_uri_saved(self, tmp_path, writer, public_guard):
        payload = base64.b64encode(PNG_BYTES).decode()
        uri = f"data:image/png;base64,{payload}"
        new_md, outcomes = localize_images(
            f"![小图]({uri})",
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        )
        assert [o.status for o in outcomes] == ["saved"]
        rel = f"captures/{CAPTURE_ID}/assets/{_png_name()}"
        assert f"![小图]({rel})" in new_md
        assets = tmp_path / "objects" / RESOURCE_ID / "captures" / CAPTURE_ID / "assets"
        assert (assets / _png_name()).exists()

    def test_oversize_data_uri_failed_kept_inline(self, writer, public_guard):
        big = b"\x89PNG\r\n\x1a\n" + b"x" * (MAX_DATA_URI_BYTES + 1)
        uri = f"data:image/png;base64,{base64.b64encode(big).decode()}"
        new_md, outcomes = localize_images(
            f"![大图]({uri})",
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        )
        assert [o.status for o in outcomes] == ["failed"]
        assert outcomes[0].reason == "too_large"
        assert uri in new_md

    def test_broken_data_uri_failed(self, writer, public_guard):
        uri = "data:image/png;base64,%%%not-base64%%%"
        _, outcomes = localize_images(
            f"![坏]({uri})",
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        )
        assert outcomes[0].status == "failed"
        assert outcomes[0].reason == "bad_data_uri"


class TestFailureDegradation:
    """失败降级：保留原 URL + ImageOutcome(failed)，绝不中断。"""

    def test_403_keeps_original_url(self, writer, public_guard):
        transport = _serve({PNG_URL: (403, b"forbidden", "text/html")})
        md = f"![甲]({PNG_URL})"
        new_md, outcomes = localize_images(
            md, PAGE_URL, writer=writer, guard=public_guard, transport=transport
        )
        assert outcomes[0].status == "failed"
        assert outcomes[0].reason == "http_error"
        assert outcomes[0].path is None
        assert new_md == md

    def test_timeout(self, writer, public_guard):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("slow image")

        _, outcomes = localize_images(
            f"![甲]({PNG_URL})",
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert outcomes[0].reason == "timeout"

    def test_non_image_content_type(self, writer, public_guard):
        transport = _serve({PNG_URL: (200, b"<html>403 page</html>", "text/html")})
        _, outcomes = localize_images(
            f"![甲]({PNG_URL})", PAGE_URL, writer=writer, guard=public_guard, transport=transport
        )
        assert outcomes[0].reason == "not_image"

    def test_oversize_download_rejected(self, writer, public_guard):
        huge = b"\x89PNG\r\n\x1a\n" + b"0" * (MAX_IMAGE_BYTES + 1)
        transport = _serve({PNG_URL: (200, huge, "image/png")})
        _, outcomes = localize_images(
            f"![甲]({PNG_URL})", PAGE_URL, writer=writer, guard=public_guard, transport=transport
        )
        assert outcomes[0].reason == "too_large"
        assets_dir = writer.capture_dir / "assets"
        assert not assets_dir.exists() or not any(assets_dir.iterdir())

    def test_internal_image_url_rejected_by_guard(self, writer, public_guard):
        """内网图床：guard 拒绝下载，但保留原 URL 不中断。"""

        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("内网图床不应收到请求")

        md = "![内网](http://127.0.0.1:9000/secret.png)"
        new_md, outcomes = localize_images(
            md,
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert outcomes[0].status == "failed"
        assert outcomes[0].reason == "forbidden_target"
        assert new_md == md

    def test_redirect_hop_to_internal_target_forbidden(self, writer, public_guard):
        """公网图床 302 跳内网：逐跳闸门必须拦下（请求从未发向内网）。"""

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.host != "127.0.0.1", "内网跳转目标不应收到请求"
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8000/x.png"}, text="")

        md = f"![跳转]({PNG_URL})"
        new_md, outcomes = localize_images(
            md,
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert outcomes[0].status == "failed"
        assert outcomes[0].reason == "forbidden_target"
        assert outcomes[0].path is None
        assert new_md == md  # 原 URL 保留，主流程不中断

    def test_mixed_success_and_failure(self, tmp_path, writer, public_guard):
        transport = _serve(
            {
                PNG_URL: (200, PNG_BYTES, "image/png"),
                JPEG_URL: (403, b"no", "text/html"),
            }
        )
        md = f"![好]({PNG_URL})\n\n![坏]({JPEG_URL})"
        new_md, outcomes = localize_images(
            md, PAGE_URL, writer=writer, guard=public_guard, transport=transport
        )
        assert [o.status for o in outcomes] == ["saved", "failed"]
        assert f"captures/{CAPTURE_ID}/assets/{_png_name()}" in new_md
        assert JPEG_URL in new_md


class TestManifestSourceUrlSanitization:
    """R14-T03r1/T03-01：manifest 来源映射生产端脱敏（web/weixin 共用）。

    临时抓取 URL 的签名/token 查询串、userinfo、fragment 绝不持久化；
    ImageOutcome.source_url（抓取身份）保持原 URL 不变。
    """

    SIGNED_URL = (
        "https://cdn.example.com/image.png"
        "?X-Amz-Credential=SYNTHETIC_CREDENTIAL&X-Amz-Signature=SYNTHETIC_SIGNATURE"
    )
    TOKEN_URL = "https://cdn.example.com/image.png?token=SYNTHETIC_TOKEN"

    def _entries(self, writer, public_guard, md, transport):
        _, outcomes = localize_images(
            md, PAGE_URL, writer=writer, guard=public_guard, transport=transport
        )
        return images_manifest_entries(outcomes), outcomes

    def test_signed_url_saved_without_sensitive_query(self, writer, public_guard):
        transport = _serve({self.SIGNED_URL: (200, PNG_BYTES, "image/png")})
        entries, outcomes = self._entries(
            writer, public_guard, f"![签]({self.SIGNED_URL})", transport
        )
        assert entries[0]["status"] == "saved"
        # 持久 source_url 只保留 scheme://host/path，无任何查询串
        assert entries[0]["source_url"] == "https://cdn.example.com/image.png"
        # 抓取身份仍是原 URL（ImageOutcome 不脱敏，抓取/去重用原值）
        assert outcomes[0].source_url == self.SIGNED_URL

    def test_token_image_failure_stays_local_failure(self, writer, public_guard):
        """token 图 403：只记脱敏缺件，不触发 ManifestInvalid 整篇失败。"""
        transport = _serve({self.TOKEN_URL: (403, b"", "text/plain")})
        entries, outcomes = self._entries(
            writer, public_guard, f"![坏]({self.TOKEN_URL})", transport
        )
        assert entries[0]["status"] == "failed" and entries[0]["path"] is None
        assert entries[0]["reason"] == "http_error"
        assert entries[0]["source_url"] == "https://cdn.example.com/image.png"
        assert outcomes[0].source_url == self.TOKEN_URL

    def test_userinfo_and_fragment_stripped(self, writer, public_guard):
        url = "https://user:secret@cdn.example.com:8443/img/x.png?v=1#frag"
        assert safe_provenance_url(url) == "https://cdn.example.com:8443/img/x.png"
        transport = _serve({url: (200, PNG_BYTES, "image/png")})
        entries, outcomes = self._entries(writer, public_guard, f"![u]({url})", transport)
        assert outcomes[0].status == "failed"
        assert outcomes[0].reason == "forbidden_target"
        assert entries[0]["source_url"] == "https://cdn.example.com:8443/img/x.png"

    def test_data_uri_source_url_is_null(self, tmp_path, writer, public_guard):
        payload = base64.b64encode(PNG_BYTES).decode()
        _, outcomes = localize_images(
            f"![小](data:image/png;base64,{payload})",
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        )
        entries = images_manifest_entries(outcomes)
        assert entries[0]["status"] == "saved"
        assert entries[0]["source_url"] is None  # 内联载荷不进 manifest

    def test_plain_queryless_url_kept_as_is(self, writer, public_guard):
        transport = _serve({PNG_URL: (200, PNG_BYTES, "image/png")})
        entries, _ = self._entries(writer, public_guard, f"![p]({PNG_URL})", transport)
        assert entries[0]["source_url"] == PNG_URL

    def test_safe_provenance_url_malformed_and_non_http(self):
        assert safe_provenance_url("javascript:alert(1)") is None
        assert safe_provenance_url("not a url") is None
        assert safe_provenance_url("") is None
        assert safe_provenance_url("data:image/png;base64,AAAA") is None
        # 无 path 的纯 origin 补 /
        assert safe_provenance_url("https://cdn.example.com") == "https://cdn.example.com/"

    def test_sanitized_entries_pass_manifest_forbidden_scan(self, writer, public_guard):
        """脱敏后的条目整体可过 validate_manifest 第二道禁式扫描。"""
        from siftark.objects.manifest import validate_manifest

        transport = _serve(
            {
                self.SIGNED_URL: (200, PNG_BYTES, "image/png"),
                self.TOKEN_URL: (403, b"", "text/plain"),
            }
        )
        md = f"![签]({self.SIGNED_URL})\n\n![坏]({self.TOKEN_URL})"
        entries, _ = self._entries(writer, public_guard, md, transport)
        manifest = {
            "schema_version": 1,
            "resource_id": RESOURCE_ID,
            "capture_id": CAPTURE_ID,
            "submitted_url": PAGE_URL,
            "resolved_page_url": PAGE_URL,
            "canonical_identity": {
                "platform": "web",
                "native_id": "synthetic-t03r1",
                "part_id": None,
            },
            "content_type": "article",
            "access_state": "public",
            "captured_at": "2026-10-16T00:00:00+00:00",
            "published_at": None,
            "provenance": {"adapter": "web", "adapter_revision": None, "method": "test"},
            "coverage": {"mode": "full_text", "complete": False, "missing": []},
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [],
            "relations": [],
            "images": entries,
        }
        validate_manifest(manifest)  # 不 raise：敏感标记零残留


class TestImageRegressions:
    def test_balanced_parentheses_in_markdown_image_url(self, writer, public_guard):
        """ADAPT-BUG-09: Foo_(bar).png is localized without truncating at ')'."""
        paren_url = "https://cdn.example.com/wiki/Foo_(bar).png"
        transport = _serve({paren_url: (200, PNG_BYTES, "image/png")})
        new_md, outcomes = localize_images(
            f"![diagram]({paren_url})",
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=transport,
        )
        assert [o.status for o in outcomes] == ["saved"]
        assert outcomes[0].source_url == paren_url
        assert f"![diagram]({outcomes[0].path})" in new_md

    def test_uppercase_data_uri_localized(self, writer, public_guard):
        """ADAPT-BUG-25: case-insensitive data: URI handling."""
        payload = base64.b64encode(PNG_BYTES).decode()
        uri = f"DATA:IMAGE/PNG;BASE64,{payload}"
        new_md, outcomes = localize_images(
            f"![upper]({uri})",
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        )
        assert [o.status for o in outcomes] == ["saved"]
        assert f"![upper]({outcomes[0].path})" in new_md

    def test_parallel_fetch_preserves_document_order(self, writer, public_guard):
        import threading

        urls = [f"https://cdn.example.com/img/p{i}.png" for i in range(4)]
        bodies = {url: _make_image("PNG", (i * 40, 80, 160)) for i, url in enumerate(urls)}
        barrier = threading.Barrier(len(urls), timeout=3.0)

        def handler(request: httpx.Request) -> httpx.Response:
            barrier.wait()  # proves all 4 requests execute concurrently
            url = str(request.url)
            return httpx.Response(200, content=bodies[url], headers={"Content-Type": "image/png"})

        md = "\n\n".join(f"![img{i}]({u})" for i, u in enumerate(urls))
        new_md, outcomes = localize_images(
            md,
            PAGE_URL,
            writer=writer,
            guard=public_guard,
            transport=httpx.MockTransport(handler),
        )
        assert [o.source_url for o in outcomes] == urls
        assert [o.ordinal for o in outcomes] == [1, 2, 3, 4]
        assert all(o.status == "saved" and o.path for o in outcomes)
        for i, outcome in enumerate(outcomes):
            assert f"![img{i}]({outcome.path})" in new_md
