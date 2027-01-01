"""导出选择范围模型（R03-T21）：ExportScope 三形态 + 有界解析。

三形态（契约 §6 ``scope(资源/专题/capture 集)``，可单选可并集）：

- ``resource_ids``：按资源选（capture 用默认选择器 R02 语义）；
- ``capture_ids``：按 capture 显式选（历史 capture 允许——导出该版本）；
- ``topic_id``：按专题选。T20 专题模块未并线，本形态经注入的
  ``topic_resolver: Callable[[str], tuple[str, ...]]``（topic_id → 资源 id
  元组）适配；**缺省未注入时该形态直接 ValueError**（宁拒不猜）。

有界（执行包 R03-T21）：解析后的去重资源数上限
:data:`MAX_EXPORT_RESOURCES`（200）；超出 ValueError，消息含建议分批。
未知 resource/capture id **不报错**：进入 ``unknown`` 清单，由
build_bundle 落进 ``missing_report``（如实「被排除+原因」，契约 §6）。

本模块只读 catalog（capture → resource 归属查询）；零网络零凭证。
SQL 纪律：单行字面量 + ``?`` 绑定。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

__all__ = [
    "MAX_EXPORT_RESOURCES",
    "ExportScope",
    "ResolvedScope",
    "UnknownRef",
]

#: 单次导出的去重资源数上限（执行包 T21：有界导出；超出建议分批）
MAX_EXPORT_RESOURCES = 200

#: topic 形态的适配接口：topic_id → 资源 id 元组（T20 模块并线前由接线方注入）
TopicResolver = Callable[[str], tuple[str, ...]]

_SQL_CAPTURE_RESOURCE = "SELECT resource_id FROM captures WHERE capture_id=?"  # noqa: E501
_SQL_RESOURCE_EXISTS = "SELECT 1 FROM resources WHERE resource_id=?"


@dataclass(frozen=True, slots=True)
class UnknownRef:
    """scope 中无法解析的 id（如实进 missing_report，不静默吞掉）。

    ``kind`` ∈ ``{'resource', 'capture', 'topic'}``；``reason`` 为人读原因。
    """

    kind: str
    ref: str
    reason: str


@dataclass(frozen=True, slots=True)
class ResolvedScope:
    """解析后的导出范围（供 build_bundle 消费）。

    - ``kind``：``'resources' | 'captures' | 'topic'``——三种形态**同时**
      提供时归并进 ``'resources'``（capture 显式项以 ``explicit_captures``
      保留其指定版本）；
    - ``resource_ids``：去重保序的资源清单（resource 形态 → topic 形态
      追加）；``explicit_captures``：rid → 显式 capture_id（capture 形态
      覆盖同资源的默认选择）；
    - ``unknown``：无法解析的 id 清单（进 missing_report）；
    - ``description``：题头用的人读范围描述（幂等、无绝对路径）。
    """

    kind: str
    resource_ids: tuple[str, ...]
    explicit_captures: dict[str, str] = field(default_factory=dict)
    topic_id: str | None = None
    topic_title: str | None = None
    unknown: tuple[UnknownRef, ...] = ()
    description: str = ""


def _clean_ids(values: Iterable[str] | None, *, label: str) -> tuple[str, ...]:
    """id 序列归一：strip、去空、保序去重；元素必须全是 str。"""
    if values is None:
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            msg = f"{label} 的元素必须是字符串，收到 {value!r}"
            raise ValueError(msg)
        text = value.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class ExportScope:
    """导出选择范围（三形态单选或并集；构造期校验 + :meth:`resolve` 解析）。

    - 三形态全空 → ValueError（空范围不导出，不猜「全部」）；
    - ``topic_id`` 提供而 ``topic_resolver`` 未注入 → ValueError（T20
      未并线，该形态无解析器，宁拒不猜）；
    - :meth:`resolve` 后去重资源数 > :data:`MAX_EXPORT_RESOURCES` →
      ValueError（消息含建议分批）。
    """

    resource_ids: tuple[str, ...] | list[str] | None = None
    capture_ids: tuple[str, ...] | list[str] | None = None
    topic_id: str | None = None
    topic_resolver: TopicResolver | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "resource_ids", _clean_ids(self.resource_ids, label="resource_ids")
        )
        object.__setattr__(
            self, "capture_ids", _clean_ids(self.capture_ids, label="capture_ids")
        )
        if self.topic_id is not None:
            topic = self.topic_id.strip()
            object.__setattr__(self, "topic_id", topic or None)
        if not self.resource_ids and not self.capture_ids and self.topic_id is None:
            msg = "导出范围不能为空：提供 resource_ids / capture_ids / topic_id 之一"
            raise ValueError(msg)
        if self.topic_id is not None and self.topic_resolver is None:
            msg = (
                "topic 形态需要注入 topic_resolver（T20 专题模块未并线；"
                "接线方提供 topic_id → 资源 id 元组的解析函数）"
            )
            raise ValueError(msg)

    def resolve(self, conn: sqlite3.Connection) -> ResolvedScope:
        """解析为去重资源清单 + 显式 capture 映射 + 未知 id 清单。

        未知 resource/capture 不报错（进 ``unknown``，由 missing_report
        如实报告）；capture 形态的资源与 resource 形态重复时合并，显式
        capture 优先作为该资源的导出版本。
        """
        unknown: list[UnknownRef] = []
        order: list[str] = []
        explicit: dict[str, str] = {}

        def add_resource(rid: str) -> None:
            if rid not in explicit and rid not in order:
                order.append(rid)

        for rid in self.resource_ids or ():
            if conn.execute(_SQL_RESOURCE_EXISTS, (rid,)).fetchone() is None:
                unknown.append(UnknownRef("resource", rid, "resource 不存在（已排除）"))
                continue
            add_resource(rid)

        for cid in self.capture_ids or ():
            row = conn.execute(_SQL_CAPTURE_RESOURCE, (cid,)).fetchone()
            if row is None:
                unknown.append(UnknownRef("capture", cid, "capture 不存在（已排除）"))
                continue
            rid = str(row["resource_id"])
            add_resource(rid)
            explicit[rid] = cid  # 显式版本覆盖（同资源后指的 capture 生效）

        topic_rids: tuple[str, ...] = ()
        if self.topic_id is not None:
            assert self.topic_resolver is not None  # __post_init__ 已保证
            try:
                topic_rids = self.topic_resolver(self.topic_id)
            except LookupError as exc:
                unknown.append(
                    UnknownRef("topic", self.topic_id, f"专题不存在（已排除：{exc}）")
                )
                topic_rids = ()
            for rid in topic_rids:
                if conn.execute(_SQL_RESOURCE_EXISTS, (rid,)).fetchone() is None:
                    unknown.append(
                        UnknownRef("resource", rid, "专题成员 resource 不存在（已排除）")
                    )
                    continue
                add_resource(rid)

        if len(order) > MAX_EXPORT_RESOURCES:
            msg = (
                f"导出范围含 {len(order)} 个资源，超出上限 {MAX_EXPORT_RESOURCES}；"
                "建议按 resource_ids/capture_ids 分批导出（每批 ≤ "
                f"{MAX_EXPORT_RESOURCES} 资源）"
            )
            raise ValueError(msg)

        kind = "resources"
        if not self.resource_ids and not self.capture_ids and self.topic_id is not None:
            kind = "topic"
        elif not self.resource_ids and not self.topic_id and self.capture_ids:
            kind = "captures"
        description = self._describe(len(order))
        return ResolvedScope(
            kind=kind,
            resource_ids=tuple(order),
            explicit_captures=explicit,
            topic_id=self.topic_id,
            topic_title=None,
            unknown=tuple(unknown),
            description=description,
        )

    def _describe(self, count: int) -> str:
        """题头范围描述（确定性文本；id 只取前 8 位摘要，避免题头变成 id 清单）。"""
        parts: list[str] = []
        if self.resource_ids:
            parts.append(f"资源 {len(self.resource_ids)} 个")
        if self.capture_ids:
            parts.append(f"capture {len(self.capture_ids)} 个")
        if self.topic_id is not None:
            parts.append(f"专题 {self.topic_id[:8]}…")
        return f"共 {count} 个资源（" + " + ".join(parts) + "）"
