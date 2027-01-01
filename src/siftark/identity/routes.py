"""hash 片段路由判定（R03-T03）。

判定规则（契约层面自洽的依据，写入注释即本模块的规范）：单页应用的
客户端路由器把「页面路由」放进 URL hash（``#/articles/alpha``、旧式
hashbang ``#!/articles/alpha``）；普通章节锚点是页内元素 id
（``#chapter-1``、``#t=90``），不含路径段分隔。因此——

* ``#`` 后首字符为 ``/``，或 fragment 含路径段分隔 ``/``
  → **路由 fragment**：承载页面身份，参与去重键（两条不同路由 = 两个
  资源，修复 frozen_bug ``same_identity=true`` 反例）；
* 其余非空 fragment → **普通锚点**：同页归并（不膨胀收藏）；
* 无 fragment → none。

路由 fragment 的规范化沿用主 URL 的身份口径（见 normalize 模块）：
空段折叠（重复/尾斜杠）、逐段百分号编码归一（大写、未编码非 ASCII
补码）、fragment 内查询剥追踪参数（保守清单、保序）。保守边界：
hashbang 的 ``!`` 段原样保留——``#!/a`` 与 ``#/a`` 是否同一路由属应用
约定，本模块不猜测。

旧数据兼容：修复前路由 fragment 被一律剥离，两条路由会合并到「裸 URL
键」上。``legacy_merged_identity`` 给出该旧键（别名表建议），供调用方
保留旧 ID/引用并标记待复核；本模块不做拆分写回，也不猜测历史正文属于
哪条路由。
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode

from siftark.identity.normalize import canonical_path, is_tracking_param
from siftark.identity.types import ROUTE_FRAGMENT, CanonicalIdentity

__all__ = [
    "ROUTE_FRAGMENT",
    "classify_fragment",
    "legacy_merged_identity",
    "normalize_route_fragment",
]


def classify_fragment(fragment: str) -> str:
    """判定 hash 片段性质：``route_fragment`` | ``anchor`` | ``none``。

    :param fragment: ``urlsplit().fragment``（不含前导 ``#``）
    """
    if not fragment:
        return "none"
    if fragment.startswith("/") or "/" in fragment:
        return ROUTE_FRAGMENT
    return "anchor"


def normalize_route_fragment(fragment: str) -> str:
    """路由 fragment → 规范形态（不含前导 ``#``，供 urlunsplit 拼 URL）。

    路径段走 ``canonical_path``（空段折叠 + 百分号归一，恒补前导 ``/``）；
    ``?`` 后按保守追踪清单剥参数、保序、空值保留——与主查询同一口径。
    """
    frag_path, _, frag_query = fragment.partition("?")
    path = canonical_path(frag_path)
    kept = [
        (name, value)
        for name, value in parse_qsl(frag_query, keep_blank_values=True)
        if not is_tracking_param(name)
    ]
    query = urlencode(kept) if kept else ""
    return f"{path}?{query}" if query else path


def legacy_merged_identity(identity: CanonicalIdentity) -> CanonicalIdentity | None:
    """路由 fragment 身份 → 修复前的旧合并键（fragment 剥离形态）。

    仅 web 平台且 native_id 含路由分隔 ``#`` 时返回；否则 None（普通
    锚点/无 fragment/平台身份没有「旧合并另一形态」）。返回值仅供调用方
    做别名表与旧 ID 保留——不触发任何拆分写回，历史正文归属不猜测。
    """
    if identity.platform != "web":
        return None
    native_id = identity.native_id
    if "#" not in native_id:
        return None
    return CanonicalIdentity("web", native_id.split("#", 1)[0] or "/", None)
