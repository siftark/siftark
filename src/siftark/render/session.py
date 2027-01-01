"""受限渲染采集会话（R03-T05 核心）：预算 + NetworkGuard 边界 + 诚实记账。

设计：**会话是唯一闸门**。渲染器（fixture 模拟 / CLI Chrome / 未来
CDP 拦截型）的一切副作用都经 :class:`RenderSession` 的受闸操作发生——

======================  ==================================================
操作                     规则
======================  ==================================================
``navigate(url)``        首次导航过 ``NetworkGuard.check_url(url,
                        fetch_external)``（内网/回环/私网/保留/云元数据/
                        IPv6 内网/解析命中内网一律拒，复用 policy.network
                        判定，不另造规则）；被拒 → 会话终止
                        policy_refused。二次导航到不同 URL → 拒
                        （单页+同页视图 only，不开任意站点爬取）。
``follow_redirect(...)`` 重定向逐跳过闸（与 HTTP 层一致）；跳禁止目标
                        → 终止 policy_refused。
``load_subresource(u)``  子资源过闸；禁止目标 → 拒绝并记录，会话继续
                        （该子资源不加载，内容可能降级，如实反映）。
``open_popup(u)``        弹窗过闸（判定记档）+ 单页范围策略 → 一律不跟
                        随（popup_scope）。
``start_download(u)``    下载**必拒**（文件下载 0；被拒尝试记档）。
``activate_view(...)``   视图激活先过动作筛查：提交/登录/付费/下载类
                        触发器一律拒（action_not_permitted），只允许
                        同页 tab/折叠/懒加载视图。
``scroll()``             滚动预算 ≤ max_scrolls；超限拒绝并记
                        budget:scrolls。
``emit_view(...)``       视图数预算 ≤ max_views；内容字节累计 ≤
                        max_bytes（text 超限截断并标 truncated，dom 放
                        不下则该视图记 missing budget:bytes）；DOM 经
                        HTTP 层同款分类器（validate.classify_page）判定
                        ——登录墙/空壳/验证码/付费预览**不作为内容**
                        （零假正文）。
======================  ==================================================

失败/旁路纪律（铁律 6）：拿不到内容如实旁路——``RenderResult.status``
按「零内容才落旁路态」裁决：needs_login/needs_client/timeout/
render_failed 在已取得内容时降为 partial + missing 如实列出；
policy_refused 恒硬终止（攻击场景下零内容）。预算超限非空 →
status 恒不为 ok（不静默成功）。

受限会话与用户登录浏览器分开：本模块不导入用户 cookie / 不读用户
浏览器 profile（cookie 隔离由各渲染器实现负责，如 CLI 渲染器用一次性
临时 profile）；需登录页面 → needs_login + 指向既有授权入口。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from siftark.adapters.web.validate import classify_page
from siftark.policy.network import FETCH_EXTERNAL, NetworkForbidden, NetworkGuard
from siftark.render.result import (
    BYPASS_STATUSES,
    STATUS_NEEDS_CLIENT,
    STATUS_NEEDS_LOGIN,
    STATUS_OK,
    STATUS_PARTIAL,
    STATUS_POLICY_REFUSED,
    STATUS_RENDER_FAILED,
    STATUS_TIMEOUT,
    BlockedRequest,
    BudgetUsed,
    InteractiveNote,
    RenderBudget,
    RenderedView,
    RendererEnforcement,
    RenderResult,
    TableView,
)

if TYPE_CHECKING:  # 协议仅作类型标注（protocol 模块反向引用本模块）
    from siftark.render.protocol import Renderer

__all__ = ["AUTH_ENTRY_HINT", "MANUAL_IMPORT_HINT", "RenderAborted", "RenderSession", "render_page"]

#: needs_login 的补件指引：走既有授权入口（P08/P08.2 的登录与凭证/ego 引导
#: 登录）；受限采集会话自带隔离 profile，不导入用户 cookie。
AUTH_ENTRY_HINT = "走既有授权登录入口（App「登录与凭证」/ ego 引导登录）后重抓"

#: 未取得视图的通用兜底：手动导入
MANUAL_IMPORT_HINT = "手动导入（文件/粘贴）兜底"

#: activate_view 的禁动作关键词（提交/登录/付费/下载——不点击这些动作；
#: 小写子串匹配，中英都收）
_FORBIDDEN_ACTION_KEYWORDS: tuple[str, ...] = (
    "登录",
    "登陆",
    "注册",
    "提交",
    "订阅",
    "付费",
    "支付",
    "购买",
    "开通",
    "解锁",
    "下载",
    "login",
    "log in",
    "sign in",
    "signin",
    "sign up",
    "signup",
    "submit",
    "subscribe",
    "pay",
    "buy",
    "purchase",
    "checkout",
    "download",
    "unlock",
)

#: emit_view 分类后不作为内容的判定（零假正文）；映射到 missing_reason
_VERDICT_TO_MISSING: dict[str, str] = {
    "login_wall": "login_wall",
    "empty_shell": "rendered_empty_shell",
    "captcha_page": "captcha_page",
    "preview_page": "preview_page",
    "too_short": "too_short",
}

#: 判定 → 零内容旁路态（只在整场零取得内容时落）
_VERDICT_TO_BYPASS: dict[str, str] = {
    "login_wall": STATUS_NEEDS_LOGIN,
    "empty_shell": STATUS_NEEDS_CLIENT,
}


class RenderAborted(Exception):
    """会话硬终止（导航/重定向被拒、渲染器 fail、预算时间耗尽…）。

    ``status`` 为意图旁路态；最终落点由 ``RenderSession.finish()`` 按
    「零内容才落旁路态」裁决（有内容降 partial + budget/missing 如实）。
    """

    def __init__(self, status: str, reason: str) -> None:
        self.status = status
        self.reason = reason
        super().__init__(f"render session aborted ({status}): {reason}")


class RenderSession:
    """一次受限渲染采集会话（render_page 创建；渲染器驱动）。"""

    def __init__(
        self,
        url: str,
        *,
        renderer_name: str,
        guard: NetworkGuard,
        enforcement: RendererEnforcement,
        budget: RenderBudget | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.url = url
        self.renderer_name = renderer_name
        self.guard = guard
        self.enforcement = enforcement
        self.budget = budget if budget is not None else RenderBudget()
        self._clock = clock
        self._start = clock()
        self._views: list[RenderedView] = []
        self._blocked: list[BlockedRequest] = []
        self._notes: list[InteractiveNote] = []
        self._budget_exceeded: set[str] = set()
        self._scrolls = 0
        self._bytes = 0
        self._navigated = False
        self._abort_status: str | None = None
        self._abort_reason: str | None = None
        self._pending_bypass: str | None = None
        self._pending_bypass_reason: str | None = None

    # ------------------------------------------------------------------
    # 内部：预算与拒绝记账
    # ------------------------------------------------------------------

    @property
    def elapsed_seconds(self) -> float:
        return self._clock() - self._start

    @property
    def remaining_seconds(self) -> float:
        """剩余时间预算（CLI 渲染器据此设子进程超时/虚拟时间预算）。"""
        return self.budget.max_seconds - self.elapsed_seconds

    def _check_deadline(self) -> None:
        if self.remaining_seconds <= 0:
            self._budget_exceeded.add("time")
            raise RenderAborted(STATUS_TIMEOUT, "time budget exhausted")

    def _record_blocked(self, kind: str, category: str, url: str | None = None) -> None:
        self._blocked.append(BlockedRequest(kind=kind, category=category, url=url))

    def _check_guard(self, url: str, *, kind: str, abort: bool) -> bool:
        """统一过闸：NetworkForbidden → 记档；abort=True 时同时硬终止。

        DNS 解析失败（policy.network 原样上抛的 OSError 族）按运营错误
        处理：render_failed（dns_error），不装成功也不冒充政策拒绝。
        """
        try:
            self.guard.check_url(url, FETCH_EXTERNAL)
        except NetworkForbidden as exc:
            self._record_blocked(kind, exc.category, url)
            if abort:
                raise RenderAborted(STATUS_POLICY_REFUSED, f"{kind}:{exc.category}") from exc
            return False
        except OSError as exc:
            raise RenderAborted(STATUS_RENDER_FAILED, f"{kind}:dns_error") from exc
        return True

    # ------------------------------------------------------------------
    # 受闸操作（渲染器只经这些方法产生副作用）
    # ------------------------------------------------------------------

    def navigate(self, url: str) -> bool:
        """导航（首次）：过闸；被拒 → policy_refused 硬终止。"""
        self._check_deadline()
        if self._navigated:
            if url == self.url:
                return True  # 同 URL 幂等重入
            self._record_blocked("navigation", "single_page_scope", url)
            raise RenderAborted(STATUS_POLICY_REFUSED, "navigation:single_page_scope")
        self._check_guard(url, kind="navigation", abort=True)
        self._navigated = True
        return True

    def follow_redirect(self, from_url: str, to_url: str) -> bool:
        """重定向逐跳过闸（与 HTTP 层一致）：跳禁止目标 → 硬终止。"""
        self._check_deadline()
        self._check_guard(to_url, kind="redirect", abort=True)
        return True

    def load_subresource(self, url: str) -> bool:
        """子资源请求过闸：禁止目标拒绝并记档（会话继续，内容如实降级）。"""
        self._check_deadline()
        return self._check_guard(url, kind="subresource", abort=False)

    def open_popup(self, url: str) -> bool:
        """弹窗：先过闸（判定记档），再按单页范围一律不跟随。"""
        self._check_deadline()
        if not self._check_guard(url, kind="popup", abort=False):
            return False
        self._record_blocked("popup", "popup_scope", url)
        return False

    def start_download(self, url: str) -> bool:
        """文件下载：**必拒**（文件下载 0）；被拒尝试记档。"""
        self._check_guard(url, kind="download", abort=False)
        self._record_blocked("download", "downloads_forbidden", url)
        return False

    def scroll(self) -> bool:
        """有界滚动：≤ max_scrolls；超限拒绝并记 budget:scrolls（先查时限）。"""
        self._check_deadline()
        if self._scrolls >= self.budget.max_scrolls:
            self._budget_exceeded.add("scrolls")
            self._record_blocked("scroll", "budget")
            return False
        self._scrolls += 1
        return True

    def activate_view(self, view_id: str, trigger: str) -> bool:
        """视图激活动作筛查：提交/登录/付费/下载类触发器一律拒。"""
        lowered = (trigger or "").lower()
        for keyword in _FORBIDDEN_ACTION_KEYWORDS:
            if keyword in lowered:
                self._record_blocked("action", "action_not_permitted", None)
                self.mark_missing(
                    view_id,
                    f"trigger:{trigger}",
                    reason="action_not_permitted",
                    next_action=MANUAL_IMPORT_HINT,
                )
                return False
        return True

    # ------------------------------------------------------------------
    # 视图产出与记录
    # ------------------------------------------------------------------

    def _view_slots_full(self) -> bool:
        """视图记录是否已到记账上限（取得+未取得各有界，防无界清单）。

        「≤10 视图」预算约束的是**取得**（内容字节/时间的真实开销）；
        未取得视图的清单记录另行有界（同样 ≤ max_views 条），两者合计
        ≤ 2×max_views——发现不静默丢弃，记账也有界。
        """
        obtained = sum(1 for v in self._views if v.obtained)
        missing = len(self._views) - obtained
        return obtained >= self.budget.max_views or missing >= self.budget.max_views

    def mark_missing(
        self,
        view_id: str,
        discovered_via: str,
        *,
        reason: str,
        next_action: str | None = None,
    ) -> None:
        """登记一个发现而未取得的视图（默认 tab 之外不得漏标）。"""
        if self._view_slots_full():
            self._budget_exceeded.add("views")
            self._record_blocked("view", "budget")
            return
        self._views.append(
            RenderedView(
                view_id=view_id,
                discovered_via=discovered_via,
                obtained=False,
                missing_reason=reason,
                next_action=next_action,
            )
        )

    def emit_view(
        self,
        view_id: str,
        discovered_via: str,
        *,
        dom: str | None = None,
        text: str | None = None,
        visible_tables: tuple[TableView, ...] = (),
        scrolls_used: int = 0,
    ) -> None:
        """产出取得的视图内容（dom 可直接交 extract_blocks）。

        - 视图数超预算 → 该视图降级为 missing（budget:views）；
        - DOM 经 classify_page 判定：登录墙/空壳/验证码/付费预览不作
          内容（零假正文），按 missing 记录并保留判定类别；
        - 字节预算：dom 放不下 → missing（budget:bytes）；text 放不下
          → 截断并标 truncated（超限维度记 budget:bytes）。
        """
        self._check_deadline()
        if self._view_slots_full():
            self._budget_exceeded.add("views")
            self._record_blocked("view", "budget")
            self._views.append(
                RenderedView(
                    view_id=view_id,
                    discovered_via=discovered_via,
                    obtained=False,
                    missing_reason="budget:views",
                    next_action=MANUAL_IMPORT_HINT,
                )
            )
            return

        if dom is not None:
            verdict_failure = classify_page(dom, self.url).failure
            if verdict_failure is not None:
                reason = _VERDICT_TO_MISSING[verdict_failure]
                next_action = (
                    AUTH_ENTRY_HINT if verdict_failure == "login_wall" else MANUAL_IMPORT_HINT
                )
                bypass = _VERDICT_TO_BYPASS.get(verdict_failure)
                if bypass is not None and self._pending_bypass is None:
                    self._pending_bypass = bypass
                    self._pending_bypass_reason = f"page_verdict:{verdict_failure}"
                self._views.append(
                    RenderedView(
                        view_id=view_id,
                        discovered_via=discovered_via,
                        obtained=False,
                        missing_reason=reason,
                        next_action=next_action,
                        page_verdict=verdict_failure,
                    )
                )
                return

        dom_bytes = len(dom.encode("utf-8")) if dom is not None else 0
        room = self.budget.max_bytes - self._bytes - dom_bytes
        if room < 0:  # dom 本身已放不下（room 由前面的 dom 检查保证 ≥0，防御性保留）
            self._budget_exceeded.add("bytes")
            self._record_blocked("view", "budget")
            self._views.append(
                RenderedView(
                    view_id=view_id,
                    discovered_via=discovered_via,
                    obtained=False,
                    missing_reason="budget:bytes",
                    next_action=MANUAL_IMPORT_HINT,
                )
            )
            return

        truncated = False
        if text is not None:
            text_bytes = len(text.encode("utf-8"))
            if text_bytes > room:
                # 如实截断（UTF-8 边界安全）：宁可截断+标注，不装完整
                text = text.encode("utf-8")[:room].decode("utf-8", errors="ignore")
                text_bytes = len(text.encode("utf-8"))
                truncated = True
                self._budget_exceeded.add("bytes")
                self._record_blocked("view", "budget")
        else:
            text_bytes = 0

        self._bytes += dom_bytes + text_bytes
        self._views.append(
            RenderedView(
                view_id=view_id,
                discovered_via=discovered_via,
                obtained=True,
                dom=dom,
                text=text,
                visible_tables=visible_tables,
                content_bytes=dom_bytes + text_bytes,
                scrolls_used=scrolls_used,
                truncated=truncated,
            )
        )

    def record_interactive(
        self,
        view_id: str,
        description: str,
        *,
        inputs: tuple[str, ...] = (),
        results: tuple[str, ...] = (),
    ) -> None:
        """登记交互程序（计算器等）说明：只归档可见输入/结果，不声称离线重现。"""
        self._notes.append(
            InteractiveNote(
                view_id=view_id,
                description=description,
                visible_inputs=inputs,
                visible_results=results,
                source_url=self.url,
            )
        )

    # ------------------------------------------------------------------
    # 终止与汇总
    # ------------------------------------------------------------------

    def fail(self, status: str, reason: str) -> None:
        """渲染器如实报告失败（needs_client/needs_login/timeout/render_failed）。"""
        if status not in BYPASS_STATUSES:
            raise ValueError(f"fail() 只接受旁路态，得到 {status!r}")
        raise RenderAborted(status, reason)

    def note_abort(self, abort: RenderAborted) -> None:
        self._abort_status = abort.status
        self._abort_reason = abort.reason

    def note_crash(self) -> None:
        """渲染器未预期异常（已取得内容保留，状态按零内容规则裁决）。"""
        self._abort_status = STATUS_RENDER_FAILED
        self._abort_reason = "renderer_exception"

    def finish(self) -> RenderResult:
        """汇总为 RenderResult（状态裁决见模块 docstring）。"""
        has_content = any(v.obtained for v in self._views)
        has_missing = any(not v.obtained for v in self._views)
        status: str
        if self._abort_status == STATUS_POLICY_REFUSED:
            status = STATUS_POLICY_REFUSED  # 攻击/越界：恒硬拒
        elif self._abort_status is not None and not has_content:
            status = self._abort_status  # 零内容旁路（needs_* / timeout / render_failed）
        elif self._pending_bypass is not None and not has_content:
            status = self._pending_bypass  # 页面判定旁路（登录墙/空壳），零假正文
            self._abort_reason = self._abort_reason or self._pending_bypass_reason
        elif (
            self._abort_status is not None
            or has_missing
            or self._budget_exceeded
            or not self._views
        ):
            status = STATUS_PARTIAL  # 有内容但有缺口；或渲染器空转（下行兜底）
            if not self._views and self._abort_status is None:
                status = STATUS_RENDER_FAILED
                self._abort_reason = self._abort_reason or "no_views_emitted"
        else:
            status = STATUS_OK

        limitations: list[str] = [f"ungated:{gap}" for gap in self.enforcement.gaps()]
        if self._abort_status is not None and status == STATUS_PARTIAL:
            limitations.append(f"aborted:{self._abort_status}")

        return RenderResult(
            status=status,
            url=self.url,
            renderer=self.renderer_name,
            enforcement=self.enforcement,
            views=tuple(self._views),
            blocked=tuple(self._blocked),
            downloads=0,
            budget_used=BudgetUsed(
                seconds=round(self.elapsed_seconds, 3),
                views=len(self._views),
                scrolls=self._scrolls,
                bytes=self._bytes,
            ),
            budget_exceeded=tuple(sorted(self._budget_exceeded)),
            limitations=tuple(limitations),
            interactive_notes=tuple(self._notes),
            failure_reason=self._abort_reason,
        )


def render_page(
    url: str,
    *,
    renderer: Renderer,
    guard: NetworkGuard,
    budget: RenderBudget | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RenderResult:
    """受限渲染采集入口：建会话 → 驱动渲染器 → 如实汇总。

    渲染器抛 RenderAborted / 未预期异常都捕获并落旁路/partial——调用方
    拿到的永远是 RenderResult，不是裸异常（失败绝不包装成成功）。
    """
    session = RenderSession(
        url,
        renderer_name=renderer.name,
        guard=guard,
        enforcement=renderer.enforcement(),
        budget=budget,
        clock=clock,
    )
    try:
        renderer.render(url, session)
    except RenderAborted as abort:
        session.note_abort(abort)
    except Exception:
        session.note_crash()
    return session.finish()
