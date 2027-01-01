"""手动链接检查（任务卡 R02-T18）：HEAD/GET-headers 探测 + link_checks 落行。

**健康检查不是 capture**（契约 §1.1）：只写 ``link_checks`` 追加行，
绝不写 captures/artifacts/documents，不下载、不摘要、不转写；有正文
版本变化时只有显式重新抓取（refetch）才生成新 capture。旧收藏内容
不因检查失败消失——本模块对既有行零触碰。

纪律（与 :mod:`siftark.service.shortlink` 同口径）：

- **网络闸门**：每一跳（含首跳与每个重定向目标）请求发出前
  ``NetworkGuard.check_url(url, "fetch_external")``——公网 302 跳内网/
  回环即 :class:`~siftark.policy.NetworkForbidden` → 如实落
  ``policy_refused`` 类别（铁律 5；另挂 httpx request 事件钩子双保险）。
- **不消费 body**：HEAD 优先；HEAD 405/501 → GET stream 回退，只读
  状态码与 headers 即关（应用层 body 迭代为零；任务卡上限「至多 1 字节」
  在 0 字节收口，与 R02-T02 fetch 层同口径）——**文件直链（PDF 等）的
  检查绝不下载文件本体**。方法记录 ``head|get_headers``。
- **状态类别互斥且如实**（不混为一个「失效」）：

  - ``ok`` — 2xx（note 如实注明 HEAD 200 ≠ 有可用正文）；
  - ``login_or_blocked`` — 401/403（分开记录 status_code；note 注明
    403 可能是登录墙也可能被风控，不能断定）；
  - ``rate_limited`` — 429（临时失败，与失效不同）；
  - ``not_found`` — 404/410；
  - ``client_error`` — 其余 4xx（如实兜底类别，不冒充 ok）；
  - ``server_error`` — 5xx（临时故障）；
  - ``redirect`` — 终点仍 3xx 但无 Location 可跟进；
  - ``redirect_loop`` — 跟满 MAX_REDIRECT_HOPS 跳仍在重定向；
  - ``network_error`` — 连接失败/超时/传输异常（如实，绝不包装成 ok）；
  - ``policy_refused`` — 网络闸门拒绝（脱敏类别入 note）。

  （v4 迁移 docstring 里的旧枚举是 T01 契约草案；列是自由 TEXT，
  本模块按任务卡主控裁定的上述封闭集写入，UI 同步消费。）
- **冷却**：同资源最近一行 ``checked_at`` 在 COOLDOWN_SECONDS 内再次
  检查 → 返回 ``cooldown``（不发请求、不写行；cooldown_remaining 秒）。
  不增加后台定时检查——检查永远是用户显式动作。
- **脱敏**：note 只含状态/方法/公开 URL 摘要，截断 NOTE_MAX_CHARS；
  零凭证值（铁律 3；检查请求不带任何平台 cookie）。
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx

from siftark.adapters.web.fetch import USER_AGENT, _redirect_guard_hook
from siftark.catalog import connect as catalog_connect
from siftark.jobs.ulid import new_ulid
from siftark.policy.network import (
    FETCH_EXTERNAL,
    NetworkForbidden,
    NetworkGuard,
    make_pinned_client,
)

if TYPE_CHECKING:  # 仅类型标注；运行期不 import orchestrator（避免重链）
    from siftark.service.orchestrator import ClipService

__all__ = [
    "COOLDOWN_SECONDS",
    "MAX_REDIRECT_HOPS",
    "NOTE_MAX_CHARS",
    "STATUS_CLASSES",
    "CheckResult",
    "NoRegisteredUrl",
    "UnknownResource",
    "check_link",
    "latest_check",
]

#: 同资源重复检查的冷却窗口（秒）：窗口内重复点击不发请求（幂等去抖）
COOLDOWN_SECONDS = 60

#: 重定向跟进上限；跳满仍在 3xx → redirect_loop（不无限跟）
MAX_REDIRECT_HOPS = 5

#: note 截断上限（跳转链等长文本脱敏截断；final_url 单列另存）
NOTE_MAX_CHARS = 300

#: 写入 link_checks.status_class 的封闭集（cooldown 只出现在返回值，不落行）
STATUS_CLASSES: frozenset[str] = frozenset(
    {
        "ok",
        "login_or_blocked",
        "rate_limited",
        "not_found",
        "client_error",
        "server_error",
        "redirect",
        "redirect_loop",
        "network_error",
        "policy_refused",
    }
)

#: 单请求超时（秒；检查是轻探测，不给长等待）
_TIMEOUT_S = 15.0


class UnknownResource(LookupError):
    """resource_id 在 catalog 中不存在（与 service 层同名异常语义一致）。"""


class NoRegisteredUrl(ValueError):
    """资源存在但没有任何可检查的已登记 http(s) URL（如无来源链的纯导入件）。"""


@dataclass(frozen=True)
class CheckResult:
    """一次 check_link 的结果（cooldown 时 status_class="cooldown"，
    不写库；其余字段为本次探测的如实快照）。"""

    resource_id: str
    status_class: str
    status_code: int | None = None
    final_url: str | None = None
    note: str | None = None
    method: str | None = None
    checked_at: str | None = None
    cooldown_remaining: int = 0


def _utc_now_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(raw: str) -> datetime | None:
    """link_checks.checked_at → aware datetime；脏数据按 None（不拦检查）。"""
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _registered_url(conn: sqlite3.Connection, resource_id: str) -> str:
    """资源行 + 最新 capture 的检查目标 URL（resolved 优先，submitted 兜底）。

    :raises UnknownResource: 资源无行。
    :raises NoRegisteredUrl: 无任何已登记 URL。
    """
    res = conn.execute(
        "SELECT platform FROM resources WHERE resource_id = ?", (resource_id,)
    ).fetchone()
    if res is None:
        raise UnknownResource(resource_id)
    capture = conn.execute(
        "SELECT resolved_page_url, submitted_url FROM captures "
        "WHERE resource_id = ? ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
        (resource_id,),
    ).fetchone()
    if capture is not None:
        for value in (capture["resolved_page_url"], capture["submitted_url"]):
            if value:
                return value
    raise NoRegisteredUrl(f"资源 {resource_id} 无可检查的已登记 URL（平台 {res['platform']}）")


def latest_check(conn: sqlite3.Connection, resource_id: str) -> sqlite3.Row | None:
    """该资源最近一次 link_checks 行（展示层「最近检查时间」取此行；无行=None）。"""
    return conn.execute(
        "SELECT check_id, checked_at, method, status_class, final_url, note "
        "FROM link_checks WHERE resource_id = ? ORDER BY checked_at DESC, check_id DESC LIMIT 1",
        (resource_id,),
    ).fetchone()


def _truncate(text: str) -> str:
    return text if len(text) <= NOTE_MAX_CHARS else text[: NOTE_MAX_CHARS - 1] + "…"


def _classify_status(status: int) -> tuple[str, str]:
    """HTTP 状态码 → (status_class, 脱敏 note)。类别互斥；403 不假装能断定原因。"""
    if 200 <= status < 300:
        return "ok", "探测可达（2xx ≠ 有可用正文；正文以 capture 为准）"
    if status in (401, 403):
        return (
            "login_or_blocked",
            f"{status} 可能是登录墙或风控拦截，不能断定；凭证可用性见「登录与凭证」",
        )
    if status == 429:
        return "rate_limited", "429 限流（临时失败，稍后可再检查）"
    if status in (404, 410):
        return "not_found", f"{status} 目标不存在或已删除"
    if 500 <= status < 600:
        return "server_error", f"{status} 服务端临时故障（不等于链接失效）"
    if 300 <= status < 400:
        return "redirect", "3xx 无 Location 可跟进（链路断）"
    return "client_error", f"{status} 客户端类错误（如实记录，不归类为可用）"


@dataclass(frozen=True)
class _HopResult:
    """一跳探测的结果（HEAD 或 GET-headers 回退后）。"""

    status: int
    location: str | None
    method: str  # "head" | "get_headers"


def _probe_hop(client: httpx.Client, url: str) -> _HopResult:
    """探测一跳：HEAD → 405/501 时 GET stream 只取 headers 即关（零 body 迭代）。

    :raises httpx.HTTPError: 网络/传输异常（由调用方归类 network_error）。
    """
    response = client.head(url)
    if response.status_code not in (405, 501):
        return _HopResult(response.status_code, response.headers.get("location"), "head")
    with client.stream("GET", url) as get_response:
        # 只取状态与 headers 即关（任务卡允许「至多 1 字节」，实现在 0 字节
        # 收口——与 R02-T02 fetch 层同口径：应用层 body 迭代为零，文件直链
        # 检查绝不下载文件本体）
        return _HopResult(
            get_response.status_code,
            get_response.headers.get("location"),
            "get_headers",
        )


def _probe(
    service: ClipService, url: str
) -> tuple[str, int | None, str | None, str, str | None]:
    """完整探测（逐跳闸门 + 至多 MAX_REDIRECT_HOPS 跳重定向跟进）。

    返回 (status_class, status_code, final_url, method, note)。
    """
    guard = NetworkGuard(service.policy)
    current = url
    chain: list[str] = []
    terminal_method = "head"
    if service.transport is not None:
        client_ctx = httpx.Client(
            transport=service.transport,
            follow_redirects=False,
            timeout=_TIMEOUT_S,
            trust_env=False,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
            event_hooks={"request": [_redirect_guard_hook(guard)]},
        )
    else:
        client_ctx = make_pinned_client(
            guard,
            timeout=_TIMEOUT_S,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
            follow_redirects=False,
        )
    with client_ctx as client:
        for _hop in range(MAX_REDIRECT_HOPS + 1):
            try:
                # 逐跳显式闸门（事件钩子同检查为双保险；拒绝即 policy_refused）
                guard.check_url(current, FETCH_EXTERNAL)
            except NetworkForbidden as exc:
                note = f"网络闸门拒绝（{exc.category}）：{current}"
                return "policy_refused", None, None, terminal_method, _truncate(note)
            try:
                hop = _probe_hop(client, current)
            except httpx.TimeoutException:
                return (
                    "network_error",
                    None,
                    None,
                    terminal_method,
                    "请求超时（临时失败，不等于链接失效）",
                )
            except (httpx.HTTPError, httpx.InvalidURL):
                return (
                    "network_error",
                    None,
                    None,
                    terminal_method,
                    "连接失败/传输异常（临时失败，不等于链接失效）",
                )
            terminal_method = hop.method
            if not 300 <= hop.status < 400:
                # 终点：按终点状态归类；note 首段=方法+状态码（展示层状态行用）
                status_class, base_note = _classify_status(hop.status)
                method_lead = "HEAD" if terminal_method == "head" else "GET"
                parts = [f"{method_lead} {hop.status}", base_note]
                if chain:
                    parts.append("跳转：" + " → ".join(chain + [current]))
                return status_class, hop.status, current, terminal_method, _truncate(
                    "；".join(parts)
                )
            if not hop.location:
                return (
                    "redirect",
                    hop.status,
                    current,
                    terminal_method,
                    _truncate(f"3xx 无 Location 可跟进（status={hop.status}）"),
                )
            try:
                current = str(httpx.URL(current).join(hop.location))
            except httpx.InvalidURL:
                return (
                    "network_error",
                    hop.status,
                    current,
                    terminal_method,
                    _truncate("Location 头不可解析（链路断）"),
                )
            chain.append(hop.location)
    return (
        "redirect_loop",
        None,
        current,
        terminal_method,
        _truncate(
            "重定向超过 "
            f"{MAX_REDIRECT_HOPS} 跳仍未终止（疑似循环）："
            + " → ".join(chain[-3:])
        ),
    )


def check_link(
    service: ClipService,
    resource_id: str,
    *,
    now: Callable[[], datetime] | None = None,
) -> CheckResult:
    """对一个资源做一次手动链接检查（写 link_checks 一行；零其他写入）。

    :param service: 持 policy/transport 的服务（transport=None 直连；
        测试注入 MockTransport）。
    :param now: 时钟注入（测试；默认真实 UTC）。
    :raises UnknownResource: 资源不存在。
    :raises NoRegisteredUrl: 资源无可检查的已登记 URL。
    """
    clock = now or (lambda: datetime.now(UTC))
    moment = clock()
    conn = catalog_connect(service.cfg.catalog_path)
    try:
        url = _registered_url(conn, resource_id)
        last = latest_check(conn, resource_id)
        if last is not None:
            checked_at = _parse_ts(last["checked_at"])
            if checked_at is not None:
                deadline = checked_at + timedelta(seconds=COOLDOWN_SECONDS)
                remaining = (deadline - moment).total_seconds()
                if remaining > 0:
                    # 冷却：不发请求、不写行（检查动作幂等去抖）
                    return CheckResult(
                        resource_id=resource_id,
                        status_class="cooldown",
                        status_code=None,
                        final_url=None,
                        note=None,
                        method=None,
                        checked_at=last["checked_at"],
                        cooldown_remaining=math.ceil(remaining),
                    )
        status_class, status_code, final_url, method, note = _probe(service, url)
        checked_at = _utc_now_iso(clock())
        conn.execute(
            "INSERT INTO link_checks "
            "(check_id, resource_id, checked_at, method, status_class, final_url, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                new_ulid(),
                resource_id,
                checked_at,
                method,
                status_class,
                final_url,
                note,
            ),
        )
        conn.commit()
        return CheckResult(
            resource_id=resource_id,
            status_class=status_class,
            status_code=status_code,
            final_url=final_url,
            note=note,
            method=method,
            checked_at=checked_at,
            cooldown_remaining=0,
        )
    finally:
        conn.close()
