"""阅读导航：章节目录、有界分页读取、邻接上下文与历史定位（R03-T11，
契约 §4.1/§4.2/§4.4/§8 预算）。

命中片段 → 所属章节继续读；历史引用不跳新版。四个纯读入口（orchestrator/
webui/MCP 的接线归主控，本模块不写库、不开事务、零 HTML 拼接）：

- :func:`outline`：当前集合 blocks → 分节目录（section 路径树 + 扁平计数；
  空正文 → 空目录，不是异常）。
- :func:`read_range`：按 ord 有界分页读取当前集合块（``limit`` ≤50；
  ``start_doc_id`` ± ``before``/``after`` 邻接 ≤10 块/侧——契约 §8）。
- :func:`adjacent`：任意 doc_id（**含历史集合**）在其**所属集合**内的上下文
  导航——历史版本内导航，不混入当前集合；不存在 → LookupError。
- :func:`span_detail`：单 span 详情 = 既有 ``SpanResult`` 字段全保留 +
  section/anchor/origin/kind/meta/end_ms/timecode_precision/current
  {bool, revision}（契约 §4.1 read_source_span 响应超集）。

历史定位纪律（契约 §4.4，端到端测试锁死）：

- ``read_range`` 只读**当前集合**（``CURRENT_DOCS_CONDITION_TEXT`` 逐字内联，
  与 indexing/derivations 同一语义）；``start_doc_id`` 解析到历史块时**不回退**
  最新 capture，LookupError 如实说明并指向 :func:`adjacent`；
- ``adjacent``/``span_detail`` 经 :func:`siftark.service.derivations.resolve_doc`
  按主键直读任意集合；``current=False`` 的一切读取响应带 ``current=False``、
  ``revision=N`` 与「历史版本」注记（version_note）。

安全模型（R03-T16 阅读侧前置）：块 ``text``/``meta`` 一律以**数据形态**原样
返回（raw text 直出，逐字相等），本模块不做任何转义、拼接或 HTML 构造——
渲染转义归 webui（reader.render_markdown_safe + sanitize_html）。

预算（契约 §8 冻结）：正文块分页默认 20 / 上限 50；邻接默认 3 / 上限 10 块
每侧；越界入参 ValueError（与 search.retrieval 的 limit 校验同形态——不静默
夹取，失败如实）。

SQL 纪律（Mimosa 闸门）：全部单行字面量 + 参数绑定；错误消息脱敏（只含
id 前缀与类别，不携带正文/凭证）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from siftark.contracts import ResolvedDoc, effective_content_origin
from siftark.contracts.records import document_metadata
from siftark.service.derivations import resolve_doc

__all__ = [
    "AdjacentPage",
    "DEFAULT_READ_LIMIT",
    "MAX_ADJACENT_PER_SIDE",
    "MAX_READ_LIMIT",
    "Outline",
    "OutlineSection",
    "Page",
    "ReaderBlock",
    "SpanDetail",
    "adjacent",
    "outline",
    "read_range",
    "span_detail",
    "validate_read_window",
]

#: 正文块分页默认值（契约 §8：MCP 正文块分页默认 20/上限 50）
DEFAULT_READ_LIMIT = 20

#: 正文块分页上限（契约 §8 硬约束）
MAX_READ_LIMIT = 50

#: 邻接读取每侧上限（契约 §8：邻接 ≤10 块/侧）
MAX_ADJACENT_PER_SIDE = 10

#: 错误消息里 id 的展示前缀长度（脱敏：前 8 位 + 省略号，不泄正文）
_ID_PREFIX_LEN = 8


# ---------------------------------------------------------------------------
# 返回类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReaderBlock:
    """一个正文块的完整读取形态（§4.4 片段统一携带字段的块级全集）。

    - ``section``：章节路径（外→内，documents.section JSON 解析态）；
    - ``meta``：块 meta 解析态（table_row→headers、code_block→language、
      时间码块→timecode_precision/truncated_chars——表格/代码上下文展开
      的消费端数据面）；
    - ``text``：**原始文本逐字返回**（数据形态，渲染转义归 webui）；
    - ``current``/``revision``：该块所属集合是否当前集合及其 revision
      （legacy NULL 集合 revision=None）；
    - ``submitted_url``/``captured_at``：块级 provenance（§4.4 统一携带）。
    """

    doc_id: str
    capture_id: str
    resource_id: str
    ord: int | None
    kind: str
    origin: str
    section: tuple[str, ...]
    anchor: str | None
    meta: dict
    start_ms: int | None
    end_ms: int | None
    timecode_precision: str | None
    text: str
    submitted_url: str
    captured_at: str
    current: bool
    revision: int | None


@dataclass(frozen=True, slots=True)
class OutlineSection:
    """目录树节点（契约 §4.2 read_capture_outline 的 sections 条目超集）。

    - ``block_count``：直接属于本节（section 路径精确等于本节）的块数；
    - ``subtree_block_count``：含全部子节的块数（消费端二选一展示）；
    - ``kinds``：直接块的 kind → 计数（键序稳定）；
    - ``first_doc_id``/``first_anchor``：本节**子树**首个块的定位
      （跳转锚点——父节点的首块在首个子节内也成立）；
    - 同名章节在文中重复出现时合并为一个节点（first_* 取首次出现；
      read_range 的 section 过滤覆盖全部出现处）。
    """

    title: str
    path: tuple[str, ...]
    first_doc_id: str
    first_anchor: str | None
    block_count: int
    subtree_block_count: int
    kinds: dict[str, int]
    children: tuple[OutlineSection, ...] = ()


@dataclass(frozen=True, slots=True)
class Outline:
    """``outline`` 的返回：分节目录 + 扁平计数。

    空正文（或当前集合为空）→ ``sections=()``、``flat_blocks_count=0``，
    不是异常；无章节信息的正文块只计入 ``flat_blocks_count``。
    """

    resource_id: str
    capture_id: str
    sections: tuple[OutlineSection, ...]
    flat_blocks_count: int


@dataclass(frozen=True, slots=True)
class Page:
    """``read_range`` 的返回：一页当前集合块 + 分页导航素材。

    - ``total``：分页前满足过滤范围（当前集合 [+ section 前缀]）的总块数；
    - ``has_more``/``next_start_doc_id``：范围内本页之后还有块时给出
      下一页的 ``start_doc_id``（含起点语义，直接回传即可续读）；
    - 邻接窗口模式（before/after>0）同样给出窗口之后的续读锚点。
    """

    resource_id: str
    capture_id: str
    blocks: tuple[ReaderBlock, ...]
    total: int
    has_more: bool
    next_start_doc_id: str | None


@dataclass(frozen=True, slots=True)
class AdjacentPage:
    """``adjacent`` 的返回：doc_id 所属集合内的有界上下文窗口。

    ``blocks`` 按 ord 序含锚块自身；``anchor_index`` 是锚块在 ``blocks``
    中的位置（首尾有界：锚在集合边缘时窗口自然收窄，绝不负索引）。
    ``current``/``revision``/``version_note`` 描述锚块所属集合——历史
    集合（current=False）时整窗都是历史内容。
    """

    resource_id: str
    capture_id: str
    anchor_doc_id: str
    anchor_index: int
    blocks: tuple[ReaderBlock, ...]
    current: bool
    revision: int | None
    version_note: str | None


@dataclass(frozen=True, slots=True)
class SpanDetail:
    """``span_detail`` 的返回：既有 ``orchestrator.SpanResult`` 字段全保留
    （doc_id/text/resource_id/capture_id/start_ms/ord/provenance）+ 契约
    §4.1 read_source_span 响应扩展字段的超集形态。

    - ``provenance``：adapter/adapter_revision（旧字段不动）+ submitted_url/
      captured_at（§4.4 统一携带，新增键不影响旧消费端）；
    - ``meta``：解析态 dict（含 headers/language/timecode_precision 等）；
    - ``current``/``revision``/``version_note``：历史集合注明「历史版本
      （revision N），当前内容可能不同」（契约 §4.4）。
    """

    doc_id: str
    text: str
    resource_id: str
    capture_id: str
    start_ms: int | None
    ord: int | None
    provenance: dict[str, str | None]
    section: tuple[str, ...]
    anchor: str | None
    origin: str
    kind: str
    meta: dict
    end_ms: int | None
    timecode_precision: str | None
    current: bool
    revision: int | None
    version_note: str | None


# ---------------------------------------------------------------------------
# 内部工具：解析/脱敏/取数
# ---------------------------------------------------------------------------


def _id_prefix(value: str) -> str:
    """错误消息用的 id 展示前缀（前 8 位 + …；脱敏，不携带正文）。"""
    return f"{value[:_ID_PREFIX_LEN]}…"


def _normalize_kind(raw: str | None) -> str:
    """documents.kind 读取口径：NULL/空 = legacy paragraph（契约 §2.1）。"""
    return raw if raw else "paragraph"


def _parse_section(raw: str | None) -> tuple[str, ...]:
    """documents.section JSON → 章节路径元组（外→内）。

    宽容降级：NULL/空 → ``()``；解析失败或形态非法（非字符串数组）→
    ``()``——写入侧（indexing._section_json）只产合法形态，此处降级只
    防御库文件损坏，不让单块脏数据炸掉整页阅读（降级块计入 flat 计数）。
    """
    if not raw:
        return ()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        return ()
    return tuple(data)


def _timecode_precision(meta: dict) -> str | None:
    """meta.timecode_precision 的读取口径（非字符串值视为缺失）。"""
    value = meta.get("timecode_precision")
    return value if isinstance(value, str) else None


def _version_note(current: bool, revision: int | None) -> str | None:
    """历史注记（契约 §4.4 固定文案）；当前集合 → None。"""
    if current:
        return None
    label = "未知" if revision is None else str(revision)
    return f"历史版本（revision {label}），当前内容可能不同"


def _section_param_to_path(section: str | Sequence[str]) -> tuple[str, ...]:
    """read_range 的 section 入参 → 章节路径元组。

    - 序列（tuple/list）→ 直接取（元素必须全为 str）；
    - 字符串 → 先按 JSON 数组解析（outline 序列化形态），失败则视为
      单层章节名（``"第一章"`` ≡ ``("第一章",)``）；
    - 空路径/空串/空数组 → ValueError（无过滤请传 None，不传空占位）。
    """
    if isinstance(section, str):
        if not section:
            msg = "section 不能是空字符串（无过滤请传 None）"
            raise ValueError(msg)
        try:
            data = json.loads(section)
        except ValueError:
            data = None
        if isinstance(data, list) and data:
            section = data
        elif data == []:
            msg = "section 不能是空数组（无过滤请传 None）"
            raise ValueError(msg)
        else:
            return (section,)
    items = tuple(section)
    if not items:
        msg = "section 不能为空（无过滤请传 None）"
        raise ValueError(msg)
    for item in items:
        if not isinstance(item, str) or not item:
            msg = f"section 路径元素必须是非空字符串，收到 {item!r}"
            raise ValueError(msg)
    return items


def _capture_row(conn: sqlite3.Connection, capture_id: str) -> sqlite3.Row:
    """capture 行（含 provenance 列）；不存在 → LookupError（前缀脱敏）。"""
    sql = "SELECT capture_id, resource_id, submitted_url, captured_at, adapter, adapter_revision FROM captures WHERE capture_id=?"  # noqa: E501
    row = conn.execute(sql, (capture_id,)).fetchone()
    if row is None:
        msg = f"capture 不存在: {_id_prefix(capture_id)}"
        raise LookupError(msg)
    return row


def _current_revision(conn: sqlite3.Connection, capture_id: str) -> int | None:
    """当前 extraction 集合的 revision（legacy NULL 集合 → None）。"""
    sql = "SELECT revision FROM derived_sets WHERE capture_id=? AND kind='extraction' AND is_current=1"  # noqa: E501
    row = conn.execute(sql, (capture_id,)).fetchone()
    return None if row is None else int(row["revision"])


def _safe_submitted_url(value: str | None) -> str:
    # Lazy import avoids package __init__ cycle: export.__init__ -> service -> reader_nav.
    from siftark.export.public_text import sanitize_url_for_display

    return sanitize_url_for_display(value) or ""


def _row_to_block(
    row: sqlite3.Row, capture: sqlite3.Row, *, current: bool, revision: int | None
) -> ReaderBlock:
    """documents 行 + capture 行 → ReaderBlock（全字段 + provenance）。"""
    meta = document_metadata(row["meta"])
    return ReaderBlock(
        doc_id=row["doc_id"],
        capture_id=capture["capture_id"],
        resource_id=capture["resource_id"],
        ord=row["ord"],
        kind=_normalize_kind(row["kind"]),
        origin=effective_content_origin(row["origin"]),
        section=_parse_section(row["section"]),
        anchor=row["anchor"],
        meta=meta,
        start_ms=row["start_ms"],
        end_ms=row["end_ms"],
        timecode_precision=_timecode_precision(meta),
        text=row["text"],
        submitted_url=_safe_submitted_url(capture["submitted_url"]),
        captured_at=capture["captured_at"],
        current=current,
        revision=revision,
    )


#: 当前集合行（块全字段），排序与 indexing.summary_input_blocks 逐字一致
#: （P11：按序拼接全文必须与写入序列一致——NULL ord 在前，doc_id 平局锚）
_SQL_CURRENT_BLOCKS = "SELECT doc_id, ord, kind, origin, section, anchor, meta, start_ms, end_ms, text FROM documents WHERE capture_id=? AND (documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1)) ORDER BY documents.ord IS NULL, documents.ord, documents.doc_id"  # noqa: E501

#: 指定集合行（derivation_id IS ? 为 NULL 安全比较：历史集合/legacy NULL
#: 集合各自成窗，绝不混入当前集合）
_SQL_SET_BLOCKS = "SELECT doc_id, ord, kind, origin, section, anchor, meta, start_ms, end_ms, text, derivation_id FROM documents WHERE capture_id=? AND derivation_id IS ? ORDER BY documents.ord IS NULL, documents.ord, documents.doc_id"  # noqa: E501


def _current_blocks(conn: sqlite3.Connection, capture_id: str) -> list[sqlite3.Row]:
    return conn.execute(_SQL_CURRENT_BLOCKS, (capture_id,)).fetchall()


# ---------------------------------------------------------------------------
# outline：当前集合 → 分节目录
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _SectionAcc:
    """建树期累积器（first_* 首现即定，kinds/count 只累计直接块）。"""

    first_doc_id: str | None = None
    first_anchor: str | None = None
    count: int = 0
    kinds: dict[str, int] = field(default_factory=dict)


def outline(conn: sqlite3.Connection, capture_id: str) -> Outline:
    """当前集合 blocks → 分节目录（契约 §4.2 read_capture_outline 供给端）。

    - 树按 section 路径构建（章节路径外→内；每节点带直接块计数/kind 计数/
      子树首块 doc_id+anchor，父节点子树计数后序累加）；
    - 无章节信息的正文块只计入 ``flat_blocks_count``；
    - 空正文/当前集合为空 → 空目录（``sections=()``），不是异常；
    - **只读当前集合**——重抓重建后的目录只含新集合块（历史块不出现）。

    :raises LookupError: capture_id 不存在（消息只含 id 前缀）
    """
    capture = _capture_row(conn, capture_id)
    rows = _current_blocks(conn, capture_id)
    nodes: dict[tuple[str, ...], _SectionAcc] = {}
    for row in rows:
        path = _parse_section(row["section"])
        if not path:
            continue
        for depth in range(1, len(path) + 1):
            prefix = path[:depth]
            node = nodes.setdefault(prefix, _SectionAcc())
            if node.first_doc_id is None:
                node.first_doc_id = row["doc_id"]
                node.first_anchor = row["anchor"]
        leaf = nodes[path]
        leaf.count += 1
        kind = _normalize_kind(row["kind"])
        leaf.kinds[kind] = leaf.kinds.get(kind, 0) + 1

    def build(path: tuple[str, ...]) -> OutlineSection:
        acc = nodes[path]
        children = [
            build(child) for child in nodes if len(child) == len(path) + 1 and child[:-1] == path
        ]  # noqa: E501
        subtree = acc.count + sum(c.subtree_block_count for c in children)
        return OutlineSection(
            title=path[-1],
            path=path,
            first_doc_id=acc.first_doc_id or "",
            first_anchor=acc.first_anchor,
            block_count=acc.count,
            subtree_block_count=subtree,
            kinds={k: acc.kinds[k] for k in sorted(acc.kinds)},
            children=tuple(children),
        )

    roots = tuple(build(path) for path in nodes if len(path) == 1)
    return Outline(
        resource_id=capture["resource_id"],
        capture_id=capture["capture_id"],
        sections=roots,
        flat_blocks_count=len(rows),
    )


# ---------------------------------------------------------------------------
# read_range：当前集合有界分页 / 邻接窗口
# ---------------------------------------------------------------------------


def validate_read_window(limit: int, before: int, after: int) -> None:
    """校验阅读窗口预算，在解析游标、锚点和资源之前按参数顺序报错。"""
    bad = isinstance(limit, bool) or not isinstance(limit, int)
    if bad or limit < 1 or limit > MAX_READ_LIMIT:
        msg = f"limit 必须是 1..{MAX_READ_LIMIT} 的整数，收到 {limit!r}"
        raise ValueError(msg)
    _validate_side("before", before)
    _validate_side("after", after)


def _validate_side(name: str, value: int) -> None:
    bad = isinstance(value, bool) or not isinstance(value, int)
    if bad or value < 0 or value > MAX_ADJACENT_PER_SIDE:
        msg = f"{name} 必须是 0..{MAX_ADJACENT_PER_SIDE} 的整数，收到 {value!r}"
        raise ValueError(msg)


def _locate_anchor(
    conn: sqlite3.Connection,
    capture_id: str,
    start_doc_id: str,
    rows: list[sqlite3.Row],
) -> int:
    """start_doc_id 在（可能已过滤的）当前集合行序列中的下标。

    失败如实分类（不回退最新 capture，不静默从头读）：

    - 不存在 → LookupError（前缀脱敏）；
    - 属于其他 capture / 其他资源 → LookupError（跨 capture 引用）；
    - 属于本 capture 的历史集合 → LookupError（指向 adjacent 的历史导航）；
    - 在当前集合但不在 section 过滤范围内 → LookupError（范围不符）。
    """
    for index, row in enumerate(rows):
        if row["doc_id"] == start_doc_id:
            return index
    resolved: ResolvedDoc | None = resolve_doc(conn, start_doc_id)
    if resolved is None:
        msg = f"doc_id 不存在: {_id_prefix(start_doc_id)}"
        raise LookupError(msg)
    if resolved.capture_id != capture_id:
        msg = (
            f"doc_id {_id_prefix(start_doc_id)} 属于其他 capture"
            f"（{_id_prefix(resolved.capture_id)}，非 {_id_prefix(capture_id)} 的当前集合）"
        )
        raise LookupError(msg)
    if not resolved.current:
        label = "未知" if resolved.revision is None else str(resolved.revision)
        msg = (
            f"doc_id {_id_prefix(start_doc_id)} 属于历史集合（revision {label}），"
            "不在当前集合内；历史引用请用 adjacent 在其所属集合内导航"
        )
        raise LookupError(msg)
    msg = f"doc_id {_id_prefix(start_doc_id)} 存在但不在指定 section 范围内"
    raise LookupError(msg)


def read_range(
    conn: sqlite3.Connection,
    capture_id: str,
    *,
    start_doc_id: str | None = None,
    section: str | Sequence[str] | None = None,
    limit: int = DEFAULT_READ_LIMIT,
    before: int = 0,
    after: int = 0,
) -> Page:
    """按 ord 有界分页读取**当前集合**块（契约 §4.2/§8）。

    - ``limit`` 1..50（默认 20）；``before``/``after`` 0..10（邻接 ≤10 块/侧，
      契约 §8）——越界 ValueError，不静默夹取；
    - ``section``：JSON 数组串 / 单层章节名 / 路径序列；**前缀匹配**（含
      全部子节——「读完选定范围」的阅读语义）；无过滤传 None；
    - ``start_doc_id=None`` → 首页（序列开头）；给定 → 从该块（含）起读；
    - ``before``/``after`` > 0 时进入邻接窗口模式：以 ``start_doc_id`` 为
      锚返回 ±N 块（窗口 ≤21 块，天然在 50 硬上限内；首尾有界不越界），
      此模式必须给 ``start_doc_id``；
    - 历史 doc_id 作锚 → LookupError（不回退最新 capture，指向
      :func:`adjacent` 的历史集合内导航——见 :func:`_locate_anchor`）；
    - 块全字段 + provenance（submitted_url/captured_at/origin/kind/section/
      anchor/时间码），text 原始直出（零 HTML 拼接）。

    :raises LookupError: capture 不存在，或 start_doc_id 定位失败（分类消息）
    :raises ValueError: 入参越界/组合非法（before/after 无 start_doc_id）
    """
    validate_read_window(limit, before, after)
    if (before > 0 or after > 0) and start_doc_id is None:
        msg = "before/after 邻接窗口需要同时提供 start_doc_id 作锚"
        raise ValueError(msg)
    capture = _capture_row(conn, capture_id)
    rows = _current_blocks(conn, capture_id)
    if section is not None:
        prefix = _section_param_to_path(section)
        rows = [r for r in rows if _parse_section(r["section"])[: len(prefix)] == prefix]
    index = _locate_anchor(conn, capture_id, start_doc_id, rows) if start_doc_id is not None else 0
    if before > 0 or after > 0:
        window_start = max(0, index - before)
        window_end = index + after + 1
    else:
        window_start = index
        window_end = index + limit
    window = rows[window_start:window_end]
    revision = _current_revision(conn, capture_id)
    blocks = tuple(_row_to_block(r, capture, current=True, revision=revision) for r in window)
    total = len(rows)
    has_more = window_end < total
    next_start = rows[window_end]["doc_id"] if has_more else None
    return Page(
        resource_id=capture["resource_id"],
        capture_id=capture["capture_id"],
        blocks=blocks,
        total=total,
        has_more=has_more,
        next_start_doc_id=next_start,
    )


# ---------------------------------------------------------------------------
# adjacent：任意 doc_id 所属集合内的邻接上下文（历史导航）
# ---------------------------------------------------------------------------


def adjacent(
    conn: sqlite3.Connection, doc_id: str, *, before: int = 3, after: int = 3
) -> AdjacentPage:
    """doc_id 在其**所属集合**内的上下文窗口（默认 ±3，≤10 块/侧）。

    - **历史 doc_id 允许**（契约 §4.4）：经 ``resolve_doc`` 按主键直读，
      邻接在其所属派生集合内导航——历史版本内上下文，**不混入当前集合**
      （集合边界 = ``derivation_id`` 相同，legacy NULL 行自成集合）；
    - 锚在集合边缘时窗口自然收窄（首尾有界，绝不负索引越界）；
    - ``current=False`` 时整窗都是历史内容，页级带 revision + 历史注记；
    - doc_id 不存在 → LookupError（消息含 id 前缀，脱敏；不回退最新
      capture）。

    :raises ValueError: before/after 越界（0..10）
    :raises LookupError: doc_id 不存在
    """
    _validate_side("before", before)
    _validate_side("after", after)
    resolved: ResolvedDoc | None = resolve_doc(conn, doc_id)
    if resolved is None:
        msg = f"doc_id 不存在: {_id_prefix(doc_id)}"
        raise LookupError(msg)
    capture = _capture_row(conn, resolved.capture_id)
    rows = conn.execute(_SQL_SET_BLOCKS, (resolved.capture_id, resolved.derivation_id)).fetchall()
    index = next((i for i, r in enumerate(rows) if r["doc_id"] == doc_id), None)
    if index is None:  # 防御：resolve_doc 命中但集合查询缺行（数据损坏）→ 如实报错
        msg = f"doc_id {_id_prefix(doc_id)} 在其所属集合中缺行（数据不一致）"
        raise LookupError(msg)
    window_start = max(0, index - before)
    window_end = min(len(rows), index + after + 1)
    window = rows[window_start:window_end]
    blocks = tuple(
        _row_to_block(r, capture, current=resolved.current, revision=resolved.revision)
        for r in window
    )
    return AdjacentPage(
        resource_id=capture["resource_id"],
        capture_id=capture["capture_id"],
        anchor_doc_id=doc_id,
        anchor_index=index - window_start,
        blocks=blocks,
        current=resolved.current,
        revision=resolved.revision,
        version_note=_version_note(resolved.current, resolved.revision),
    )


# ---------------------------------------------------------------------------
# span_detail：单 span 详情（SpanResult 超集）
# ---------------------------------------------------------------------------


def span_detail(conn: sqlite3.Connection, doc_id: str) -> SpanDetail:
    """单检索单元详情（契约 §4.1 read_source_span 响应超集；orchestrator
    read_span 升级的数据供给端，接线归主控）。

    - 历史 doc_id 按主键直读（含非 current 集合）：``current=False`` +
      ``revision=N`` + 历史注记，**不回退最新 capture**；
    - 时间码块：start_ms/end_ms 直读，``timecode_precision`` 从 meta 提取；
    - ``meta`` 解析态随行返回（表格 headers / 代码 language 等上下文展开）；
    - text 原始直出（数据形态，渲染转义归 webui——本函数零 HTML 拼接）。

    :raises LookupError: doc_id 不存在（消息含 id 前缀，脱敏）
    """
    resolved: ResolvedDoc | None = resolve_doc(conn, doc_id)
    if resolved is None:
        msg = f"doc_id 不存在: {_id_prefix(doc_id)}"
        raise LookupError(msg)
    capture = _capture_row(conn, resolved.capture_id)
    meta: dict[str, Any] = document_metadata(resolved.meta)
    return SpanDetail(
        doc_id=resolved.doc_id,
        text=resolved.text,
        resource_id=resolved.resource_id,
        capture_id=resolved.capture_id,
        start_ms=resolved.start_ms,
        ord=resolved.ord,
        provenance={
            "adapter": capture["adapter"],
            "adapter_revision": capture["adapter_revision"],
            "submitted_url": _safe_submitted_url(capture["submitted_url"]),
            "captured_at": capture["captured_at"],
        },
        section=_parse_section(resolved.section),
        anchor=resolved.anchor,
        origin=effective_content_origin(resolved.origin),
        kind=_normalize_kind(resolved.kind),
        meta=meta,
        end_ms=resolved.end_ms,
        timecode_precision=_timecode_precision(meta),
        current=resolved.current,
        revision=resolved.revision,
        version_note=_version_note(resolved.current, resolved.revision),
    )
