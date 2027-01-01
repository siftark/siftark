"""网络目标闸门（铁律 5）：外部抓取只许公网；本地模型只许白名单端点。

内网/回环/云元数据禁止清单（无条件生效——铁律 5 是绝对约束，
policy.network.forbid_internal_targets 即便为 False 也不放宽）：
localhost 及 *.localhost、127/8、0.0.0.0/8、10/8、172.16/12、
192.168/16、169.254/16（含 169.254.169.254）、::1、::、fc00::/7、
fe80::/10，以及解析后命中上述网段的域名（含 IPv4-mapped IPv6）。

DNS 解析器可注入（resolver 参数），默认 socket.getaddrinfo；解析失败
异常原样上抛（属运营错误，不是政策决定）。
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Sequence
from urllib.parse import urlsplit

from siftark.policy.engine import Policy

FETCH_EXTERNAL = "fetch_external"
LOCAL_MODEL = "local_model"
VALID_PURPOSES = frozenset({FETCH_EXTERNAL, LOCAL_MODEL})

_FORBIDDEN_IPV4 = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
    )
)
_FORBIDDEN_IPV6 = tuple(
    ipaddress.ip_network(net) for net in ("::/128", "::1/128", "fc00::/7", "fe80::/10")
)


class NetworkForbidden(Exception):
    """网络目标被拒。category 为脱敏类别串；消息仅含 category 与被拒 URL 本身。"""

    def __init__(self, category: str, url: str) -> None:
        self.category = category
        self.url = url
        super().__init__(f"network target forbidden ({category}): {url}")


def _default_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None)
    return [info[4][0] for info in infos]


def _inet_aton_part(part: str) -> int:
    """POSIX inet_aton 单段：0x 十六进制 / 0 前导八进制 / 十进制。"""
    p = part.lower()
    if p.startswith("0x"):
        return int(p[2:], 16)
    if len(p) > 1 and p.startswith("0"):
        return int(p, 8)
    return int(p, 10)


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
    """host → IP 地址对象（含变体形态）；非 IP 字面量返回 None。

    变体形态必须在此判定为字面量而非落到 DNS 通道——否则注入式
    resolver 与真实 HTTP 客户端的解析可能分歧（T05 审查观察项：
    guard 放行而客户端连进回环的绕过面）。
    """
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    value = _inet_aton_value(host)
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
    """严格全球可路由公网地址判定（拒绝 CGNAT 100.64/10、保留段、文档网段等）。"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not _ip_forbidden(ip) and ip.is_global and not ip.is_multicast


def _is_ip_literal(host: str) -> bool:
    return _literal_ip(host) is not None


def _effective_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def literal_is_internal(host: str) -> bool:
    """无 DNS 的内网判定：IP 字面量（含变体形态）/ localhost 等价名。"""
    ip = _literal_ip(host)
    if ip is not None:
        return _ip_forbidden(ip)
    name = host.lower()
    return name == "localhost" or name.endswith(".localhost")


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
        if not host:
            raise NetworkForbidden("invalid_target", url)
        if purpose == LOCAL_MODEL:
            try:
                port = parts.port
            except ValueError:
                raise NetworkForbidden("invalid_target", url) from None
            if self._allowlisted(host, port, parts.scheme):
                return  # 白名单精确 host:port 命中：local_model 唯一放行口
            # 白名单未命中即拒；类别用无 DNS 的字面量判定，local_model 不触发解析
            if literal_is_internal(host):
                raise NetworkForbidden("internal_target", url)
            raise NetworkForbidden("not_allowlisted", url)
        # fetch_external：只许公网；白名单端点（回环）同样拒绝
        if self._host_is_internal(host):
            raise NetworkForbidden("internal_target", url)

    def resolve_public_ips(self, host: str, url: str) -> list[str]:
        """解析并校验全部目标 IP 均为公网，返回去重保序列表（用于连接绑定）。"""
        ip = _literal_ip(host)
        if ip is not None:
            if not _ip_is_public(ip):
                raise NetworkForbidden("internal_target", url)
            return [str(ip)]
        if literal_is_internal(host):
            raise NetworkForbidden("internal_target", url)
        addrs = list(self._resolver(host.lower()))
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
        want = (host, _effective_port(scheme, port))
        for entry in self.policy.network.local_service_allowlist:
            entry_parts = urlsplit(entry)
            if entry_parts.scheme not in ("http", "https"):
                continue
            entry_host = entry_parts.hostname
            if not entry_host:
                continue
            entry_port = _effective_port(entry_parts.scheme, entry_parts.port)
            if (entry_host, entry_port) == want:
                return True
        return False

    def _host_is_internal(self, host: str) -> bool:
        ip = _literal_ip(host)
        if ip is not None:
            return _ip_forbidden(ip)  # 字面量（含变体）：直接判定，不走 DNS
        if literal_is_internal(host):  # localhost 等价名
            return True
        for addr in self._resolver(host.lower()):
            try:
                ip = ipaddress.ip_address(addr)
            except ValueError:
                return True  # 解析产物不是 IP：fail-closed，按内网拒绝
            if _ip_forbidden(ip):
                return True
        return False
