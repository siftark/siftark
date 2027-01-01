"""网络目标闸门（铁律 5）：外部抓取只许公网；本地模型只许回环白名单端点。

内网/非公网/回环/云元数据禁止清单（无条件生效——铁律 5 是绝对约束，
policy.network.forbid_internal_targets 即便为 False 也不放宽）：
fetch_external 统一复用严格全球可路由公网判定（_ip_is_public），拒绝
localhost 及 *.localhost（含尾点形态）、127/8、0.0.0.0/8、10/8、
172.16/12、192.168/16、169.254/16（含 169.254.169.254）、CGNAT
100.64/10、多播、保留、文档、基准、广播、::1、::、fc00::/7、fe80::/10、
6to4（2002::/16）、Teredo（2001::/32）、NAT64（64:ff9b::/96 与
64:ff9b:1::/48），以及解析后命中上述网段的域名（含 IPv4-mapped IPv6）。
local_service_allowlist 条目本身亦须为严格回环地址。

DNS 解析器可注入（resolver 参数），默认 socket.getaddrinfo；解析失败
异常原样上抛（属运营错误，不是政策决定）。
"""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from urllib.parse import urlsplit

import httpcore
import httpx

from siftark.policy.engine import Policy

FETCH_EXTERNAL = "fetch_external"
LOCAL_MODEL = "local_model"
VALID_PURPOSES = frozenset({FETCH_EXTERNAL, LOCAL_MODEL})

_FORBIDDEN_IPV4 = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
)
_FORBIDDEN_IPV6 = tuple(
    ipaddress.ip_network(net)
    for net in (
        "::/128",
        "::1/128",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2001::/32",
        "2001:db8::/32",
        "2002::/16",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)
_HEX_DIGITS = frozenset("0123456789abcdef")
_OCT_DIGITS = frozenset("01234567")


class NetworkForbidden(Exception):
    """网络目标被拒。category 为脱敏类别串；消息仅含 category 与被拒 URL 本身。"""

    def __init__(self, category: str, url: str) -> None:
        self.category = category
        self.url = url
        super().__init__(f"network target forbidden ({category}): {url}")


class ResponseTooLarge(ValueError):
    """HTTP response body exceeded the configured byte bound."""


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None)
    return [info[4][0] for info in infos]


def _normalize_host(host: str) -> str:
    """Lowercase and strip at most one trailing FQDN dot."""
    lowered = host.lower()
    if lowered.endswith(".") and not lowered.endswith(".."):
        return lowered[:-1]
    return lowered


def _inet_aton_part(part: str) -> int:
    """POSIX inet_aton 单段：0x 十六进制 / 0 前导八进制 / 十进制（禁符号/下划线）。"""
    if not part or not part.isascii():
        raise ValueError("invalid inet_aton part")
    p = part.lower()
    if p.startswith("0x"):
        digits = p[2:]
        if not digits or not all(ch in _HEX_DIGITS for ch in digits):
            raise ValueError("invalid hex inet_aton part")
        return int(digits, 16)
    if not part.isdigit():
        raise ValueError("invalid decimal inet_aton part")
    if len(part) > 1 and part.startswith("0"):
        if not all(ch in _OCT_DIGITS for ch in part):
            raise ValueError("invalid octal inet_aton part")
        return int(part, 8)
    return int(part, 10)


def _inet_aton_value(host: str) -> int | None:
    """host 按 inet_aton 语义解析为 32 位值；不合法返回 None。

    覆盖 ipaddress 不认但 OS 解析器接受的 IPv4 变体：十进制整数
    （2130706433）、十六进制（0x7f000001 / 0x7f.0.0.1）、八进制
    （0177.0.0.1）、短式（127.1 → 127.0.0.1）。少于 4 段时末段按
    剩余位宽解释（a.b → a.0.0.b 的 24 位形态，依此类推）。
    """
    parts = host.split(".")
    if len(parts) > 4 or not all(parts):
        return None
    try:
        nums = [_inet_aton_part(p) for p in parts]
    except ValueError:
        return None
    if any(n > 0xFF for n in nums[:-1]):
        return None
    tail = nums[-1]
    tail_bits = 8 * (5 - len(parts))  # 4 段→8 位 … 1 段→32 位（末段占剩余位宽）
    if tail >= 1 << tail_bits:
        return None
    head = 0
    for n in nums[:-1]:
        head = (head << 8) | n
    return (head << tail_bits) | tail


