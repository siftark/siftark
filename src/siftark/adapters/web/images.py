"""正文图片本地化：经 Pinned-IP ``SafeMediaSession`` 下载并完整像素校验。

纪律落地：

- 每张远程图通过 ``media.safe_media``（公网 IP 绑定、逐跳重定向重验、
  ``trust_env=False``、剥离 Cookie/Authorization、``Accept-Encoding: identity``、
  流式字节上限与单调总截止时间）获取，并通过 Pillow 完整解码校验静态
  JPEG/PNG/WebP/单帧 GIF；
- 防盗链 Referer 严格收敛：仅对官方微信图床（``*.qpic.cn`` / ``*.qlogo.cn``）
  携带 ``https://mp.weixin.qq.com/``，对同站点域名仅携带脱敏后的
  ``scheme://host[:port]/``（不含查询串/路径 token），跨域重定向不携带 Referer；
- ``data:`` URI 小图（<=100KB）同样执行严格栅格解码校验（拒绝 SVG / 损坏图 / 动图）；
- **失败降级不中断**：失败保留脱敏后的安全 URL（经 ``safe_provenance_url`` 去
  userinfo/查询串/fragment，避免签名参数残留到 ``source-text.md``）+
  ``ImageOutcome(failed)``，绝不静默吞；
- 落盘文件名 = 内容 sha256 前 16 位 + 校验后的扩展名；同 URL / 同内容去重；
  ordinal 保持文档序（含失败与复用出现位置）。
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import re
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes, urlsplit

import httpx

from siftark.media.safe_media import (
    WEB_RASTER_MIME,
    MediaPolicy,
    SafeMediaResult,
    SafeMediaSession,
    SharedByteBudget,
    verify_raster_bytes,
)
from siftark.objects.writer import ArtifactExistsError, ArtifactRecord, CaptureWriter
from siftark.plugins import iter_platform_plugins
from siftark.policy.network import NetworkGuard, PinnedHttpTransport

__all__ = [
    "IMAGE_TIMEOUT_SECONDS",
    "MAX_CLIP_IMAGE_BYTES",
    "MAX_DATA_URI_BYTES",
    "MAX_IMAGE_BYTES",
    "MAX_REMOTE_IMAGE_CANDIDATES",
    "ImageOutcome",
    "images_manifest_entries",
    "localize_images",
    "safe_provenance_url",
]

#: 单张图片下载超时（秒）
IMAGE_TIMEOUT_SECONDS = 8.0

#: 整篇图片总超时（秒）
IMAGE_TOTAL_BUDGET_SECONDS = 30.0

#: 单图大小上限（8MB）
MAX_IMAGE_BYTES = 8 * 1024 * 1024

#: 单篇远程图片实际接收字节总上限（32MB）
MAX_CLIP_IMAGE_BYTES = 32 * 1024 * 1024

#: 单篇远程图片候选上限
MAX_REMOTE_IMAGE_CANDIDATES = 64

#: 并行图片下载与 Pillow 校验线程上限
_MAX_IMAGE_WORKERS = 6

#: data: URI 小图落盘上限（100KB）
MAX_DATA_URI_BYTES = 100 * 1024

#: Backward-compatible image regex (supports up to two levels of balanced parens in URLs).
_MD_IMAGE_RE = re.compile(
    r"!\[([^\]]*)\]\(\s*"
    r"(<[^>]+>|(?:[^()\s]|\((?:[^()\s]|\([^()\s]*\))*\))+)"
    r'(?:\s+"([^"]*)")?\s*\)'
)
#: 代码围栏与行内代码：图片本地化跳过代码段，避免改写示例代码或意外请求示例 URL
_MD_CODE_SEGMENT_RE = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)")


def _sub_md_images(segment: str, repl) -> str:
    """Replace Markdown images ``![alt](url "title")`` supporting balanced parens in URLs."""
    out: list[str] = []
    pos = 0
    length = len(segment)
    while pos < length:
        start = segment.find("![", pos)
        if start == -1:
            out.append(segment[pos:])
            break
        out.append(segment[pos:start])
        alt_end = segment.find("]", start + 2)
        if alt_end == -1 or alt_end + 1 >= length or segment[alt_end + 1] != "(":
            out.append(segment[start : start + 2])
            pos = start + 2
            continue
        alt = segment[start + 2 : alt_end]
        cursor = alt_end + 2
        while cursor < length and segment[cursor].isspace():
            cursor += 1
        if cursor >= length:
            out.append(segment[start:])
            break
        if segment[cursor] == "<":
            url_end = segment.find(">", cursor + 1)
            if url_end == -1:
                out.append(segment[start : cursor + 1])
                pos = cursor + 1
                continue
            raw_url = segment[cursor + 1 : url_end]
            cursor = url_end + 1
        else:
            url_start = cursor
            depth = 0
            while cursor < length:
                ch = segment[cursor]
                if ch == "\\" and cursor + 1 < length:
                    cursor += 2
                    continue
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    if depth == 0:
                        break
                    depth -= 1
                elif ch.isspace():
                    break
                cursor += 1
            raw_url = segment[url_start:cursor]
            if not raw_url:
                out.append(segment[start:cursor])
                pos = cursor
                continue
        while cursor < length and segment[cursor].isspace():
            cursor += 1
        title = ""
        if cursor < length and segment[cursor] == '"':
            title_end = segment.find('"', cursor + 1)
            if title_end == -1:
                out.append(segment[start : cursor + 1])
                pos = cursor + 1
                continue
            title = segment[cursor + 1 : title_end]
            cursor = title_end + 1
            while cursor < length and segment[cursor].isspace():
                cursor += 1
        if cursor < length and segment[cursor] == ")":
            raw_match = segment[start : cursor + 1]
            out.append(repl(raw_match, alt, raw_url, title))
            pos = cursor + 1
        else:
            out.append(segment[start : alt_end + 2])
            pos = alt_end + 2
    return "".join(out)


@dataclass(frozen=True, slots=True)
class ImageOutcome:
    """一张正文图的处理结果（成功/失败都如实登记，供 missing 记录）。"""

    source_url: str
    status: str
    path: str | None
    reason: str | None
    ordinal: int = 0


def safe_provenance_url(url: str) -> str | None:
    """持久来源映射用的安全 provenance URL（去 userinfo、查询串与 fragment）。"""
    if not isinstance(url, str) or not url:
        return None
    if url[:5].lower() == "data:":
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme.lower() not in ("http", "https") or not host:
            return None
        netloc = f"[{host}]" if ":" in host else host
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
    except ValueError:
        return None
    return f"{parts.scheme.lower()}://{netloc}{parts.path or '/'}"


def _sanitized_origin(url: str) -> tuple[str | None, str | None]:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme.lower() not in ("http", "https") or not host:
            return None, None
        netloc = f"[{host}]" if ":" in host else host
        if parts.port is not None and parts.port not in (80, 443):
            netloc = f"{netloc}:{parts.port}"
        return host, f"{parts.scheme.lower()}://{netloc}/"
    except ValueError:
        return None, None


def _host_matches_pattern(host: str, pattern: str) -> bool:
    norm = pattern.lower().lstrip("*")
    if not norm:
        return False
    if norm.startswith("."):
        bare = norm[1:]
        return host == bare or host.endswith(norm)
    return host == norm or host.endswith(f".{norm}")


def _page_matches_plugin(page_host: str | None, plugin) -> bool:
    if not page_host:
        return False
    if page_host in plugin.hosts:
        return True
    return any(_host_matches_pattern(page_host, s) for s in plugin.host_suffixes)


def _article_referer_policy(page_url: str):
    page_host, page_origin = _sanitized_origin(page_url)

    def referer_for_url(target_url: str) -> str | None:
        try:
            host = (urlsplit(target_url).hostname or "").lower()
        except ValueError:
            return None
        if not host:
            return None
        for plugin in iter_platform_plugins():
            for pattern, referer in plugin.image_referer_rules:
                if _host_matches_pattern(host, pattern):
                    return referer
        if page_host and page_origin and host == page_host:
            return page_origin
        return None

    return referer_for_url


def images_manifest_entries(outcomes: list[ImageOutcome]) -> list[dict]:
    """逐图来源映射：manifest 可选 ``images`` 数组条目形态。"""
    return [
        {
            "ordinal": o.ordinal,
            "source_url": safe_provenance_url(o.source_url),
            "path": o.path,
            "status": o.status,
            "reason": o.reason,
        }
        for o in outcomes
    ]


def _decode_data_uri(uri: str) -> tuple[bytes, str] | None:
    match = re.match(r"^data:([^;,]*)(;base64)?,(.*)$", uri, re.DOTALL | re.IGNORECASE)
    if match is None:
        return None
    mime, is_b64, payload = match.groups()
    mime = (mime or "image/png").split(";")[0].strip().lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    try:
        data = base64.b64decode(payload, validate=True) if is_b64 else unquote_to_bytes(payload)
    except (binascii.Error, ValueError):
        return None
    return data, mime


class _NonClosingTransport(httpx.BaseTransport):
    """Borrow a shared transport inside per-thread SafeMediaSession instances."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._inner.handle_request(request)

    def close(self) -> None:
        # Caller owns closing the shared transport once all worker threads finish.
        return None


