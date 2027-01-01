"""渲染结果 DTO 与冻结预算（契约 §8「渲染采集」行）。

渲染预算（验收硬约束）：≤60 秒、≤10 视图、≤30 滚动、≤8MiB 内容字节、
文件下载 0。超预算一律**如实截断/记 missing**，绝不静默成功。

状态封闭集（``RenderResult.status``）：

- ``ok``：发现的视图全部取得，无预算超限；
- ``partial``：取得部分内容，但存在 missing 视图 / 预算超限 / 渲染器
  自报的限制（内容是真的，完整性缺口如实列出）；
- ``needs_client`` / ``needs_login`` / ``timeout`` / ``policy_refused`` /
  ``render_failed``：旁路类——**零内容**（或已取得内容不足以构成正文时
  按旁路落，见 session 的裁决规则），绝不伪造正文。

块消费契约：取得的视图 ``dom``（HTML）可直接交
:func:`siftark.extract.extract_blocks`；``text`` 是视图可见正文文本
（bodyText 形态），两者都为内容字节预算计数。
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = [
    "BLOCKED_KINDS",
    "RENDER_MAX_BYTES",
    "RENDER_MAX_SCROLLS",
    "RENDER_MAX_SECONDS",
    "RENDER_MAX_VIEWS",
    "RENDER_STATUSES",
    "STATUS_NEEDS_CLIENT",
    "STATUS_NEEDS_LOGIN",
    "STATUS_OK",
    "STATUS_PARTIAL",
    "STATUS_POLICY_REFUSED",
    "STATUS_RENDER_FAILED",
    "STATUS_TIMEOUT",
    "BlockedRequest",
    "BudgetUsed",
    "InteractiveNote",
    "RenderBudget",
    "RenderedView",
    "RendererEnforcement",
    "RenderResult",
    "TableView",
]

# ---------------------------------------------------------------------------
# 冻结预算（契约 §8）
# ---------------------------------------------------------------------------

#: 渲染采集会话时长上限（秒）
RENDER_MAX_SECONDS = 60.0

#: 单次渲染采集视图数上限（含未取得视图的记录）
RENDER_MAX_VIEWS = 10

#: 滚动次数上限（有界懒加载）
RENDER_MAX_SCROLLS = 30

#: 内容字节上限（各视图 DOM+text 的 UTF-8 字节累计）
RENDER_MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class RenderBudget:
    """一次渲染采集会话的预算（默认值=契约 §8 冻结值；测试可注入更小值）。"""

    max_seconds: float = RENDER_MAX_SECONDS
    max_views: int = RENDER_MAX_VIEWS
    max_scrolls: int = RENDER_MAX_SCROLLS
    max_bytes: int = RENDER_MAX_BYTES


# ---------------------------------------------------------------------------
# 状态封闭集
# ---------------------------------------------------------------------------

STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_NEEDS_CLIENT = "needs_client"
STATUS_NEEDS_LOGIN = "needs_login"
STATUS_TIMEOUT = "timeout"
STATUS_POLICY_REFUSED = "policy_refused"
STATUS_RENDER_FAILED = "render_failed"

#: RenderResult.status 合法值（封闭集；新增须经主控并记契约变更）
RENDER_STATUSES: frozenset[str] = frozenset(
    {
        STATUS_OK,
        STATUS_PARTIAL,
        STATUS_NEEDS_CLIENT,
        STATUS_NEEDS_LOGIN,
        STATUS_TIMEOUT,
        STATUS_POLICY_REFUSED,
        STATUS_RENDER_FAILED,
    }
)

#: 旁路类状态（这些状态下结果不得声称取得正文）
BYPASS_STATUSES: frozenset[str] = frozenset(
    {
        STATUS_NEEDS_CLIENT,
        STATUS_NEEDS_LOGIN,
        STATUS_TIMEOUT,
        STATUS_POLICY_REFUSED,
        STATUS_RENDER_FAILED,
    }
)


# ---------------------------------------------------------------------------
# 视图与内容
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TableView:
    """视图内一张可见表的引用（id 可能为空串；rows 只作展示，volatile）。"""

    id: str
    rows: int


@dataclass(frozen=True, slots=True)
class RenderedView:
    """一个同页视图（tab/折叠区/懒加载批次）的采集记录。

    - ``obtained=True``：``dom``/``text`` 为该视图**可见内容**（非可见
      部分已被剪枝），dom 可直接交 extract_blocks；
    - ``obtained=False``：dom/text 一律 None（零假正文），``missing_reason``
      说明缺口（login_wall / rendered_empty_shell / budget:views /
      budget:bytes / renderer_cannot_activate_view / action_not_permitted /
      页面判定类别…），``next_action`` 给补件方向；
    - ``page_verdict``：该视图 DOM 经 HTTP 层同款分类器
      （adapters.web.validate.classify_page）的判定，None=未判定/通过；
    - ``truncated``：内容字节超预算时 text 被截断（如实标注，不装完整）。
    """

    view_id: str
    discovered_via: str
    obtained: bool
    dom: str | None = None
    text: str | None = None
    visible_tables: tuple[TableView, ...] = ()
    content_bytes: int = 0
    scrolls_used: int = 0
    truncated: bool = False
    missing_reason: str | None = None
    next_action: str | None = None
    page_verdict: str | None = None


@dataclass(frozen=True, slots=True)
class RendererEnforcement:
    """渲染器对浏览器行为的闸门执行层级声明（如实，不虚报）。

    五个布尔各自回答「该类行为是否可靠经过 NetworkGuard/预算」：
    navigation（导航，含导航前 DNS 校验）、redirect（重定向逐跳）、
    subresource（子资源请求）、popup（弹窗）、download（下载必拒）。
    CLI 渲染器只能如实报告部分 True——缺口进 ``RenderResult.limitations``，
    该次采集**不作为可信完整采集**（任务卡：不启用自动受信任采集）。
    """

    navigation: bool
    redirect: bool
    subresource: bool
    popup: bool
    download: bool

    @classmethod
    def full(cls) -> RendererEnforcement:
        """全闸门形态（FixtureRenderer/未来 CDP 拦截型渲染器）。"""
        return cls(True, True, True, True, True)

    def gaps(self) -> tuple[str, ...]:
        """未闸维度名列表（redirect/subresource/popup/navigation）。"""
        gaps = []
        for name in ("navigation", "redirect", "subresource", "popup"):
            if not getattr(self, name):
                gaps.append(name)
        return tuple(gaps)


# ---------------------------------------------------------------------------
# 拒绝记录 / 预算用量 / 交互程序说明
# ---------------------------------------------------------------------------

#: BlockedRequest.kind 封闭集
BLOCKED_KINDS: frozenset[str] = frozenset(
    {"navigation", "redirect", "subresource", "popup", "download", "scroll", "view", "action"}
)


@dataclass(frozen=True, slots=True)
class BlockedRequest:
    """一次被会话拒绝的请求/动作（脱敏：kind+category+URL 本身，无其他内容）。

    category 为 NetworkGuard 类别（internal_target/scheme_forbidden/…）
    或会话策略类别（downloads_forbidden/popup_scope/single_page_scope/
    action_not_permitted/budget）。
    """

    kind: str
    category: str
    url: str | None = None


@dataclass(frozen=True, slots=True)
class BudgetUsed:
    """预算实际用量（结果如实回告，供质量层/用户核对）。"""

    seconds: float = 0.0
    views: int = 0
    scrolls: int = 0
    bytes: int = 0


@dataclass(frozen=True, slots=True)
class InteractiveNote:
    """脚本驱动的交互程序（计算器等）的归档说明。

    不声称离线重现整个程序：只记录说明、渲染时**可见**的输入/结果、
    原页链接；数据口径/表格仍走视图正文（DOM→块）。``claim`` 固定为
    「仅归档可见状态，非离线重现」的声明，禁止改为可重现口径。
    """

    view_id: str
    description: str
    visible_inputs: tuple[str, ...] = ()
    visible_results: tuple[str, ...] = ()
    source_url: str = ""
    claim: str = "archived_visible_state_only_not_offline_reproduction"


# ---------------------------------------------------------------------------
# 总结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderResult:
    """一次受限渲染采集的完整结果（成功/部分/旁路三类都如实返回）。

    - ``views``：视图清单（取得+未取得，按发现顺序）；未取得视图在
      清单里带 ``missing_reason``，默认 tab 之外不得漏标；
    - ``blocked``：会话拒绝的请求/动作记录；``downloads`` 恒为 0
      （下载必拒；被拒尝试记在 blocked）；
    - ``budget_exceeded``：超限维度（time/views/scrolls/bytes 子集），
      非空时 status 不得为 ok；
    - ``limitations``：渲染器自报的执行缺口（如 CLI 渲染器无法对
      子资源/重定向施闸、无法激活非默认视图）——「不启用自动受信任
      采集」的机器可读形态；
    - ``has_content``：是否存在任何已取得视图（旁路状态 + 内容并存时
      状态按 session 裁决规则落 partial 或旁路）。
    """

    status: str
    url: str
    renderer: str
    enforcement: RendererEnforcement
    views: tuple[RenderedView, ...] = ()
    blocked: tuple[BlockedRequest, ...] = ()
    downloads: int = 0
    budget_used: BudgetUsed = field(default_factory=BudgetUsed)
    budget_exceeded: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    interactive_notes: tuple[InteractiveNote, ...] = ()
    #: 旁路/终止原因（脱敏短串，如 "navigation:internal_target" /
    #: "time budget exhausted" / "renderer_exception"）；ok/partial 可为 None
    failure_reason: str | None = None

    def __post_init__(self) -> None:
        if self.status not in RENDER_STATUSES:
            raise ValueError(f"unknown render status: {self.status!r}")
        if self.downloads != 0:
            raise ValueError("渲染采集会话文件下载必须为 0")

    @property
    def obtained_views(self) -> tuple[RenderedView, ...]:
        return tuple(v for v in self.views if v.obtained)

    @property
    def missing_views(self) -> tuple[RenderedView, ...]:
        return tuple(v for v in self.views if not v.obtained)

    @property
    def has_content(self) -> bool:
        return any(v.obtained for v in self.views)

    def view(self, view_id: str) -> RenderedView | None:
        for v in self.views:
            if v.view_id == view_id:
                return v
        return None

    @classmethod
    def bypass(
        cls,
        status: str,
        url: str,
        renderer: str,
        *,
        reason: str,
        next_action: str | None = None,
    ) -> RenderResult:
        """构造零内容旁路结果（needs_client/needs_login 等；零假正文）。"""
        if status not in BYPASS_STATUSES:
            raise ValueError(f"bypass 状态必须是旁路类，得到 {status!r}")
        view = RenderedView(
            view_id="initial",
            discovered_via="default",
            obtained=False,
            missing_reason=reason,
            next_action=next_action,
        )
        return cls(
            status=status,
            url=url,
            renderer=renderer,
            enforcement=RendererEnforcement(False, False, False, False, False),
            views=(view,),
            failure_reason=reason,
        )
