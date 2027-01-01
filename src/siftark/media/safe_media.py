"""Shared Pinned-IP safe static image downloader and strict raster verifier.

Architectural boundary: depends only on stdlib, httpcore, httpx,
``siftark.policy.network``, and ``siftark.media.image_verify``.
Never imports adapters, service, desktop, or webui modules.
"""

from __future__ import annotations

import hashlib
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from siftark.policy.network import FETCH_EXTERNAL, NetworkForbidden, NetworkGuard

if TYPE_CHECKING:
    from siftark.media.image_verify import VerifiedImage

SAFE_MEDIA_USER_AGENT = "Siftark/0.1 (+https://localhost)"

DEFAULT_MAX_PER_FILE_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 3
DEFAULT_PER_TIMEOUT = 8.0
DEFAULT_TOTAL_BUDGET = 30.0

STATIC_RASTER_MIME: dict[str, tuple[str, str]] = {
    "image/jpeg": (".jpg", "image/jpeg"),
    "image/png": (".png", "image/png"),
    "image/webp": (".webp", "image/webp"),
}

WEB_RASTER_MIME: dict[str, tuple[str, str]] = {
    **STATIC_RASTER_MIME,
    "image/gif": (".gif", "image/gif"),
}

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_STRIPPED_HEADERS = frozenset({"cookie", "authorization", "referer"})
_ALLOWED_MIME_ALIASES = {"image/jpg": "image/jpeg"}


@dataclass(frozen=True, slots=True)
class MediaPolicy:
    """Validation, header, and streaming bounds for safe image fetches."""

    allowed_hosts: frozenset[str] | None = None
    allowed_host_suffixes: tuple[str, ...] = ()
    allowed_path_prefixes: tuple[str, ...] | None = None
    https_only: bool = False
    allowed_mime: Mapping[str, tuple[str, str]] = field(
        default_factory=lambda: STATIC_RASTER_MIME
    )
    referer_for_url: Callable[[str], str | None] | None = None
    url_validator: Callable[[str], bool] | None = None
    max_per_file_bytes: int = DEFAULT_MAX_PER_FILE_BYTES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES
    max_redirects: int = DEFAULT_MAX_REDIRECTS
    per_timeout: float = DEFAULT_PER_TIMEOUT
    total_budget: float = DEFAULT_TOTAL_BUDGET
    max_dimension: int | None = None
    allow_single_frame_gif: bool = False


@dataclass(frozen=True, slots=True)
class SafeMediaResult:
    """Result of downloading and fully pixel-decoding one static image."""

    status: str  # "saved" | "failed"
    reason: str | None = None
    data: bytes | None = None
    ext: str | None = None
    mime: str | None = None
    sha256: str | None = None
    meta: VerifiedImage | None = None


class ByteBudget:
    """Shared received-byte counter across a single clip or article fetch."""

    __slots__ = ("used", "limit")

    def __init__(self, limit: int) -> None:
        self.used = 0
        self.limit = limit

    def remaining(self) -> int:
        return self.limit - self.used

    def charge(self, amount: int) -> None:
        self.used += amount


def _normalize_mime(raw: str) -> str:
    base = (raw or "").split(";")[0].strip().lower()
    return _ALLOWED_MIME_ALIASES.get(base, base)


def _host_allowed(host: str, policy: MediaPolicy) -> bool:
    if policy.allowed_hosts is None and not policy.allowed_host_suffixes:
        return True
    lowered = host.lower()
    if policy.allowed_hosts is not None and lowered in policy.allowed_hosts:
        return True
    return any(lowered.endswith(suffix) for suffix in policy.allowed_host_suffixes)