def _fetch_remote_batch(
    urls: list[str],
    *,
    guard: NetworkGuard,
    policy: MediaPolicy,
    transport: httpx.BaseTransport | None,
) -> dict[str, SafeMediaResult]:
    if not urls:
        return {}
    deadline = time.monotonic() + policy.total_budget
    budget = SharedByteBudget(policy.max_total_bytes)
    owns_transport = transport is None
    shared_transport: httpx.BaseTransport = (
        PinnedHttpTransport(
            guard,
            verify=True,
            deadline=deadline,
            max_connections=8,
            max_keepalive_connections=8,
        )
        if transport is None
        else transport
    )

    def _fetch_one(url: str) -> SafeMediaResult:
        with SafeMediaSession(
            guard,
            policy,
            transport=_NonClosingTransport(shared_transport),
            budget=budget,
            deadline=deadline,
        ) as session:
            return session.fetch(url)

    try:
        if len(urls) == 1 or policy.max_total_bytes <= policy.max_per_file_bytes:
            return {url: _fetch_one(url) for url in urls}
        workers = min(_MAX_IMAGE_WORKERS, len(urls))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="siftark-img") as pool:
            futures = [(url, pool.submit(_fetch_one, url)) for url in urls]
            return {url: fut.result() for url, fut in futures}
    finally:
        if owns_transport:
            shared_transport.close()


