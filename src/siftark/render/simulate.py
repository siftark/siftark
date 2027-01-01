"""fixture 模拟渲染器（R03-T05 模拟路径）：零网络、零真实浏览器。

用途：以「基础 DOM + 各视图可见元数据」驱动渲染会话全链（GOAT 冻结
fixtures 的既定形态——manifest.dom_note：单 DOM 含全部表，隐藏表也在，
不必为其他视图另造 DOM）。**不是**生产渲染器：生产路径用
:mod:`siftark.render.remote`（本机浏览器探测，不可用→needs_client）。

可见性切换（按视图剪枝）：下游块提取器（extract）不识别 display:none/
class 切换，若把整页 DOM 直接交给提取器，隐藏视图的内容会混进默认
视图（「同价不同账仅 compare」即被破坏，且默认 tab 单视图即可凑满全部
表——恰是「只归档默认 tab 就标全文完整」的反模式）。因此每个视图的
DOM 是**可见内容剪枝后的 DOM**：

1. 按文档序枚举全部 ``<table>``，与视图清单的表数对齐（不一致=配置
   错误，直接报错，不猜测）；
2. 对每个共享 DOM 的视图（未提供 ``dom`` 覆盖），按其可见表集合找出
   「后代表集合恰等于该集合」的**最外层非根**容器元素（GOAT 形态即各
   ``div.ptab``）；当前视图保留自己的容器，其余视图的容器整棵剪除
   （非表内容一并剪掉，视图专属术语不串页）；
3. 剪枝后校验剩余表集合 == 该视图可见表集合（零虚构）。

已知边界（fixture 路径既定形态，配置错误如实报 ValueError 不猜测）：
共享 DOM 剪枝要求每个参与视图至少含一张表（无表视图无法用表集合定位
容器）；「内容 tab + 登录墙 tab」这类异质视图态请用 :class:`ViewSpec`
的 ``dom`` 覆盖直接给出各视图 DOM。

交互程序（计算器等）可经 :meth:`FakeRenderer.interactive_specs` 登记
说明：可见输入/结果 + 原页链接，不声称离线重现（数据口径/表格仍走
视图 DOM → 块）。
"""

from __future__ import annotations

import lxml.html

from siftark.render.result import RendererEnforcement, TableView
from siftark.render.session import RenderSession

__all__ = [
    "FakeRenderer",
    "ViewSpec",
    "prune_to_view",
    "visible_form_state",
]


class ViewSpec:
    """一个模拟视图的定义（fixture 元数据驱动）。

    - ``view_id`` / ``trigger``：视图 id 与触发器文案（首个视图 trigger
      为 None=默认视图）；
    - ``table_positions``：该视图**可见**表的文档序位置集合（0 基）；
    - ``visible_tables``：可见表清单（id+行数，展示用，行数 volatile）；
    - ``text``：该视图可见正文文本（bodyText 形态；None=只用 DOM）；
    - ``dom``：该视图的 DOM 覆盖（异质视图态直接给出该视图 DOM，如
      登录墙 tab；None=参与共享 DOM 的可见性剪枝）。
    """

    __slots__ = ("view_id", "trigger", "table_positions", "visible_tables", "text", "dom")

    def __init__(
        self,
        view_id: str,
        *,
        trigger: str | None,
        table_positions: frozenset[int] | set[int],
        visible_tables: tuple[TableView, ...] = (),
        text: str | None = None,
        dom: str | None = None,
    ) -> None:
        self.view_id = view_id
        self.trigger = trigger
        self.table_positions = frozenset(table_positions)
        self.visible_tables = visible_tables
        self.text = text
        self.dom = dom


def _table_positions_under(el, index: dict) -> frozenset[int]:
    return frozenset(i for i, t in index.items() if t in el.iter("table"))


def _container_for(root, index: dict, positions: frozenset[int]):
    """「后代表集合恰等于 positions」的最外层**非根**元素（文档序先到=最外层）。

    根元素对任何「全表视图」都会命中（整页即该视图），不可作剪枝单元；
    空集合命中任何无表元素（无法定位无表视图容器）——两种都视为配置
    错误（ValueError），不猜测。
    """
    if not positions:
        raise ValueError("共享 DOM 剪枝要求每个参与视图至少含一张表（无表视图请用 dom 覆盖）")
    for el in root.iter():
        if not isinstance(el.tag, str) or el is root:
            continue
        if _table_positions_under(el, index) == positions:
            return el
    raise ValueError(f"无法定位表集合 {sorted(positions)} 的视图容器（fixture 配置错误）")


def prune_to_view(
    base_html: str,
    keep_positions: frozenset[int] | set[int],
    other_position_sets: list[frozenset[int] | set[int]],
    *,
    total_tables: int,
) -> str:
    """基础 DOM → 只保留 keep_positions 视图的剪枝 DOM（序列化 HTML）。

    :param base_html: 基础 DOM（含全部视图内容，如 goat/dom-initial.html）
    :param keep_positions: 当前视图可见表的文档序位置集合
    :param other_position_sets: 其余各视图的可见表位置集合（其容器整棵剪除）
    :param total_tables: 全部表数（与 DOM 实测对齐，防 fixture 配错）
    :raises ValueError: 表数不对齐或容器定位失败（配置错误如实暴露）
    """
    root = lxml.html.fromstring(base_html)
    tables = root.xpath("//table")
    if len(tables) != total_tables:
        raise ValueError(
            f"fixture 表数不对齐：DOM 实测 {len(tables)} 张，清单声明 {total_tables} 张"
        )
    index = {i: t for i, t in enumerate(tables)}
    keep = frozenset(keep_positions)
    for other in other_position_sets:
        other = frozenset(other)
        if other == keep:
            continue
        container = _container_for(root, index, other)
        if container is None:
            raise ValueError(f"无法定位表集合 {sorted(other)} 的视图容器（fixture 配置错误）")
        container.drop_tree()
    live = set(root.xpath("//table"))
    expected = {index[i] for i in keep}
    if live != expected:
        raise ValueError(
            f"剪枝后表集合不符：期望 {sorted(keep)} 个位置，实得 {len(live)} 张（fixture 配置错误）"
        )
    markup = lxml.html.tostring(root, encoding="unicode")
    doctype = "<!DOCTYPE html>\n" if base_html.lstrip().lower().startswith("<!doctype") else ""
    return doctype + markup


