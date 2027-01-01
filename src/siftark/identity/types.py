"""身份类型：CanonicalIdentity（与 catalog.resources 对齐）与 UrlIdentity（§3.6）。

四种 URL 存档形态中的本卡职责：``submitted_url → canonical_identity +
resolved_page_url``；``temporary_media_url`` 属于 P2 适配器，不在此处。

CanonicalIdentity.dedup_key() 返回 ``(platform, native_id, part_id)`` 三元组，
与 catalog.resources 的 ``UNIQUE(platform, native_id, part_id)`` 逐列对齐——
资源去重一律以 dedup_key() 为准，不以对象相等为准（extra 不参与去重）。
extra 只存身份必需项（集合 ID、sn、list 等），禁止携带 token/签名值；
token 剥离规则在 parsers 实现，本模块只做结构校验。

注意：实例不可哈希（extra 是 Mapping 视图）；需要哈希/字典键时用 dedup_key()。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from siftark.plugins import iter_platform_plugins

#: Core built-in OSS platforms. Optional platforms register via ``siftark.plugins``.
PLATFORMS: tuple[str, ...] = (
    "youtube",
    "web",
    "image",
)


def known_platforms() -> tuple[str, ...]:
    """Return built-in OSS platforms plus any installed ``PlatformPlugin`` IDs."""
    extras = tuple(p.id for p in iter_platform_plugins() if p.id not in PLATFORMS)
    return (*PLATFORMS, *extras)

#: 路由判定依据封闭集（R03-T03，判定规则见 identity.routes 模块 docstring）：
#: route_fragment=hash 承载页面路由（参与身份）；anchor=普通章节锚点（同页
#: 归并）；none=无 hash。UrlIdentity.route_basis 只取本集合内的值。
ROUTE_BASES: tuple[str, ...] = ("route_fragment", "anchor", "none")
#: ROUTE_BASES[0] 的具名引用（routes/parsers 复用，避免字面量漂移）。
ROUTE_FRAGMENT: str = ROUTE_BASES[0]


@dataclass(frozen=True)
class CanonicalIdentity:
    """规范身份：platform + native_id + part_id（+ 平台特有 extra）。"""

    platform: str
    native_id: str
    part_id: str | None
    extra: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        valid = known_platforms()
        if self.platform not in valid:
            raise ValueError(
                f"unknown platform {self.platform!r}; expected one of: {', '.join(valid)}"
            )
        if not isinstance(self.native_id, str) or not self.native_id:
            raise ValueError("native_id must be a non-empty string")
        if self.part_id is not None and (not isinstance(self.part_id, str) or not self.part_id):
            raise ValueError("part_id must be None or a non-empty string")
        frozen: dict[str, str] = {}
        for key, value in self.extra.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("extra keys and values must all be strings")
            frozen[key] = value
        # frozen dataclass 只锁属性赋值，不锁字典突变；统一冻成只读视图
        object.__setattr__(self, "extra", MappingProxyType(frozen))

    def dedup_key(self) -> tuple[str, str, str | None]:
        """与 catalog.resources 的 UNIQUE(platform, native_id, part_id) 对齐。"""
        return (self.platform, self.native_id, self.part_id)


@dataclass(frozen=True)
class UrlIdentity:
    """一次解析的结果。

    submitted_url：用户提交内容中提取出的第一个明确 http(s) URL（周围文案
    在提取时即丢弃，绝不当日志内容）；resolved_page_url：仅当发生短链展开
    时有值（展开链路的最终 URL，逐字记录展开结果），否则 None——未展开时
    规范化形态由 identity 表达，不重复存一份。

    R03-T03 起新增两个带默认值的字段（旧构造点零改动）：

    * ``route_basis``：hash 片段的路由判定依据（ROUTE_BASES 封闭集）。
      规范 URL 的记录口径：web 平台的 ``identity.native_id`` 即规范 URL
      （route_fragment 时含规范化后的路由 fragment）；平台 URL 的规范
      形态即 identity 三元组本身。
    * ``needs_review``：advisory 待复核位。True = 身份依赖路由 fragment——
      修复前同类 URL 会按「裸 URL 键」合并（见
      ``identity.routes.legacy_merged_identity``），若库内存在该旧键资源，
      其历史正文归属哪条路由需人工复核。本模块只给标记，不拆分不猜测。
    """

    submitted_url: str
    resolved_page_url: str | None
    identity: CanonicalIdentity
    route_basis: str = "none"
    needs_review: bool = False

    def __post_init__(self) -> None:
        if self.route_basis not in ROUTE_BASES:
            raise ValueError(
                f"unknown route_basis {self.route_basis!r}; expected one of: "
                f"{', '.join(ROUTE_BASES)}"
            )