class _ImageLocalizer:
    def __init__(
        self,
        writer: CaptureWriter,
        prefetched: Mapping[str, SafeMediaResult],
        existing_images: Mapping[str, tuple[bytes, str, str]] | None = None,
    ) -> None:
        self._writer = writer
        self._prefetched = prefetched
        self._existing = existing_images or {}
        self._by_url: dict[str, str] = {}
        self._by_name: dict[str, str] = {}

    def process(self, url: str) -> ImageOutcome:
        if url in self._by_url:
            return ImageOutcome(url, "saved", self._by_url[url], None)
        if url[:5].lower() == "data:":
            return self._save_data_uri(url)
        scheme = urlsplit(url).scheme.lower()
        if scheme not in ("http", "https"):
            return ImageOutcome(url, "failed", None, "unsupported_scheme")
        safe_key = safe_provenance_url(url)
        if safe_key and safe_key in self._existing:
            data, ext, mime = self._existing[safe_key]
            return self._write(url, data, ext, mime)
        res = self._prefetched.get(url)
        if res is None:
            return ImageOutcome(url, "failed", None, "budget_exceeded")
        if res.status != "saved" or res.data is None or res.ext is None or res.mime is None:
            return ImageOutcome(url, "failed", None, res.reason or "network_error")
        return self._write(url, res.data, res.ext, res.mime)

    def _save_data_uri(self, uri: str) -> ImageOutcome:
        decoded = _decode_data_uri(uri)
        if decoded is None:
            return ImageOutcome(uri, "failed", None, "bad_data_uri")
        data, mime = decoded
        if not data:
            return ImageOutcome(uri, "failed", None, "bad_data_uri")
        if len(data) > MAX_DATA_URI_BYTES:
            return ImageOutcome(uri, "failed", None, "too_large")
        entry = WEB_RASTER_MIME.get(mime)
        if entry is None:
            return ImageOutcome(uri, "failed", None, "not_image")
        ext, canonical_mime = entry
        from siftark.media.image_verify import ImageVerifyError

        try:
            verify_raster_bytes(
                data, ext, max_bytes=MAX_DATA_URI_BYTES, allow_single_frame_gif=True
            )
        except ImageVerifyError as exc:
            return ImageOutcome(uri, "failed", None, exc.reason)
        return self._write(uri, data, ext, canonical_mime)

    def _write(self, url: str, data: bytes, ext: str, mime: str) -> ImageOutcome:
        name = hashlib.sha256(data).hexdigest()[:16] + ext
        existing = self._by_name.get(name)
        if existing is not None:
            self._by_url[url] = existing
            return ImageOutcome(url, "saved", existing, None)
        try:
            record: ArtifactRecord = self._writer.write_artifact(
                kind="image", filename=name, data=data, mime=mime, subdir="assets"
            )
        except ArtifactExistsError:
            return ImageOutcome(url, "failed", None, "http_error")
        self._by_url[url] = record.path
        self._by_name[name] = record.path
        return ImageOutcome(url, "saved", record.path, None)