def url_allowed_by_policy(url: str, policy: MediaPolicy) -> bool:
    """Return True iff ``url`` satisfies scheme, port, host, path, and custom policy rules."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return False
    if "\x00" in url or any(ch.isspace() for ch in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if policy.https_only and scheme != "https":
        return False
    if not policy.https_only and scheme not in ("http", "https"):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").lower()
    if not host:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    allowed_ports = (None, 443) if policy.https_only else (None, 80, 443)
    if port not in allowed_ports:
        return False
    if not _host_allowed(host, policy):
        return False
    if policy.allowed_path_prefixes is not None:
        if ".." in parts.path or "\\" in parts.path:
            return False
        if not parts.path.startswith(policy.allowed_path_prefixes):
            return False
    return not (policy.url_validator is not None and not policy.url_validator(url))


def verify_raster_bytes(
    data: bytes,
    suffix: str,
    *,
    max_bytes: int | None = None,
    max_dim: int | None = None,
    max_pixels: int | None = None,
    allowed_formats: frozenset[str] | None = None,
    allow_single_frame_gif: bool = True,
) -> VerifiedImage:
    """Strictly verify static raster bytes using full Pillow pixel decoding."""
    from siftark.media.image_verify import (
        ImageVerifyError,
        verify_image,
    )

    if not data:
        raise ImageVerifyError("empty_body")
    if max_bytes is not None and len(data) > max_bytes:
        raise ImageVerifyError("too_large")
    if suffix == ".gif" and not allow_single_frame_gif:
        raise ImageVerifyError("unsupported_format")
    meta = verify_image(data, suffix, max_dim=max_dim, max_pixels=max_pixels)
    if meta.frames != 1:
        raise ImageVerifyError("animated_image")
    if allowed_formats is not None and meta.format not in allowed_formats:
        raise ImageVerifyError("decode_failed")
    return meta


class _PinnedPublicBackend(httpcore.SyncBackend):
    """Connect only to guard-validated public IP literals; never re-resolve by hostname."""

    def __init__(
        self,
        guard: NetworkGuard,
        policy: MediaPolicy,
        *,
        deadline: float | None = None,
    ) -> None:
        self._guard = guard
        self._policy = policy
        self._deadline = deadline

    def _remaining_timeout(self, timeout: float | None) -> float | None:
        if self._deadline is None:
            return timeout
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise httpcore.ConnectTimeout("total budget exceeded")
        return min(timeout, remaining) if timeout is not None else remaining

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.NetworkStream:
        allowed_ports = (443,) if self._policy.https_only else (80, 443)
        if not _host_allowed(host, self._policy) or port not in allowed_ports:
            scheme = "https" if port == 443 else "http"
            raise NetworkForbidden("disallowed_media_host", f"{scheme}://{host}:{port}")
        self._remaining_timeout(timeout)
        scheme = "https" if port == 443 else "http"
        ips = self._guard.resolve_public_ips(host, f"{scheme}://{host}")
        last_error: Exception | None = None
        for ip in ips:
            eff_timeout = self._remaining_timeout(timeout)
            try:
                return super().connect_tcp(
                    ip,
                    port,
                    timeout=eff_timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise NetworkForbidden("internal_target", f"{scheme}://{host}")

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options=None,
    ) -> httpcore.NetworkStream:
        raise NetworkForbidden("disallowed_media_host", "unix://")


class PinnedMediaTransport(httpx.HTTPTransport):
    """HTTP/HTTPS transport with DNS-rebinding protection and original-host TLS SNI."""

    def __init__(
        self,
        guard: NetworkGuard,
        policy: MediaPolicy,
        *,
        deadline: float | None = None,
    ) -> None:
        super().__init__(
            verify=True,
            trust_env=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=0),
        )
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
            max_connections=4,
            max_keepalive_connections=0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=_PinnedPublicBackend(guard, policy, deadline=deadline),
        )


def _request_guard_hook(guard: NetworkGuard, policy: MediaPolicy):
    def hook(request: httpx.Request) -> None:
        for key in list(request.headers.keys()):
            if key.lower() in _STRIPPED_HEADERS:
                del request.headers[key]
        url = str(request.url)
        if not url_allowed_by_policy(url, policy):
            raise NetworkForbidden("disallowed_media_host", url)
        guard.check_url(url, FETCH_EXTERNAL)
        if policy.referer_for_url is not None:
            referer = policy.referer_for_url(url)
            if referer:
                request.headers["Referer"] = referer

    return hook


def _fetch_stream(
    client: httpx.Client,
    guard: NetworkGuard,
    policy: MediaPolicy,
    start_url: str,
    *,
    per_limit: int,
    budget: ByteBudget,
    deadline: float,
) -> tuple[bytes | None, str | None, str | None]:
    url = start_url
    for hop in range(policy.max_redirects + 1):
        remaining_time = deadline - time.monotonic()
        if remaining_time <= 0:
            return None, None, "budget_exceeded"
        if not url_allowed_by_policy(url, policy):
            raise NetworkForbidden("disallowed_media_host", url)
        guard.check_url(url, FETCH_EXTERNAL)
        client.cookies.clear()
        req_timeout = min(policy.per_timeout, max(0.05, remaining_time))
        timeout_obj = httpx.Timeout(
            connect=req_timeout,
            read=req_timeout,
            write=req_timeout,
            pool=req_timeout,
        )
        with client.stream("GET", url, timeout=timeout_obj) as response:
            if response.status_code in _REDIRECT_STATUSES:
                if hop >= policy.max_redirects:
                    return None, None, "too_many_redirects"
                location = response.headers.get("location")
                if not location:
                    return None, None, "http_error"
                url = urljoin(url, location)
                continue
            if not 200 <= response.status_code < 300:
                return None, None, "http_error"
            enc = response.headers.get("content-encoding", "").strip().lower()
            if enc not in ("", "identity"):
                return None, None, "unsupported_encoding"
            ctype = _normalize_mime(response.headers.get("content-type", ""))
            if ctype not in policy.allowed_mime:
                return None, None, "not_image"
            limit = min(per_limit, budget.remaining())
            if limit <= 0:
                return None, None, "budget_exceeded"
            declared_raw = response.headers.get("content-length")
            if declared_raw:
                try:
                    if int(declared_raw.split(",")[0].strip()) > limit:
                        return None, None, "too_large"
                except ValueError:
                    pass
            buf = bytearray()
            # Content-Encoding is already restricted to ""/"identity"; chunk_size=None
            # yields every raw network chunk immediately so the total deadline is checked
            # without buffering up to 64 KiB on slow trickle responses.
            for chunk in response.iter_bytes():
                budget.charge(len(chunk))
                if time.monotonic() >= deadline:
                    return None, None, "budget_exceeded"
                if len(buf) + len(chunk) > limit:
                    return None, None, "too_large"
                buf += chunk
            if not buf:
                return None, None, "empty_body"
            return bytes(buf), ctype, None
    return None, None, "too_many_redirects"


class SafeMediaSession:
    """Reusable bounded HTTP session for downloading multiple verified static images."""

    def __init__(
        self,
        guard: NetworkGuard,
        policy: MediaPolicy,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._guard = guard
        self._policy = policy
        self._deadline = time.monotonic() + policy.total_budget
        self._budget = ByteBudget(policy.max_total_bytes)
        self._transport = (
            transport
            if transport is not None
            else PinnedMediaTransport(guard, policy, deadline=self._deadline)
        )
        accept = ",".join(policy.allowed_mime.keys())
        self._client = httpx.Client(
            follow_redirects=False,
            timeout=policy.per_timeout,
            trust_env=False,
            transport=self._transport,
            headers={
                "User-Agent": SAFE_MEDIA_USER_AGENT,
                "Accept": accept,
                "Accept-Encoding": "identity",
            },
            event_hooks={"request": [_request_guard_hook(guard, policy)]},
        )

    def __enter__(self) -> SafeMediaSession:
        return self

    def __exit__(self, *args: object) -> None:
        self._client.close()

    def fetch(
        self,
        url: str,
        *,
        max_bytes: int | None = None,
        max_dimension: int | None = None,
    ) -> SafeMediaResult:
        if time.monotonic() >= self._deadline or self._budget.remaining() <= 0:
            return SafeMediaResult("failed", reason="budget_exceeded")
        if not url_allowed_by_policy(url, self._policy):
            return SafeMediaResult("failed", reason="forbidden_target")
        per_limit = (
            min(max_bytes, self._policy.max_per_file_bytes)
            if max_bytes is not None
            else self._policy.max_per_file_bytes
        )
        try:
            raw, ctype, fail_reason = _fetch_stream(
                self._client,
                self._guard,
                self._policy,
                url,
                per_limit=per_limit,
                budget=self._budget,
                deadline=self._deadline,
            )
        except NetworkForbidden:
            return SafeMediaResult("failed", reason="forbidden_target")
        except httpx.TimeoutException:
            return SafeMediaResult("failed", reason="timeout")
        except socket.gaierror:
            return SafeMediaResult("failed", reason="dns_error")
        except (httpx.HTTPError, OSError):
            return SafeMediaResult("failed", reason="network_error")
        if fail_reason is not None or raw is None or ctype is None:
            return SafeMediaResult("failed", reason=fail_reason or "network_error")

        ext, mime = self._policy.allowed_mime[ctype]
        eff_dim = max_dimension if max_dimension is not None else self._policy.max_dimension
        from siftark.media.image_verify import ImageVerifyError

        try:
            meta = verify_raster_bytes(
                raw,
                ext,
                max_dim=eff_dim,
                allow_single_frame_gif=self._policy.allow_single_frame_gif,
            )
        except ImageVerifyError as exc:
            return SafeMediaResult("failed", reason=exc.reason)
        return SafeMediaResult(
            status="saved",
            data=raw,
            ext=ext,
            mime=mime,
            sha256=hashlib.sha256(raw).hexdigest(),
            meta=meta,
        )