def visible_form_state(html: str) -> tuple[tuple[str, str], ...]:
    """从 DOM 提取可见表单状态（(控件标识, 值)；计算器类页面的可见输入）。

    只读 DOM 属性（value/selected option 文本），不执行任何脚本；控件
    标识取 name > id > type 序号。值是渲染时刻的可见状态，不声称可重现
    程序行为。
    """
    root = lxml.html.fromstring(html)
    state: list[tuple[str, str]] = []
    seq = 0
    for el in root.iter("input", "select", "textarea"):
        if not isinstance(el.tag, str):
            continue
        tag = el.tag.lower()
        if tag == "input" and (el.get("type") or "").lower() in ("hidden", "submit", "button"):
            continue
        name = el.get("name") or el.get("id") or f"{tag}-{seq}"
        seq += 1
        if tag == "select":
            chosen = el.xpath(".//option[@selected]")
            value = chosen[0].text_content().strip() if chosen else ""
        elif tag == "textarea":
            value = el.text_content().strip()
        else:
            value = el.get("value") or ""
        state.append((name, value))
    return tuple(state)


class FakeRenderer:
    """fixture 模拟渲染器：按视图切换 DOM 可见性，驱动受闸会话全链。

    构造后交 :func:`siftark.render.render_page` 使用；渲染过程：
    首视图 ``emit_view(discovered_via="default")`` → 其余视图经
    ``activate_view``（动作筛查：提交/登录/付费/下载触发器被会话拒）→
    ``emit_view(discovered_via="tab_button:<trigger>")``。可注入子资源/
    弹窗/下载尝试与滚动次数，用于攻击矩阵与预算测试。

    本渲染器零网络零浏览器：其 enforcement 声明为全闸门（一切"请求"
    只能经会话发生，会话即闸门）——这是模拟路径的语义，不代表真实
    浏览器路径已验证。
    """

    def __init__(
        self,
        *,
        base_html: str,
        views: list[ViewSpec],
        total_tables: int,
        scrolls_per_view: int = 0,
        subresources: tuple[str, ...] = (),
        popups: tuple[str, ...] = (),
        downloads: tuple[str, ...] = (),
        interactive_specs: dict[str, tuple[str, tuple[str, ...], tuple[str, ...]]] | None = None,
        redirect_to: str | None = None,
        navigate_override: str | None = None,
        crash_after_first_view: bool = False,
    ) -> None:
        self.name = "fixture-sim"
        self.base_html = base_html
        self.views = views
        self.total_tables = total_tables
        self.scrolls_per_view = scrolls_per_view
        self.subresources = subresources
        self.popups = popups
        self.downloads = downloads
        #: view_id → (说明, 可见输入, 可见结果)；计算器类视图的归档说明
        self.interactive_specs = interactive_specs or {}
        self.redirect_to = redirect_to
        self.navigate_override = navigate_override
        self.crash_after_first_view = crash_after_first_view

    def enforcement(self) -> RendererEnforcement:
        return RendererEnforcement.full()

    def _dom_for(self, spec: ViewSpec) -> str:
        if spec.dom is not None:
            return spec.dom  # 异质视图态：直接用该视图 DOM
        others = [
            v.table_positions
            for v in self.views
            if v.view_id != spec.view_id and v.dom is None
        ]
        return prune_to_view(
            self.base_html, spec.table_positions, others, total_tables=self.total_tables
        )

    def render(self, url: str, session: RenderSession) -> None:
        session.navigate(self.navigate_override or url)
        if self.redirect_to is not None:
            session.follow_redirect(url, self.redirect_to)
        for spec in self.views:
            if spec.trigger is not None and not session.activate_view(spec.view_id, spec.trigger):
                continue  # 会话已按 action_not_permitted 记 missing
            for _ in range(self.scrolls_per_view):
                session.scroll()
            discovered_via = "default" if spec.trigger is None else f"tab_button:{spec.trigger}"
            session.emit_view(
                spec.view_id,
                discovered_via,
                dom=self._dom_for(spec),
                text=spec.text,
                visible_tables=spec.visible_tables,
                scrolls_used=self.scrolls_per_view,
            )
            note = self.interactive_specs.get(spec.view_id)
            if note is not None:
                description, inputs, results = note
                session.record_interactive(
                    spec.view_id, description, inputs=inputs, results=results
                )
            if spec.trigger is None and self.crash_after_first_view:
                raise RuntimeError("模拟渲染器注入崩溃（测试用）")
        for sub in self.subresources:
            session.load_subresource(sub)
        for popup in self.popups:
            session.open_popup(popup)
        for dl in self.downloads:
            session.start_download(dl)