def _literal_ip(
    host: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """host → IP 地址对象（含变体形态与单尾点）；非 IP 字面量返回 None。

    变体形态必须在此判定为字面量而非落到 DNS 通道——否则注入式
    resolver 与真实 HTTP 客户端的解析可能分歧（T05 审查观察项：
    guard 放行而客户端连进回环的绕过面）。
    """
    norm = _normalize_host(host)
    if not norm:
        return None
    try:
        return ipaddress.ip_address(norm)
    except ValueError:
        pass
    value = _inet_aton_value(norm)
    if value is None:
        return None
    try:
        return ipaddress.IPv4Address(value)
    except ValueError:
        return None


def _ip_forbidden(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped
        if mapped is not None:  # ::ffff:a.b.c.d 按 IPv4 规则判
            ip = mapped
    if isinstance(ip, ipaddress.IPv6Address):
        return any(ip in net for net in _FORBIDDEN_IPV6)
    return any(ip in net for net in _FORBIDDEN_IPV4)


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """严格全球可路由公网地址判定（拒绝 CGNAT、多播、保留、文档、6to4、Teredo、NAT64 等）。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not _ip_forbidden(ip)
        and ip.is_global
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_unspecified
    )


def _is_loopback_host(host: str) -> bool:
    """Return True iff ``host`` is strictly loopback (localhost / *.localhost / loopback IP)."""
    norm = _normalize_host(host)
    if not norm:
        return False
    if norm == "localhost" or norm.endswith(".localhost"):
        return True
    ip = _literal_ip(norm)
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _is_ip_literal(host: str) -> bool:
    return _literal_ip(host) is not None


def _effective_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def literal_is_internal(host: str) -> bool:
    """无 DNS 的内网/非公网判定：IP 字面量（含变体与尾点）/ localhost 等价名。"""
    norm = _normalize_host(host)
    ip = _literal_ip(norm)
    if ip is not None:
        return not _ip_is_public(ip)
    return norm == "localhost" or norm.endswith(".localhost")


class NetworkGuard:
    """所有出站请求前的强制检查点：check_url(url, purpose)，放行返回 None。"""

    def __init__(
        self,
        policy: Policy,
        resolver: Callable[[str], Sequence[str]] | None = None,
    ) -> None:
        self.policy = policy
        self._resolver: Callable[[str], Sequence[str]] = (
            resolver if resolver is not None else _default_resolver
        )

    def check_url(self, url: str, purpose: str) -> None:
        if purpose not in VALID_PURPOSES:
            raise ValueError(
                f"unknown purpose {purpose!r}; expected one of {sorted(VALID_PURPOSES)}"
            )
        try:
            parts = urlsplit(url)
        except ValueError:
            # 畸形 URL（如坏括号 IPv6 ``http://[::ffff:0x7f000001]/`` 会让
            # urlsplit 自身抛 ValueError）——统一落 invalid_target 脱敏
            # 类别，不让裸 ValueError 逃逸闸门（T12 审查 LOW）
            raise NetworkForbidden("invalid_target", url) from None
        if parts.scheme not in ("http", "https"):
            raise NetworkForbidden("scheme_forbidden", url)
        host = parts.hostname
        if not host or host.endswith(".."):
            raise NetworkForbidden("invalid_target", url)
        if purpose == LOCAL_MODEL:
            try:
                port = parts.port
            except ValueError:
                raise NetworkForbidden("invalid_target", url) from None
            if self._allowlisted(host, port, parts.scheme):
                return  # 回环白名单精确 host:port 命中：local_model 唯一放行口
            # 白名单未命中即拒；类别用无 DNS 的字面量判定，local_model 不触发解析
            if literal_is_internal(host):
                raise NetworkForbidden("internal_target", url)
            raise NetworkForbidden("not_allowlisted", url)
        # fetch_external：只许公网；白名单端点（回环）与非公网地址同样拒绝
        if self._host_is_internal(host):
            raise NetworkForbidden("internal_target", url)

    def resolve_public_ips(self, host: str, url: str) -> list[str]:
        """解析并校验全部目标 IP 均为公网，返回去重保序列表（用于连接绑定）。"""
        norm = _normalize_host(host)
        if not norm or host.endswith(".."):
            raise NetworkForbidden("invalid_target", url)
        ip = _literal_ip(norm)
        if ip is not None:
            if not _ip_is_public(ip):
                raise NetworkForbidden("internal_target", url)
            return [str(ip)]
        if literal_is_internal(norm):
            raise NetworkForbidden("internal_target", url)
        addrs = list(self._resolver(norm))
        if not addrs:
            raise NetworkForbidden("internal_target", url)
        seen: set[str] = set()
        result: list[str] = []
        for addr in addrs:
            try:
                parsed = ipaddress.ip_address(addr)
            except ValueError:
                raise NetworkForbidden("internal_target", url) from None
            if not _ip_is_public(parsed):
                raise NetworkForbidden("internal_target", url)
            normalized = str(parsed)
            if normalized not in seen:
                seen.add(normalized)
                result.append(normalized)
        return result

    def _allowlisted(self, host: str, port: int | None, scheme: str) -> bool:
        norm_host = _normalize_host(host)
        if not _is_loopback_host(norm_host):
            return False
        want = (norm_host, _effective_port(scheme, port))
        for entry in self.policy.network.local_service_allowlist:
            try:
                entry_parts = urlsplit(entry)
                entry_port_raw = entry_parts.port
            except ValueError:
                continue
            if entry_parts.scheme not in ("http", "https"):
                continue
            if entry_parts.username is not None or entry_parts.password is not None:
                continue
            entry_host = entry_parts.hostname
            if not entry_host:
                continue
            norm_entry_host = _normalize_host(entry_host)
            if not _is_loopback_host(norm_entry_host):
                continue
            entry_port = _effective_port(entry_parts.scheme, entry_port_raw)
            if (norm_entry_host, entry_port) == want:
                return True
        return False

    def _host_is_internal(self, host: str) -> bool:
        norm = _normalize_host(host)
        ip = _literal_ip(norm)
        if ip is not None:
            return not _ip_is_public(ip)  # 字面量（含变体与尾点）：直接判定，不走 DNS
        if literal_is_internal(norm):  # localhost 等价名
            return True
        addrs = list(self._resolver(norm))
        if not addrs:
            return True
        for addr in addrs:
            try:
                ip = ipaddress.ip_address(addr)
            except ValueError:
                return True  # 解析产物不是 IP：fail-closed，按内网拒绝
            if not _ip_is_public(ip):
                return True
        return False


#: Short-TTL verified public-IP pin cache duration inside _PinnedHttpBackend (seconds).
DNS_PIN_CACHE_TTL_S = 15.0
_DNS_PIN_CACHE_MAX_ENTRIES = 256


class _PinnedHttpBackend(httpcore.SyncBackend):
    """Connect strictly to guard-validated public IP literals (DNS-rebinding safe)."""

    def __init__(
        self,
        guard: NetworkGuard,
        *,
        deadline: float | None = None,
        host_check: Callable[[str, int], None] | None = None,
        dns_cache_ttl: float = DNS_PIN_CACHE_TTL_S,
    ) -> None:
        self._guard = guard
        self._deadline = deadline
        self._host_check = host_check
        self._dns_cache_ttl = min(max(0.0, float(dns_cache_ttl)), DNS_PIN_CACHE_TTL_S)
        self._dns_lock = threading.Lock()
        self._dns_cache: dict[str, tuple[tuple[str, ...], float]] = {}

    def _remaining_timeout(self, timeout: float | None) -> float | None:
        if self._deadline is None:
            return timeout
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise httpcore.ConnectTimeout("total budget exceeded")
        return min(timeout, remaining) if timeout is not None else remaining

    def _resolve_pinned_ips(self, raw_host: str, url: str) -> list[str]:
        cache_key = _normalize_host(raw_host)
        now = time.monotonic()
        if self._dns_cache_ttl > 0:
            with self._dns_lock:
                entry = self._dns_cache.get(cache_key)
                if entry is not None:
                    cached_ips, expires_at = entry
                    if now < expires_at:
                        return list(cached_ips)
                    self._dns_cache.pop(cache_key, None)
        try:
            ips = self._guard.resolve_public_ips(raw_host, url)
        except BaseException:
            if self._dns_cache_ttl > 0:
                with self._dns_lock:
                    self._dns_cache.pop(cache_key, None)
            raise
        if self._dns_cache_ttl > 0 and ips:
            with self._dns_lock:
                if len(self._dns_cache) >= _DNS_PIN_CACHE_MAX_ENTRIES:
                    expired = [k for k, (_v, exp) in self._dns_cache.items() if now >= exp]
                    for k in expired:
                        self._dns_cache.pop(k, None)
                    if len(self._dns_cache) >= _DNS_PIN_CACHE_MAX_ENTRIES:
                        self._dns_cache.pop(next(iter(self._dns_cache)), None)
                self._dns_cache[cache_key] = (tuple(ips), now + self._dns_cache_ttl)
        return ips

    def _invalidate_dns(self, raw_host: str) -> None:
        if self._dns_cache_ttl > 0:
            with self._dns_lock:
                self._dns_cache.pop(_normalize_host(raw_host), None)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.NetworkStream:
        raw_host = host.strip("[]")
        url_host = f"[{raw_host}]" if ":" in raw_host else raw_host
        scheme = "https" if port == 443 else "http"
        if self._host_check is not None:
            self._host_check(raw_host, port)
        self._remaining_timeout(timeout)
        ips = self._resolve_pinned_ips(raw_host, f"{scheme}://{url_host}")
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
        self._invalidate_dns(raw_host)
        if last_error is not None:
            raise last_error
        raise NetworkForbidden("internal_target", f"{scheme}://{url_host}")

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options=None,
    ) -> httpcore.NetworkStream:
        if self._host_check is not None:
            raise NetworkForbidden("disallowed_media_host", "unix://")
        raise NetworkForbidden("internal_target", "unix://")


class PinnedHttpTransport(httpx.HTTPTransport):
    """HTTP/HTTPS transport with DNS-rebinding protection and preserved TLS SNI."""

    def __init__(
        self,
        guard: NetworkGuard,
        *,
        verify: bool | str = True,
        deadline: float | None = None,
        max_connections: int = 8,
        max_keepalive_connections: int = 8,
        host_check: Callable[[str, int], None] | None = None,
        dns_cache_ttl: float = DNS_PIN_CACHE_TTL_S,
    ) -> None:
        super().__init__(
            verify=verify,
            trust_env=False,
            limits=httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=max_keepalive_connections,
            ),
        )
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=verify, trust_env=False),
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            http1=True,
            http2=False,
            retries=0,
            network_backend=_PinnedHttpBackend(
                guard, deadline=deadline, host_check=host_check, dns_cache_ttl=dns_cache_ttl
            ),
        )


def make_pinned_client(
    guard: NetworkGuard,
    *,
    timeout: float = 30.0,
    headers: Mapping[str, str] | None = None,
    follow_redirects: bool = False,
    verify: bool | str = True,
    deadline: float | None = None,
    max_connections: int = 8,
    max_keepalive_connections: int = 8,
    host_check: Callable[[str, int], None] | None = None,
) -> httpx.Client:
    """Build an ``httpx.Client`` pinned to guard-verified public IPs with ``trust_env=False``."""

    def _guard_hook(request: httpx.Request) -> None:
        guard.check_url(str(request.url), FETCH_EXTERNAL)

    return httpx.Client(
        transport=PinnedHttpTransport(
            guard,
            verify=verify,
            deadline=deadline,
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            host_check=host_check,
        ),
        timeout=timeout,
        headers=dict(headers) if headers is not None else None,
        follow_redirects=follow_redirects,
        trust_env=False,
        event_hooks={"request": [_guard_hook]},
    )


def read_bounded_bytes(
    resp: httpx.Response,
    max_bytes: int,
    *,
    label: str = "response",
) -> bytes:
    """Read at most ``max_bytes`` from ``resp``, raising ``ResponseTooLarge`` on overflow."""
    if max_bytes < 0:
        raise ValueError(f"{label} max_bytes must be non-negative")
    declared = resp.headers.get("content-length")
    if declared:
        try:
            declared_len = int(declared.split(",")[0].strip())
        except ValueError:
            declared_len = None
        if declared_len is not None and declared_len > max_bytes:
            raise ResponseTooLarge(f"{label} exceeds {max_bytes} bytes")
    buf = bytearray()
    for chunk in resp.iter_bytes():
        if len(buf) + len(chunk) > max_bytes:
            raise ResponseTooLarge(f"{label} exceeds {max_bytes} bytes")
        buf.extend(chunk)
    return bytes(buf)


__all__ = [
    "DNS_PIN_CACHE_TTL_S",
    "FETCH_EXTERNAL",
    "LOCAL_MODEL",
    "VALID_PURPOSES",
    "NetworkForbidden",
    "NetworkGuard",
    "PinnedHttpTransport",
    "ResponseTooLarge",
    "literal_is_internal",
    "make_pinned_client",
    "read_bounded_bytes",
]
