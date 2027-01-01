"""真实短链展开器（P04 出口门禁补充）：httpx HEAD 逐跳跟进重定向。

identity.parse 是纯解析（零网络）；短链域（b23.tv / v.douyin.com / xhslink.com）的
展开由本模块的真实 httpx 展开器完成。P04 语义：短链提交与原链提交
解析出**同一平台身份**（dedup 三元组一致 → 幂等命中同一资源），
submitted_url 仍存档短链原串（identity.parse 的 UrlIdentity 语义）。

纪律落地（与 :mod:`siftark.adapters.web.fetch` 同口径）：

- 逐跳闸门：每一跳请求发出前 ``guard.check_url(url, "fetch_external")``；
  另复用 fetch.py 的 ``_redirect_guard_hook`` 挂到 httpx request 事件
  （双保险——公网入口 302 跳内网/回环即 NetworkForbidden，铁律 5）。
  闸门拒绝**不折算**成 ShortLinkExpandError：政策拒绝让
  NetworkForbidden 原样透传，由 capture_url 落 unavailable/policy_refused
  （与 web 管道既有处理一致）；
- 手动逐跳：``follow_redirects=False``，每跳读 Location 自行跟进
  （相对 Location 按 RFC 3986 join），单次展开上限 MAX_EXPAND_HOPS 跳；
  响应不再重定向（任意非 3xx，含 2xx/4xx/5xx）即「末跳」——返回当前
  URL（末跳响应状态与展开无关：展开只关心链路指向，不读体不判内容）；
- HEAD 优先（不取响应体）；405（HEAD 不被支持）→ GET stream 回退，
  只读状态码与 Location 头，不读体；回退 GET 也失败 →
  ``head_unsupported_get_failed``；
- 错误脱敏：超时/传输异常/断链一律折算进封闭类别集合
  SHORT_LINK_EXPAND_CATEGORIES，消息绝不携带响应体或原始异常文本。
"""

from __future__ import annotations

import httpx

from siftark.adapters.web.fetch import USER_AGENT, _redirect_guard_hook
from siftark.identity.parsers import IdentityError, _strip_xsec_params
from siftark.policy.network import FETCH_EXTERNAL, NetworkGuard, make_pinned_client

__all__ = [
    "MAX_EXPAND_HOPS",
    "SHORT_LINK_EXPAND_CATEGORIES",
    "HttpShortLinkExpander",
    "ShortLinkExpandError",
]

#: 单次展开（一次 expander 调用）的逐跳上限；跳满仍在重定向即断链路异常。
#: identity.parse 另有自身的展开次数上限（短链域连续 5 次仍未离开），
#: 两层上限独立生效。
MAX_EXPAND_HOPS = 5

#: 脱敏失败类别全集（§3.5 last_error 语义；不含响应体/原始异常文本）。
#: - network_error：连接拒绝 / DNS / 3xx 无 Location / Location 不可解析；
#: - timeout：HEAD（或其 GET 回退前的 HEAD 阶段）超时；
#: - too_many_hops：跳满 MAX_EXPAND_HOPS 仍在重定向；
#: - head_unsupported_get_failed：HEAD 405 且 GET stream 回退也失败。
SHORT_LINK_EXPAND_CATEGORIES: frozenset[str] = frozenset(
    {"network_error", "timeout", "too_many_hops", "head_unsupported_get_failed"}
)


class ShortLinkExpandError(IdentityError):
    """短链展开失败（脱敏类别）。``category`` ∈ SHORT_LINK_EXPAND_CATEGORIES。

    是 :class:`~siftark.identity.IdentityError` 的子类：抖音管道按
    存档 submitted_url 重解析身份时的 ``except IdentityError`` 兜底因此
    也能接住瞬时展开失败（回退 resource 行既有身份，不猜）。
    """

    def __init__(self, category: str) -> None:
        if category not in SHORT_LINK_EXPAND_CATEGORIES:
            raise ValueError(
                f"unknown short link expand error category {category!r}; "
                f"expected one of {sorted(SHORT_LINK_EXPAND_CATEGORIES)}"
            )
        self.category = category
        super().__init__(f"short link expansion failed ({category})")


class HttpShortLinkExpander:
    """identity.parse 注入用短链展开器：``Callable[[str], str]``。

    :param guard: 网络闸门（逐跳 ``check_url(url, "fetch_external")``；
        被拒时 NetworkForbidden 原样透传，不折算成 ShortLinkExpandError）
    :param transport: httpx transport 注入（测试 MockTransport；生产 None）
    :param timeout_s: 单请求超时秒数

    每次 ``__call__`` 独立开短生命周期 httpx Client（HEAD 逐跳，不follow），
    返回展开链路的末跳 URL。展开是纯 URL 解析动作：不读任何响应体、
    不判断页面内容。
    """

    def __init__(
        self,
        guard: NetworkGuard,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self.guard = guard
        self.transport = transport
        self.timeout_s = timeout_s

    def __call__(self, short_url: str) -> str:
        """展开一个短链 → 末跳 URL（任意非 3xx 响应即视为末跳）。

        :raises siftark.policy.NetworkForbidden: 任一跳（含首跳）被
            网络闸门拒绝（透传，不脱敏折算）
        :raises ShortLinkExpandError: 超时 / 传输失败 / 断链 / 超跳数上限
        """
        current = short_url
        if self.transport is not None:
            client_ctx = httpx.Client(
                transport=self.transport,
                follow_redirects=False,
                timeout=self.timeout_s,
                trust_env=False,
                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
                event_hooks={"request": [_redirect_guard_hook(self.guard)]},
            )
        else:
            client_ctx = make_pinned_client(
                self.guard,
                timeout=self.timeout_s,
                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
                follow_redirects=False,
            )
        with client_ctx as client:
            for _ in range(MAX_EXPAND_HOPS):
                # 逐跳闸门（显式前置；事件钩子同检查为双保险）
                self.guard.check_url(current, FETCH_EXTERNAL)
                status, location = self._probe(client, current)
                if not 300 <= status < 400:
                    return _strip_xsec_params(current)  # 末跳：剥离 xsec_token 后返回
                if not location:
                    raise ShortLinkExpandError("network_error")  # 3xx 无 Location：断链
                try:
                    current = str(httpx.URL(current).join(location))
                except httpx.InvalidURL:
                    raise ShortLinkExpandError("network_error") from None
        raise ShortLinkExpandError("too_many_hops")

    @staticmethod
    def _probe(client: httpx.Client, url: str) -> tuple[int, str | None]:
        """探测一跳：(状态码, Location)。HEAD 405 → GET stream 回退（不读体）。"""
        try:
            response = client.head(url)
        except httpx.TimeoutException:
            raise ShortLinkExpandError("timeout") from None
        except (httpx.HTTPError, httpx.InvalidURL):  # InvalidURL 不在 HTTPError 下
            raise ShortLinkExpandError("network_error") from None
        if response.status_code != 405:
            return response.status_code, response.headers.get("location")
        try:
            with client.stream("GET", url) as get_response:
                return get_response.status_code, get_response.headers.get("location")
        except httpx.HTTPError:
            raise ShortLinkExpandError("head_unsupported_get_failed") from None
