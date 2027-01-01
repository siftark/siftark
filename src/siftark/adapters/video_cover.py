"""Shared safe video cover downloader using the Pinned-IP static media core."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit

import httpx

from siftark.media.safe_media import (
    WEB_RASTER_MIME,
    MediaPolicy,
    SafeMediaSession,
    url_allowed_by_policy,
)
from siftark.objects.writer import ArtifactRecord, CaptureWriter
from siftark.plugins import get_platform_plugin
from siftark.policy.engine import Policy
from siftark.policy.network import NetworkGuard

__all__ = [
    "MAX_COVER_CANDIDATES",
    "VIDEO_COVER_KIND",
    "cover_policy_for_provider",
    "download_video_cover",
]

VIDEO_COVER_KIND = "video_cover"
MAX_COVER_CANDIDATES = 4
_MAX_COVER_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_COVER_BYTES = 8 * 1024 * 1024
_MAX_REDIRECTS = 3
_PER_TIMEOUT_S = 8.0
_TOTAL_BUDGET_S = 16.0

_YOUTUBE_HOSTS = frozenset({"ytimg.com", "ggpht.com", "googleusercontent.com"})
_YOUTUBE_SUFFIXES = (".ytimg.com", ".ggpht.com", ".googleusercontent.com")


def _plugin_cover_policy(provider: str) -> MediaPolicy | None:
    plugin = get_platform_plugin(provider)
    if plugin is None or not plugin.image_referer_rules:
        return None
    hosts: set[str] = set()
    suffixes: list[str] = []
    rule_pairs: list[tuple[str, str]] = []
    for pattern, referer in plugin.image_referer_rules:
        bare = pattern.lower().lstrip("*").lstrip(".")
        if not bare:
            continue
        hosts.add(bare)
        suffixes.append(f".{bare}")
        rule_pairs.append((bare, referer))
    if not hosts:
        return None

    def _referer_for(url: str) -> str | None:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            return None
        for bare, referer in rule_pairs:
            if host == bare or host.endswith(f".{bare}"):
                return referer
        return None

    return MediaPolicy(
        allowed_hosts=frozenset(hosts),
        allowed_host_suffixes=tuple(dict.fromkeys(suffixes)),
        https_only=True,
        allowed_mime=WEB_RASTER_MIME,
        referer_for_url=_referer_for,
        max_per_file_bytes=_MAX_COVER_BYTES,
        max_total_bytes=_MAX_TOTAL_COVER_BYTES,
        max_redirects=_MAX_REDIRECTS,
        per_timeout=_PER_TIMEOUT_S,
        total_budget=_TOTAL_BUDGET_S,
        allow_single_frame_gif=True,
    )


def cover_policy_for_provider(provider: str) -> MediaPolicy:
    """Return strict host, referer, and size limits for a video platform cover."""
    if provider == "youtube":
        return MediaPolicy(
            allowed_hosts=_YOUTUBE_HOSTS,
            allowed_host_suffixes=_YOUTUBE_SUFFIXES,
            https_only=True,
            allowed_mime=WEB_RASTER_MIME,
            referer_for_url=None,
            max_per_file_bytes=_MAX_COVER_BYTES,
            max_total_bytes=_MAX_TOTAL_COVER_BYTES,
            max_redirects=_MAX_REDIRECTS,
            per_timeout=_PER_TIMEOUT_S,
            total_budget=_TOTAL_BUDGET_S,
            allow_single_frame_gif=True,
        )
    plugin_policy = _plugin_cover_policy(provider)
    if plugin_policy is not None:
        return plugin_policy
    raise ValueError(f"unsupported video cover provider: {provider!r}")


def _normalize_candidate(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url:
        return None
    if url.startswith("//"):
        return f"https:{url}"
    if url.startswith("http://"):
        return f"https://{url[len('http://') :]}"
    if url.startswith("https://"):
        return url
    return None


def download_video_cover(
    provider: str,
    candidates: Sequence[str],
    writer: CaptureWriter,
    *,
    policy: Policy,
    guard: NetworkGuard | None = None,
    transport: httpx.BaseTransport | None = None,
) -> tuple[ArtifactRecord | None, str | None]:
    """Download and verify the first safe static cover into ``assets/cover.<ext>``.

    Returns ``(record, None)`` on success, ``(None, None)`` when ``candidates``
    is empty, and ``(None, reason)`` when every candidate fails validation or
    download.
    """
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        url = _normalize_candidate(raw)
        if not url or url in seen:
            continue
        normalized.append(url)
        seen.add(url)
        if len(normalized) >= MAX_COVER_CANDIDATES:
            break
    if not normalized:
        return None, None

    media_policy = cover_policy_for_provider(provider)
    resolved_guard = guard if guard is not None else NetworkGuard(policy)
    last_reason: str | None = None
    with SafeMediaSession(resolved_guard, media_policy, transport=transport) as session:
        for url in normalized:
            if not url_allowed_by_policy(url, media_policy):
                last_reason = "host_rejected"
                continue
            result = session.fetch(url)
            if (
                result.status == "saved"
                and result.data is not None
                and result.ext is not None
                and result.mime is not None
            ):
                record = writer.write_artifact(
                    kind=VIDEO_COVER_KIND,
                    filename=f"cover{result.ext}",
                    data=result.data,
                    mime=result.mime,
                    subdir="assets",
                )
                return record, None
            last_reason = result.reason or "download_failed"
            if last_reason == "budget_exceeded":
                break
    return None, last_reason or "host_rejected"
