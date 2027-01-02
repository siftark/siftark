"""真实浏览器路径（R03-T05）：本机能力探测 + CLI headless Chrome 渲染器。

能力盘点（2026-10-06 实测本机）：

- **CLI headless Chrome**（``--headless=new --dump-dom``）：snapshot/render.py
  同款浏览器，可拿渲染后 DOM——默认渲染器，见 :class:`ChromeCliRenderer`；
- **playwright/selenium**：项目 venv 未安装；不新增重型依赖（任务卡约束）；
- **用户登录态浏览器 / 浏览器剪藏扩展**：仅供用户主动剪藏或登录引导，**不用于受限
  采集会话**——铁律「与用户登录浏览器分开、不导入用户 cookie」；需登录
  页面如实 needs_login 并指向既有授权或手动导入入口。

CLI 渲染器的诚实边界（结果里逐项声明，不虚报）：

- **navigation=True**：导航前过 NetworkGuard（fetch_external），并把导航
  host 用 ``--host-resolver-rules`` **钉住**到已过闸解析地址——关死
  「检查时解析公网、渲染时重绑内网」的 TOCTOU DNS 重绑窗口（对导航 host）；
- **redirect/subresource/popup=False**：CLI 形态无法拦截这些请求，如实
  声明（缺口进 ``RenderResult.limitations``，该次采集不作可信完整采集）；
- **download=True（结构性）**：``--dump-dom`` 只回 stdout，不落任何页面
  文件；会话层下载必拒兜底（``start_download`` 恒 False）；
- 多视图：CLI 无法点击/滚动——发现的 tab/折叠触发器一律记
  ``renderer_cannot_activate_view`` missing + 手动导入建议，绝不只归档
  默认 tab 就当全文完整；
- 隔离会话：每次渲染用一次性 ``--user-data-dir`` 临时目录（用后即删），
  绝不读用户 Chrome profile / cookie。

测试纪律：本模块测试只做「能力探测 + 不可用旁路 + 命令形态（假
runner）」；不打开任何站点（零网络）。
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import lxml.html

from siftark.policy.network import (
    FETCH_EXTERNAL,
    NetworkForbidden,
    NetworkGuard,
    _literal_ip,
)
from siftark.render.result import (
    STATUS_NEEDS_CLIENT,
    STATUS_POLICY_REFUSED,
    STATUS_RENDER_FAILED,
    STATUS_TIMEOUT,
    RenderBudget,
    RendererEnforcement,
    RenderResult,
    TableView,
)
from siftark.render.session import (
    _FORBIDDEN_ACTION_KEYWORDS,
    MANUAL_IMPORT_HINT,
    RenderAborted,
    RenderSession,
    render_page,
)

__all__ = [
    "BROWSER_KIND_CHROME_CLI",
    "BrowserProbe",
    "ChromeCliRenderer",
    "default_renderer",
    "probe_local_browser",
    "render_default",
]

#: 能力类别：CLI headless Chrome（--dump-dom 形态）
BROWSER_KIND_CHROME_CLI = "chrome-cli"

#: Chrome 候选路径（macOS 官方位置 + PATH 探测）
_CHROME_CANDIDATES: tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)


@dataclass(frozen=True, slots=True)
class BrowserProbe:
    """本机浏览器能力探测结果（found=False → 默认渲染器不可用→needs_client）。"""

    found: bool
    kind: str | None
    path: str | None


def probe_local_browser(*, chrome_bin: str | None = None) -> BrowserProbe:
    """探测本机可用浏览器能力（只查可执行文件存在性，不启动进程）。"""
    candidates: list[str] = []
    if chrome_bin is not None:
        candidates.append(chrome_bin)
    else:
        candidates.extend(_CHROME_CANDIDATES)
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for candidate in candidates:
        if Path(candidate).exists():
            return BrowserProbe(found=True, kind=BROWSER_KIND_CHROME_CLI, path=candidate)
    return BrowserProbe(found=False, kind=None, path=None)


def _default_dns_resolver(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None)
    return sorted({info[4][0] for info in infos})


def _synthetic_url(addr: str) -> str:
    """把解析地址包装成可过闸的 URL（IPv6 加方括号）。"""
    if ":" in addr:
        return f"https://[{addr}]/"
    return f"https://{addr}/"


def _is_ip_literal(host: str) -> bool:
    # 委托 policy.network 的字面量判定（含 inet_aton 变体形态）——变体 URL
    # guard 直判放行/拒绝，此处必须同口径，否则公共变体会进 DNS 钉扎通道
    # 与「guard 已直判」的免钉扎前提矛盾。
    return _literal_ip(host) is not None


def _tables_in_dom(dom: str) -> tuple[TableView, ...]:
    """从渲染 DOM 派生可见表清单（id + 行数；行数 volatile 只作展示）。"""
    try:
        root = lxml.html.fromstring(dom)
    except Exception:
        return ()
    views = []
    for table in root.xpath("//table"):
        views.append(TableView(id=table.get("id") or "", rows=len(table.xpath(".//tr"))))
    return tuple(views)


#: 视图触发器候选元素（同页 tab/折叠区发现；不含链接——链接导航不是视图）
_TRIGGER_SELECTORS = ("button", "input[type=button]", "input[type=submit]", "[role=tab]", "summary")

#: 触发器文本截断（发现方式记录保持脱敏短串）
_TRIGGER_LABEL_LIMIT = 40


class ChromeCliRenderer:
    """CLI headless Chrome 渲染器（--dump-dom；一次性隔离 profile）。"""

    def __init__(
        self,
        chrome_bin: str,
        *,
        resolver: Callable[[str], list[str]] = _default_dns_resolver,
        virtual_time_budget_ms: int = 10_000,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
    ) -> None:
        self.name = "chrome-cli"
        self.chrome_bin = chrome_bin
        self.resolver = resolver
        self.virtual_time_budget_ms = virtual_time_budget_ms
        self._runner = runner or subprocess.run

    def enforcement(self) -> RendererEnforcement:
        return RendererEnforcement(
            navigation=True, redirect=False, subresource=False, popup=False, download=True
        )

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _host_resolver_rule(self, guard: NetworkGuard, url: str) -> str | None:
        """导航 host 的 DNS 钉扎规则；解析地址任一被拒 → 硬终止。

        每个解析地址都经同一 NetworkGuard 复核（消费 policy.network 判定，
        不另造规则），首个放行地址用于 ``MAP host addr``——渲染期间 Chrome
        不再自行解析该 host，检查时与渲染时的解析结果一致（关 DNS 重绑
        TOCTOU）。IP 字面量 URL 无 DNS 可钉，返回 None（guard 已直判）。
        """
        host = urlsplit(url).hostname or ""
        if _is_ip_literal(host):
            return None
        try:
            addrs = self.resolver(host.lower())
        except OSError as exc:
            raise RenderAborted(STATUS_RENDER_FAILED, "dns_error") from exc
        if not addrs:
            raise RenderAborted(STATUS_RENDER_FAILED, "dns_no_answers")
        for addr in addrs:
            try:
                guard.check_url(_synthetic_url(addr), FETCH_EXTERNAL)
            except NetworkForbidden as exc:
                raise RenderAborted(
                    STATUS_POLICY_REFUSED, f"navigation_dns_pin:{exc.category}"
                ) from exc
        return f"MAP {host} {addrs[0]}"

    def _discover_triggers(self, dom: str) -> list[str]:
        """从渲染 DOM 发现同页视图触发器（tab/折叠按钮文案；去动作类）。"""
        try:
            root = lxml.html.fromstring(dom)
        except Exception:
            return []
        labels: list[str] = []
        for selector in _TRIGGER_SELECTORS:
            for el in root.cssselect(selector):
                label = (el.get("aria-label") or el.get("value") or el.text_content() or "").strip()
                label = " ".join(label.split())[:_TRIGGER_LABEL_LIMIT]
                if not label:
                    continue
                lowered = label.lower()
                if any(kw in lowered for kw in _FORBIDDEN_ACTION_KEYWORDS):
                    continue  # 登录/提交/付费/下载是动作不是内容视图
                if label not in labels:
                    labels.append(label)
        return labels

    # ------------------------------------------------------------------
    # 协议实现
    # ------------------------------------------------------------------

    def render(self, url: str, session: RenderSession) -> None:
        session.navigate(url)  # 硬闸门：被拒 → policy_refused，绝不启动进程
        rule = self._host_resolver_rule(session.guard, url)

        profile_dir = tempfile.mkdtemp(prefix="clip-render-profile-")
        try:
            remaining = session.remaining_seconds
            virtual_ms = max(1, min(self.virtual_time_budget_ms, int(remaining * 1000)))
            cmd = [
                self.chrome_bin,
                "--headless=new",
                "--dump-dom",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-sync",
                "--disable-component-update",
                "--no-proxy-server",
                f"--user-data-dir={profile_dir}",
                f"--virtual-time-budget={virtual_ms}",
            ]
            if rule is not None:
                cmd.append(f"--host-resolver-rules={rule}")
            cmd.append(url)
            try:
                proc = self._runner(
                    cmd, capture_output=True, timeout=max(1.0, remaining), check=False
                )
            except subprocess.TimeoutExpired as exc:
                raise RenderAborted(STATUS_TIMEOUT, "chrome_timeout") from exc
            if proc.returncode != 0:
                raise RenderAborted(STATUS_RENDER_FAILED, "chrome_nonzero_exit")
            stdout = proc.stdout or b""
            dom = (
                stdout.decode("utf-8", errors="replace")
                if isinstance(stdout, bytes)
                else str(stdout)
            )
            if not dom.strip():
                raise RenderAborted(STATUS_RENDER_FAILED, "chrome_empty_dom")
            session.emit_view(
                "initial",
                "default",
                dom=dom,
                visible_tables=_tables_in_dom(dom),
            )
            # 多视图：CLI 无法激活触发器——如实逐个记 missing + 手动导入建议
            for i, label in enumerate(self._discover_triggers(dom)):
                session.mark_missing(
                    f"view:{i}",
                    f"button:{label}",
                    reason="renderer_cannot_activate_view",
                    next_action=MANUAL_IMPORT_HINT,
                )
        finally:
            shutil.rmtree(profile_dir, ignore_errors=True)  # 一次性 profile 用后即删


def default_renderer(*, chrome_bin: str | None = None) -> ChromeCliRenderer | None:
    """默认渲染器：本机有 CLI Chrome → ChromeCliRenderer；无 → None。

    调用方对 None 走 needs_client 旁路（零假正文），见 :func:`render_default`。
    """
    probe = probe_local_browser(chrome_bin=chrome_bin)
    if not probe.found or probe.path is None:
        return None
    return ChromeCliRenderer(probe.path)


def render_default(
    url: str,
    *,
    guard: NetworkGuard,
    budget: RenderBudget | None = None,
    chrome_bin: str | None = None,
) -> RenderResult:
    """默认渲染入口：无本机浏览器 → needs_client 旁路（零内容）。"""
    renderer = default_renderer(chrome_bin=chrome_bin)
    if renderer is None:
        return RenderResult.bypass(
            STATUS_NEEDS_CLIENT,
            url,
            "none",
            reason="no_local_browser",
            next_action="安装/指认本机 Chrome 后重试，或" + MANUAL_IMPORT_HINT,
        )
    return render_page(url, renderer=renderer, guard=guard, budget=budget)