def localize_images(
    content_md: str,
    page_url: str,
    *,
    writer: CaptureWriter,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None = None,
    existing_images: Mapping[str, tuple[bytes, str, str]] | None = None,
) -> tuple[str, list[ImageOutcome]]:
    """把 content_md 里的远程图片并行本地化，保持文档序返回（重写后的 md，逐图结果）。"""
    policy = MediaPolicy(
        allowed_mime=WEB_RASTER_MIME,
        referer_for_url=_article_referer_policy(page_url),
        max_per_file_bytes=MAX_IMAGE_BYTES,
        max_total_bytes=MAX_CLIP_IMAGE_BYTES,
        max_redirects=3,
        per_timeout=IMAGE_TIMEOUT_SECONDS,
        total_budget=IMAGE_TOTAL_BUDGET_SECONDS,
        allow_single_frame_gif=True,
    )
    parts = _MD_CODE_SEGMENT_RE.split(content_md)
    existing = existing_images or {}
    remote_urls: list[str] = []
    seen_remote: set[str] = set()

    def _collect(raw_match: str, _alt: str, raw_url: str, _title: str) -> str:
        url = raw_url.strip("<>")
        lowered = url.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            return raw_match
        if url in seen_remote:
            return raw_match
        safe_key = safe_provenance_url(url)
        if safe_key and safe_key in existing:
            return raw_match
        if len(remote_urls) < MAX_REMOTE_IMAGE_CANDIDATES:
            seen_remote.add(url)
            remote_urls.append(url)
        return raw_match

    for idx in range(0, len(parts), 2):
        _sub_md_images(parts[idx], _collect)

    prefetched = _fetch_remote_batch(remote_urls, guard=guard, policy=policy, transport=transport)
    outcomes: list[ImageOutcome] = []
    localizer = _ImageLocalizer(writer, prefetched, existing_images=existing_images)

    def _replace(raw_match: str, alt: str, raw_url: str, title: str) -> str:
        url = raw_url.strip("<>")
        lowered = url.lower()
        if not (
            lowered.startswith("http://")
            or lowered.startswith("https://")
            or lowered.startswith("data:")
        ):
            return raw_match
        outcome = dataclasses.replace(localizer.process(url), ordinal=len(outcomes) + 1)
        outcomes.append(outcome)
        title_part = f' "{title}"' if title else ""
        if outcome.status == "saved" and outcome.path:
            return f"![{alt}]({outcome.path}{title_part})"
        if lowered.startswith("data:"):
            return raw_match
        safe_url = safe_provenance_url(url)
        if safe_url:
            return f"![{alt}]({safe_url}{title_part})"
        return f"![{alt}](invalid-image-url{title_part})"

    for idx in range(0, len(parts), 2):
        parts[idx] = _sub_md_images(parts[idx], _replace)
    rewritten = "".join(parts)
    return rewritten, outcomes
