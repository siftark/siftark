"""Controlled anonymous static media downloader for browser-clipped X posts.

Delegates Pinned-IP connection binding, manual redirects, streaming byte budgets,
and full Pillow pixel decoding to ``siftark.media.safe_media`` while enforcing
X's strict ``pbs.twimg.com`` allowlist, stripped Referer, and avatar bounds.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from siftark.media.safe_media import (
    STATIC_RASTER_MIME,
    MediaPolicy,
    SafeMediaSession,
)
from siftark.media.safe_media import (
    _PinnedPublicBackend as _SafePinnedPublicBackend,
)
from siftark.policy import NetworkGuard
from siftark.service.browser_records import XMediaCandidate, is_allowed_x_media_url

if False:  # pragma: no cover — keep type reference without importing PIL at bridge boot
    from siftark.media.image_verify import VerifiedImage

MAX_AVATAR_BYTES = 2 * 1024 * 1024
MAX_AVATAR_DIM = 512
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_CLIP_MEDIA_BYTES = 32 * 1024 * 1024
MAX_MEDIA_REDIRECTS = 3

_ALLOWED_HOST = "pbs.twimg.com"
_ALLOWED_PREFIXES = (
    "/media/",
    "/card_img/",
    "/ext_tw_video_thumb/",
    "/amplify_video_thumb/",
    "/tweet_video_thumb/",
    "/profile_images/",
)


_X_MEDIA_POLICY = MediaPolicy(
    allowed_hosts=frozenset({_ALLOWED_HOST}),
    allowed_path_prefixes=_ALLOWED_PREFIXES,
    https_only=True,
    allowed_mime=STATIC_RASTER_MIME,
    referer_for_url=None,
    url_validator=is_allowed_x_media_url,
    max_per_file_bytes=MAX_PHOTO_BYTES,
    max_total_bytes=MAX_CLIP_MEDIA_BYTES,
    max_redirects=MAX_MEDIA_REDIRECTS,
    allow_single_frame_gif=False,
)


class _PinnedPublicBackend(_SafePinnedPublicBackend):
    """X-scoped Pinned-IP backend preserving the single-argument ``(guard)`` signature."""

    def __init__(self, guard: NetworkGuard, *, deadline: float | None = None) -> None:
        super().__init__(guard, _X_MEDIA_POLICY, deadline=deadline)


@dataclass(frozen=True, slots=True)
class XMediaResult:
    candidate: XMediaCandidate
    status: str  # "saved" | "failed"
    reason: str | None = None
    data: bytes | None = None
    ext: str | None = None
    mime: str | None = None
    sha256: str | None = None
    meta: VerifiedImage | None = None


def download_x_media(
    candidates: list[XMediaCandidate],
    *,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None = None,
    per_timeout: float = 8.0,
    total_budget: float = 20.0,
    max_total_bytes: int = MAX_CLIP_MEDIA_BYTES,
) -> list[XMediaResult]:
    """Download and decode-verify static X media candidates within strict bounds."""
    if not candidates:
        return []
    policy = MediaPolicy(
        allowed_hosts=frozenset({_ALLOWED_HOST}),
        allowed_path_prefixes=_ALLOWED_PREFIXES,
        https_only=True,
        allowed_mime=STATIC_RASTER_MIME,
        referer_for_url=None,
        url_validator=is_allowed_x_media_url,
        max_per_file_bytes=MAX_PHOTO_BYTES,
        max_total_bytes=max_total_bytes,
        max_redirects=MAX_MEDIA_REDIRECTS,
        per_timeout=per_timeout,
        total_budget=total_budget,
        allow_single_frame_gif=False,
    )
    seen_sha: set[str] = set()
    results: list[XMediaResult] = []
    with SafeMediaSession(guard, policy, transport=transport) as session:
        for candidate in candidates:
            if not is_allowed_x_media_url(candidate.url):
                results.append(XMediaResult(candidate, "failed", reason="forbidden_target"))
                continue
            is_avatar = candidate.role == "avatar"
            res = session.fetch(
                candidate.url,
                max_bytes=MAX_AVATAR_BYTES if is_avatar else MAX_PHOTO_BYTES,
                max_dimension=MAX_AVATAR_DIM if is_avatar else None,
            )
            if res.status != "saved" or res.sha256 is None:
                results.append(
                    XMediaResult(candidate, "failed", reason=res.reason or "network_error")
                )
                continue
            if not is_avatar and res.sha256 in seen_sha:
                continue
            if not is_avatar:
                seen_sha.add(res.sha256)
            results.append(
                XMediaResult(
                    candidate=candidate,
                    status="saved",
                    data=res.data,
                    ext=res.ext,
                    mime=res.mime,
                    sha256=res.sha256,
                    meta=res.meta,
                )
            )
    return results
