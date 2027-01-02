"""输出 bundle 序列化器（R03-T21，契约 §6）：build_bundle + preview_size。

:func:`build_bundle` 把 :class:`~siftark.export.selection.ExportScope`
解析出的资源/capture 集装配为 :class:`Bundle`（冻结 dataclass，JSON-ready）：

- 数据主源 = T14 的 :mod:`siftark.service.read_api`
  （``get_resource_details``/``read_documents``——resource 档案、R02 语义的
  selected capture 标注、笔记、附件描述），标签走 T13 ``organize.list_tags``，
  质量走 T02 ``quality.get_quality``；
- **原文块**（``include_blocks=True``）：经 ``read_documents`` 有界拉取，
  每资源上限 :data:`MAX_ORIGIN_BLOCKS_PER_RESOURCE`（500）块，超出截断并
  记 missing（契约 §6 的有界导出）；
- **摘要**（``include_summary=True``）：读库内 ``summary`` artifact 文件
  （登记路径经 :func:`~siftark.service.capture_select.resolve_artifact_path`
  解析；缺失/不可读如实记 missing，不编造）；
- **引文**（``cite_blocks=True``）：从摘要文本解析 ``[[mm:ss]]`` 时间码、
  ``> 引文块`` 与 ``[doc:…]`` 标记，映射回当前集合块——解析与匹配口径沿
  :mod:`siftark.summarize.citations`（归一化子串/滑窗相似 ≥0.9/时间码
  ±3s 容差；私有助手 ``_normalize``/``_window_ratio``/``_ELLIPSIS_RE``
  直接复用以锁死口径）。无法映射的引用**不进 citations**，计数入
  missing（宁缺毋造）；
- **附件**：描述+mime+bytes+sha256（默认**永不写内容**）；``copy_local=True``
  时经 :func:`~siftark.export.attachments.copy_local_media` 只复制
  ``objects/`` 下已有文件（零网络硬边界）；
- **脱敏先于引文映射**：每条入库字符串（标题/URL/正文/摘要/笔记/标签/
  附件描述/路径/章节名）先过 :func:`~siftark.export.redact.redact_string`，
  引文在**脱敏后**的摘要/块上映射（同一变换保子串关系），装配完成后对
  整个 ``to_dict()`` 输出做泄漏扫描断言（fail-closed）；
- **确定性**：``now`` 参数注入生成时间——同输入（库数据 + scope + now）
  重复导出字节稳定（契约验收「重复输出稳定」）；``now=None`` 时取当前
  UTC（毫秒 3 位，与库内时间戳同构）。

:func:`preview_size` 不写盘先算：块字符数/摘要字符/附件字节/预估 markdown
大小（有界估算，超 :data:`EXPORT_CHAR_BUDGET` 提示分批）。

SQL 纪律（Mimosa 闸门）：单行字面量 + ``?`` 绑定；「当前集合」过滤条件
沿 derivations.CURRENT_DOCS_CONDITION_TEXT 语义逐字内联（勿 f-string 拼接）。
错误消息脱敏：只含 id 前 8 位 + …（read_api 同款）。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from siftark.contracts.enums import NON_SOURCE_ORIGINS
from siftark.export.attachments import BundleAttachment, CopyOutcome, copy_local_media
from siftark.export.public_text import sanitize_url_for_display
from siftark.export.redact import assert_no_leaks, redact_string
from siftark.export.schema import BUNDLE_SCHEMA_VERSION
from siftark.export.selection import ExportScope, ResolvedScope
from siftark.jobs.queue import utc_now_iso
from siftark.service import read_api
from siftark.service.capture_select import latest_capture_id, resolve_artifact_path
from siftark.service.organize import list_tags
from siftark.service.quality import get_quality
from siftark.service.reader_nav import MAX_READ_LIMIT
from siftark.summarize.citations import (
    _ELLIPSIS_RE,
    MIN_QUOTE_SUBSTR_CHARS,
    QUOTE_SIMILARITY_THRESHOLD,
    TIMECODE_TOLERANCE_MS,
    _normalize,
    _window_ratio,
    extract_quote_blocks,
    extract_timecodes,
    format_citation_timecode,
)

__all__ = [
    "EXPORT_CHAR_BUDGET",
    "MAX_ORIGIN_BLOCKS_PER_RESOURCE",
    "Bundle",
    "BundleBlock",
    "BundleCitation",
    "BundleItem",
    "BundleNote",
    "BundleQuality",
    "BundleScopeInfo",
    "MissingEntry",
    "SizePreview",
    "build_bundle",
    "preview_size",
]

#: 单资源原文块上限（超出截断并记 missing；契约 §6 有界导出）
MAX_ORIGIN_BLOCKS_PER_RESOURCE = 500

#: 预估 markdown 大小的提示线（字符数；超出建议分批，不硬拒）
EXPORT_CHAR_BUDGET = 2_000_000

#: 单条目 markdown 固定开销/每笔记/每标签/每附件的估算系数（有界估算用）
_ITEM_OVERHEAD_CHARS = 240
_NOTE_CHARS = 90
_TAG_CHARS = 48
_ATTACHMENT_CHARS = 110

#: 摘要里的 ``[doc:…]`` 标记（summarize/pipeline._model_span_line 的行前缀形态）
_DOC_MARKER_RE = re.compile(r"\[doc:([0-9A-Za-z._-]{4,128})\]")

#: 摘要 artifact 查询（最新一条；铁律 4：历史摘要不覆盖，多条并存取最新登记）
_SQL_SUMMARY_ARTIFACT = "SELECT artifact_id, path FROM artifacts WHERE capture_id=? AND kind='summary' ORDER BY created_at DESC, artifact_id DESC LIMIT 1"  # noqa: E501

_SQL_SUMMARY_BYTES = "SELECT COALESCE(SUM(bytes), 0) AS total FROM artifacts WHERE capture_id=? AND kind='summary'"  # noqa: E501

#: capture 行（submitted_url/captured_at——CaptureInfo 不带 URL，item 需要直读）
_SQL_CAPTURE_URL = "SELECT submitted_url, captured_at FROM captures WHERE capture_id=?"

#: 当前集合块统计（preview 用；条件 = derivations.CURRENT_DOCS_CONDITION_TEXT 逐字）
_SQL_CURRENT_STATS = "SELECT COUNT(*) AS n, COALESCE(SUM(LENGTH(text)), 0) AS chars FROM documents WHERE capture_id=? AND (documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1))"  # noqa: E501

_SQL_NOTES_TAGS = "SELECT SUM(CASE WHEN kind='note' THEN 1 ELSE 0 END) AS notes, SUM(CASE WHEN kind='tag' THEN 1 ELSE 0 END) AS tags FROM user_notes WHERE resource_id=?"  # noqa: E501

_SQL_ATTACH_BYTES = "SELECT COALESCE(SUM(bytes), 0) AS total FROM artifacts WHERE capture_id=?"

_SQL_ATTACH_COUNT = "SELECT COUNT(*) AS n FROM artifacts WHERE capture_id=?"


# ---------------------------------------------------------------------------
# 数据类（全部冻结；to_dict 产 JSON-ready dict，None 可选字段按契约省略）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BundleBlock:
    """原文块（契约 §6 ``origin_blocks`` 条目；text/section 已脱敏、逐字）。"""

    doc_id: str
    ord: int | None
    kind: str
    origin: str
    section: tuple[str, ...]
    anchor: str | None
    start_ms: int | None
    end_ms: int | None
    timecode_precision: str | None
    text: str


@dataclass(frozen=True, slots=True)
class BundleCitation:
    """引文（契约 §6 ``citations:[{doc_id,quote,section,timecode?}]``）。

    ``quote`` 逐字可核：引文块引用 = 摘要中的原句；时间码/``[doc:]`` 引用 =
    所指块的全文。``timecode`` 为摘要里的原标记（``[[mm:ss]]``）或块起点
    时刻；无时间信息为 None。
    """

    doc_id: str
    quote: str
    section: tuple[str, ...]
    timecode: str | None


@dataclass(frozen=True, slots=True)
class BundleNote:
    """笔记条目（author/status 如实标注；kind='tag' 行在 tags，不在此）。"""

    note_id: str
    kind: str
    body: str
    author: str
    status: str
    capture_id: str | None
    doc_id: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class BundleQuality:
    """分层质量（capture_quality 行；sections_found/missing_detail 已解析）。"""

    fetch: str
    extract: str
    index_status: str
    summary_status: str
    sections_found: list[dict] | None
    missing_detail: list
    method: str | None
    checked_at: str
    confidence: str


@dataclass(frozen=True, slots=True)
class BundleItem:
    """单资源条目（契约 §6 items 条目逐字段）。"""

    resource_id: str
    capture_id: str | None
    title: str | None
    submitted_url: str | None
    captured_at: str | None
    origin_blocks: tuple[BundleBlock, ...] | None
    summary: str | None
    notes: tuple[BundleNote, ...]
    tags: tuple[str, ...]
    citations: tuple[BundleCitation, ...]
    attachments: tuple[BundleAttachment, ...]
    quality: BundleQuality | None
    missing: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BundleScopeInfo:
    """导出范围（资源/专题/capture 集三形态 + 人读描述）。"""

    kind: str
    resource_ids: tuple[str, ...]
    capture_ids: tuple[str, ...]
    topic_id: str | None
    topic_title: str | None
    count: int
    description: str


@dataclass(frozen=True, slots=True)
class MissingEntry:
    """missing_report 条目：被排除/截断/缺原件逐项原因（如实，不静默）。"""

    resource_id: str
    capture_id: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class Bundle:
    """完整导出 bundle（schema_version 1；markdown 同源生成自此对象）。"""

    schema_version: int
    generated_at: str
    scope: BundleScopeInfo
    items: tuple[BundleItem, ...]
    missing_report: tuple[MissingEntry, ...]

    def to_dict(self) -> dict:
        """JSON-ready dict（可选字段 None 省略：capture_id/origin_blocks/summary）。"""
        items = []
        for item in self.items:
            entry: dict = {
                "resource_id": item.resource_id,
                "title": item.title,
                "submitted_url": item.submitted_url,
                "captured_at": item.captured_at,
                "notes": [
                    {
                        "note_id": n.note_id,
                        "kind": n.kind,
                        "body": n.body,
                        "author": n.author,
                        "status": n.status,
                        "capture_id": n.capture_id,
                        "doc_id": n.doc_id,
                        "created_at": n.created_at,
                    }
                    for n in item.notes
                ],
                "tags": list(item.tags),
                "citations": [
                    {
                        "doc_id": c.doc_id,
                        "quote": c.quote,
                        "section": list(c.section),
                        "timecode": c.timecode,
                    }
                    for c in item.citations
                ],
                "attachments": [
                    {
                        "artifact_id": a.artifact_id,
                        "capture_id": a.capture_id,
                        "kind": a.kind,
                        "path": a.path,
                        "mime": a.mime,
                        "bytes": a.bytes,
                        "sha256": a.sha256,
                        "description": a.description,
                        "copied_file": a.copied_file,
                    }
                    for a in item.attachments
                ],
                "quality": None
                if item.quality is None
                else {
                    "fetch": item.quality.fetch,
                    "extract": item.quality.extract,
                    "index_status": item.quality.index_status,
                    "summary_status": item.quality.summary_status,
                    "sections_found": item.quality.sections_found,
                    "missing_detail": item.quality.missing_detail,
                    "method": item.quality.method,
                    "checked_at": item.quality.checked_at,
                    "confidence": item.quality.confidence,
                },
                "missing": list(item.missing),
            }
            if item.capture_id is not None:
                entry["capture_id"] = item.capture_id
            if item.origin_blocks is not None:
                entry["origin_blocks"] = [
                    {
                        "doc_id": b.doc_id,
                        "ord": b.ord,
                        "kind": b.kind,
                        "origin": b.origin,
                        "section": list(b.section),
                        "anchor": b.anchor,
                        "start_ms": b.start_ms,
                        "end_ms": b.end_ms,
                        "timecode_precision": b.timecode_precision,
                        "text": b.text,
                    }
                    for b in item.origin_blocks
                ]
            if item.summary is not None:
                entry["summary"] = item.summary
            items.append(entry)
        scope: dict = {
            "kind": self.scope.kind,
            "resource_ids": list(self.scope.resource_ids),
            "capture_ids": list(self.scope.capture_ids),
            "count": self.scope.count,
            "description": self.scope.description,
        }
        if self.scope.topic_id is not None:
            scope["topic_id"] = self.scope.topic_id
            scope["topic_title"] = self.scope.topic_title
        return {
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "scope": scope,
            "items": items,
            "missing_report": [
                {
                    "resource_id": m.resource_id,
                    **({"capture_id": m.capture_id} if m.capture_id else {}),
                    "reason": m.reason,
                }
                for m in self.missing_report
            ],
        }


# ---------------------------------------------------------------------------
# 内部：块拉取 / 摘要读取 / 引文映射
# ---------------------------------------------------------------------------


def _pull_blocks(
    conn: sqlite3.Connection, resource_id: str, capture_id: str
) -> tuple[tuple, int, bool]:
    """read_documents 有界翻页拉当前集合块（≤500；返回 (blocks, total, truncated))。"""
    blocks: list = []
    cursor: str | None = None
    total = 0
    while True:
        page = read_api.read_documents(
            conn, resource_id, capture_id, cursor=cursor, limit=MAX_READ_LIMIT
        )
        total = page.total or 0
        room = MAX_ORIGIN_BLOCKS_PER_RESOURCE - len(blocks)
        blocks.extend(page.blocks[:room])
        if page.next_cursor is None or len(blocks) >= MAX_ORIGIN_BLOCKS_PER_RESOURCE:
            break
        cursor = page.next_cursor
    return tuple(blocks), total, total > len(blocks)


def _load_summary_text(
    conn: sqlite3.Connection,
    library_root: Path,
    resource_id: str,
    capture_id: str,
) -> tuple[str | None, str | None]:
    """读库内最新 summary 文件 → (text, missing 原因)；缺失/非法如实报告。"""
    row = conn.execute(_SQL_SUMMARY_ARTIFACT, (capture_id,)).fetchone()
    if row is None:
        return None, "无摘要（该 capture 未生成或未保留摘要）"
    try:
        path = resolve_artifact_path(library_root, resource_id, str(row["path"]))
    except ValueError:
        return None, "摘要登记路径非法（穿越/越界，未读取）"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None, "摘要文件在库内缺失（登记存在但文件不可读）"
    return text, None


def _find_timed_block(t_ms: int, blocks):
    """时间码 → 块：严格包含优先，边界 ±3s 容差兜底（citations 口径）。"""
    timed = [b for b in blocks if b.start_ms is not None and b.end_ms is not None]
    for b in timed:
        if b.start_ms <= t_ms <= b.end_ms:
            return b
    for b in timed:
        if (
            abs(b.start_ms - t_ms) <= TIMECODE_TOLERANCE_MS
            or abs(b.end_ms - t_ms) <= TIMECODE_TOLERANCE_MS
        ):
            return b
    return None


def _block_containing(nq: str, blocks, normalized: list[str]):
    """归一化引文 → 单块子串命中；跨块拼接命中锚定到含引文前缀的首块。"""
    if len(nq) >= MIN_QUOTE_SUBSTR_CHARS:
        for b, ntext in zip(blocks, normalized, strict=False):
            if ntext and nq in ntext:
                return b
        if nq in "".join(ntext for ntext in normalized if ntext):
            head = nq[: min(len(nq), 16)]
            for b, ntext in zip(blocks, normalized, strict=False):
                if ntext and head in ntext:
                    return b
    return None


def _best_similar(nq: str, blocks, normalized: list[str]):
    """滑窗局部相似兜底（citations._window_ratio 同口径；best ≥ 0.9）。"""
    best_ratio = 0.0
    best_block = None
    for b, ntext in zip(blocks, normalized, strict=False):
        if not ntext:
            continue
        ratio = _window_ratio(nq, ntext)
        if ratio > best_ratio:
            best_ratio, best_block = ratio, b
    return best_block if best_ratio >= QUOTE_SIMILARITY_THRESHOLD else None


def _find_quote_block(quote: str, blocks, normalized: list[str]):
    """引文块 → 块：省略号拆段每段独立映射（citations 口径），锚=首段块。"""
    parts = [p for p in _ELLIPSIS_RE.split(quote) if _normalize(p)]
    if not parts:
        return None
    anchor = None
    for part in parts:
        nq = _normalize(part)
        if len(nq) < 2:
            return None
        block = _block_containing(nq, blocks, normalized) or _best_similar(nq, blocks, normalized)
        if block is None:
            return None
        if anchor is None:
            anchor = block
    return anchor


def _map_citations(summary_text: str, blocks) -> tuple[tuple[BundleCitation, ...], int]:
    """摘要引用标记 → BundleCitations（沿 citations.py 解析口径；quote 逐字）。

    三类标记按「doc 标记 → 时间码 → 引文块」分组、组内按摘要出现序输出
    （确定性）。无法映射的引用不进清单，返回未映射计数（调用方记 missing）。
    """
    normalized = [_normalize(b.text) if b.text else "" for b in blocks]
    by_id = {b.doc_id: b for b in blocks}
    out: list[BundleCitation] = []
    unmapped = 0

    for m in _DOC_MARKER_RE.finditer(summary_text):
        b = by_id.get(m.group(1))
        if b is None:
            unmapped += 1
            continue
        out.append(
            BundleCitation(
                doc_id=b.doc_id,
                quote=b.text,
                section=b.section,
                timecode=format_citation_timecode(b.start_ms) if b.start_ms is not None else None,
            )
        )
    for label, t_ms in extract_timecodes(summary_text):
        b = _find_timed_block(t_ms, blocks)
        if b is None:
            unmapped += 1
            continue
        out.append(
            BundleCitation(doc_id=b.doc_id, quote=b.text, section=b.section, timecode=label)
        )
    for quote in extract_quote_blocks(summary_text):
        b = _find_quote_block(quote, blocks, normalized)
        if b is None:
            unmapped += 1
            continue
        out.append(BundleCitation(doc_id=b.doc_id, quote=quote, section=b.section, timecode=None))
    return tuple(out), unmapped


def _parse_json_list(raw: str | None, *, default):
    """JSON 文本 → list（宽容降级：解析失败/形态非法 → default，不炸导出）。"""
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, list) else default


# ---------------------------------------------------------------------------
# build_bundle
# ---------------------------------------------------------------------------


def build_bundle(
    conn: sqlite3.Connection,
    scope: ExportScope,
    *,
    library_root: str | Path | None = None,
    include_summary: bool = True,
    include_blocks: bool = False,
    cite_blocks: bool = False,
    copy_local: bool = False,
    copy_target: str | Path | None = None,
    now: str | None = None,
) -> Bundle:
    """装配导出 bundle（见模块 docstring；只读库 + 读库内文件，零网络零凭证）。

    :param library_root: 库根（capture 选择/摘要读取/附件复制都需要；必给）
    :param include_summary: 摘要并入（默认 True；不可得如实记 missing）
    :param include_blocks: 原文块并入（默认 False；每资源 ≤500 块）
    :param cite_blocks: 从摘要解析引文映射回块（默认 False；内部拉块供映射，
        不受 include_blocks 影响）
    :param copy_local: 显式「复制本地已有媒体」（默认 False = 只描述+哈希）
    :param copy_target: copy_local 的目标目录（copy_local=True 时必给）
    :param now: 生成时间注入（确定性导出用；None = 当前 UTC）
    :raises ValueError: library_root 缺失 / copy_local 组合非法 / 泄漏扫描未过
    """
    if library_root is None:
        msg = "build_bundle 需要 library_root（capture 选择、摘要读取与附件复制都需要库根）"
        raise ValueError(msg)
    root = Path(library_root)
    red = partial(redact_string, library_root=root)
    resolved: ResolvedScope = scope.resolve(conn)

    items: list[BundleItem] = []
    report: list[MissingEntry] = [
        MissingEntry(u.ref, None, red(u.reason)) for u in resolved.unknown
    ]

    for rid in resolved.resource_ids:
        item = _build_item(
            conn,
            rid,
            resolved.explicit_captures.get(rid),
            root=root,
            red=red,
            include_summary=include_summary,
            include_blocks=include_blocks,
            cite_blocks=cite_blocks,
        )
        items.append(item)
        report.extend(MissingEntry(rid, item.capture_id, red(reason)) for reason in item.missing)

    if copy_local:
        if copy_target is None:
            msg = "copy_local=True 需要同时提供 copy_target（导出目录）"
            raise ValueError(msg)
        items = _apply_copies(items, root=root, copy_target=Path(copy_target), report=report)

    bundle = Bundle(
        schema_version=BUNDLE_SCHEMA_VERSION,
        generated_at=now if now is not None else utc_now_iso(),
        scope=BundleScopeInfo(
            kind=resolved.kind,
            resource_ids=resolved.resource_ids,
            capture_ids=tuple(resolved.explicit_captures.values()),
            topic_id=resolved.topic_id,
            topic_title=red(resolved.topic_title) if resolved.topic_title is not None else None,
            count=len(items),
            description=red(resolved.description),
        ),
        items=tuple(items),
        missing_report=tuple(report),
    )
    assert_no_leaks(bundle.to_dict(), root)
    return bundle


def _redact_blocks(blocks, red: Callable[[str], str]) -> tuple:
    """块序列脱敏（text/section/anchor/kind/origin；doc_id 是库内 ULID 不动）。"""
    return tuple(
        replace(
            b,
            kind=red(b.kind),
            origin=red(b.origin),
            section=tuple(red(s) for s in b.section),
            anchor=red(b.anchor) if b.anchor is not None else None,
            text=red(b.text),
        )
        for b in blocks
    )


def _build_item(
    conn: sqlite3.Connection,
    rid: str,
    explicit_capture: str | None,
    *,
    root: Path,
    red: Callable[[str], str],
    include_summary: bool,
    include_blocks: bool,
    cite_blocks: bool,
) -> BundleItem:
    """单资源条目装配（read_api 数据主源；missing 逐条如实收集）。"""
    details = read_api.get_resource_details(conn, rid, library_root=root)
    missing: list[str] = []
    if details.resource.removed_at is not None:
        missing.append("资源已软移除（按显式选择仍导出）")

    capture_id = explicit_capture
    if capture_id is None and details.captures:
        selected = [c for c in details.captures if c.current]
        capture_id = selected[0].capture_id if selected else details.captures[0].capture_id

    submitted_url: str | None = None
    captured_at: str | None = None
    blocks: tuple = ()
    if capture_id is not None:
        row = conn.execute(_SQL_CAPTURE_URL, (capture_id,)).fetchone()
        if row is not None:
            raw_url = str(row["submitted_url"])
            sanitized_url = sanitize_url_for_display(raw_url)
            submitted_url = red(sanitized_url if sanitized_url is not None else raw_url)
            captured_at = red(str(row["captured_at"]))
        blocks, total, truncated = _pull_blocks(conn, rid, capture_id)
        # Indexed copies of personal notes are already exported in item.notes.
        blocks = tuple(b for b in blocks if b.origin not in NON_SOURCE_ORIGINS)
        if not blocks:
            missing.append("capture 无正文块（缺原件）")
        if truncated:
            missing.append(
                f"原文块截断至 {MAX_ORIGIN_BLOCKS_PER_RESOURCE} 块（共 {total} 块）"
            )
    else:
        missing.append("无 capture（仅有元数据）")

    # 脱敏先于引文映射：引文在脱敏后的摘要/块上映射（同一变换保子串关系）
    blocks_red = _redact_blocks(blocks, red)
    summary_text: str | None = None
    summary_red: str | None = None
    if include_summary:
        if capture_id is None:
            missing.append("无 capture，摘要不可读")
        else:
            summary_text, reason = _load_summary_text(conn, root, rid, capture_id)
            if reason is not None:
                missing.append(reason)
            else:
                summary_red = red(summary_text)

    citations: tuple[BundleCitation, ...] = ()
    if cite_blocks:
        if summary_red is None:
            if include_summary and capture_id is not None:
                missing.append("无摘要文本，引文未解析")
        elif not blocks_red:
            missing.append("无正文块，引文无法映射")
        else:
            citations, unmapped = _map_citations(summary_red, blocks_red)
            if unmapped:
                missing.append(f"{unmapped} 条摘要引用未能映射到当前集合块（未收录）")

    notes = tuple(
        BundleNote(
            note_id=n.note_id,
            kind=n.kind,
            body=red(n.body),
            author=n.author,
            status=n.status,
            capture_id=n.capture_id,
            doc_id=n.doc_id,
            created_at=red(n.created_at),
        )
        for n in details.notes
        # C2 审查 P1-1：导出面只收用户笔记（kind='note'）——tag 本就不进
        # notes；T20 的 kind='suggestion' 审计行（pending/rejected/accepted
        # 信封）不进导出（accepted 已由 decide 物化为独立 note 行；与
        # 检索/笔记视图的默认隔离口径一致，契约 §1.4 分层）
        if n.kind == "note" and n.capture_id in (None, capture_id)
    )
    tags = tuple(red(t) for t in list_tags(conn, rid))

    attachments = tuple(
        BundleAttachment(
            artifact_id=a.artifact_id,
            capture_id=a.capture_id,
            kind=red(a.kind),
            path=red(a.path),
            mime=red(a.mime) if a.mime else None,
            bytes=a.bytes,
            sha256=a.sha256,
            description=red(a.description),
        )
        for a in details.attachments
        if capture_id is not None and a.capture_id == capture_id
    )

    quality_entry: BundleQuality | None = None
    if capture_id is not None:
        report_obj = get_quality(conn, capture_id)
        if report_obj is not None:
            sections = _parse_json_list(report_obj.sections_found, default=None)
            if sections is not None and not all(isinstance(s, dict) for s in sections):
                sections = None
            quality_entry = BundleQuality(
                fetch=report_obj.fetch,
                extract=report_obj.extract,
                index_status=report_obj.index_status,
                summary_status=report_obj.summary_status,
                sections_found=sections,
                missing_detail=_parse_json_list(report_obj.missing_detail, default=[]),
                method=report_obj.method,
                checked_at=report_obj.checked_at,
                confidence=report_obj.confidence,
            )

    origin_blocks: tuple[BundleBlock, ...] | None = None
    if include_blocks:
        origin_blocks = tuple(
            BundleBlock(
                doc_id=b.doc_id,
                ord=b.ord,
                kind=b.kind,
                origin=b.origin,
                section=b.section,
                anchor=b.anchor,
                start_ms=b.start_ms,
                end_ms=b.end_ms,
                timecode_precision=b.timecode_precision,
                text=b.text,
            )
            for b in blocks_red
        )

    return BundleItem(
        resource_id=rid,
        capture_id=capture_id,
        title=red(details.resource.title) if details.resource.title is not None else None,
        submitted_url=submitted_url,
        captured_at=captured_at,
        origin_blocks=origin_blocks,
        summary=summary_red,
        notes=notes,
        tags=tags,
        citations=citations,
        attachments=attachments,
        quality=quality_entry,
        missing=tuple(missing),
    )


def _apply_copies(
    items: list[BundleItem],
    *,
    root: Path,
    copy_target: Path,
    report: list[MissingEntry],
) -> list[BundleItem]:
    """copy_local 分支：复制库内 objects/ 已有文件并回填 copied_file/bytes。"""
    entries = [(item.resource_id, att) for item in items for att in item.attachments]
    outcomes: list[CopyOutcome] = copy_local_media(
        entries, library_root=root, target_dir=copy_target
    )
    by_artifact = {o.artifact_id: o for o in outcomes}
    new_items: list[BundleItem] = []
    for item in items:
        atts = []
        item_missing = list(item.missing)
        for att in item.attachments:
            outcome = by_artifact.get(att.artifact_id)
            if outcome is not None and outcome.copied_file is not None:
                atts.append(replace(att, copied_file=outcome.copied_file, bytes=outcome.bytes))
                continue
            atts.append(att)
            if outcome is not None and outcome.note:
                item_missing.append(outcome.note)
                report.append(MissingEntry(item.resource_id, item.capture_id, outcome.note))
        new_items.append(replace(item, attachments=tuple(atts), missing=tuple(item_missing)))
    return new_items


# ---------------------------------------------------------------------------
# preview_size
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SizePreview:
    """大小预览（不写盘先算；估算口径见 preview_size docstring）。"""

    resource_count: int
    block_count: int
    block_chars: int
    summary_chars: int
    attachment_bytes: int
    estimated_markdown_chars: int
    budget_chars: int
    over_budget: bool
    note: str


def preview_size(
    conn: sqlite3.Connection,
    scope: ExportScope,
    *,
    library_root: str | Path | None = None,
    include_summary: bool = True,
    include_blocks: bool = False,
) -> SizePreview:
    """不写盘先算导出体量（有界估算，超预算提示；**零写盘零复制**）。

    估算口径：block_chars = 当前集合块 ``LENGTH(text)`` 之和（计入
    markdown 仅当 include_blocks）；summary_chars = 库内摘要文件字符数
    （无库根时按 summary artifact 登记字节数估）；markdown ≈ 正文+摘要 +
    每条目固定开销 + 每笔记/标签/附件系数。capture 选择：显式优先，无
    库根时以最新 capture 估算（note 如实标注）。``over_budget`` 只提示
    不硬拒（导出行为由 build_bundle 的 500 块/资源上界兜底）。
    """
    resolved = scope.resolve(conn)
    root = Path(library_root) if library_root is not None else None
    block_count = block_chars = summary_chars = attach_bytes = 0
    markdown_est = 0

    for rid in resolved.resource_ids:
        capture_id = resolved.explicit_captures.get(rid)
        if capture_id is None:
            capture_id = _preview_capture(conn, rid, root)
        if capture_id is None:
            markdown_est += _ITEM_OVERHEAD_CHARS
            continue
        stats = conn.execute(_SQL_CURRENT_STATS, (capture_id,)).fetchone()
        n_blocks, chars = int(stats["n"]), int(stats["chars"])
        block_count += n_blocks
        block_chars += chars
        if include_blocks:
            markdown_est += chars
        if include_summary:
            text_chars = int(
                conn.execute(_SQL_SUMMARY_BYTES, (capture_id,)).fetchone()["total"]
            )
            if root is not None:
                text, _reason = _load_summary_text(conn, root, rid, capture_id)
                if text is not None:
                    text_chars = len(text)
            summary_chars += text_chars
            markdown_est += text_chars
        attach_bytes += int(conn.execute(_SQL_ATTACH_BYTES, (capture_id,)).fetchone()["total"])
        counts = conn.execute(_SQL_NOTES_TAGS, (rid,)).fetchone()
        n_notes = int(counts["notes"] or 0)
        n_tags = int(counts["tags"] or 0)
        n_atts = int(conn.execute(_SQL_ATTACH_COUNT, (capture_id,)).fetchone()["n"])
        markdown_est += (
            _ITEM_OVERHEAD_CHARS
            + _NOTE_CHARS * n_notes
            + _TAG_CHARS * n_tags
            + _ATTACHMENT_CHARS * n_atts
        )

    over = markdown_est > EXPORT_CHAR_BUDGET
    notes: list[str] = []
    if root is None:
        notes.append("未提供库根：capture 选择与摘要大小为估算口径")
    if over:
        notes.append(
            f"预估 markdown {markdown_est} 字符超出预算 {EXPORT_CHAR_BUDGET}，"
            "建议分批导出或关闭 include_blocks"
        )
    return SizePreview(
        resource_count=len(resolved.resource_ids),
        block_count=block_count,
        block_chars=block_chars,
        summary_chars=summary_chars,
        attachment_bytes=attach_bytes,
        estimated_markdown_chars=markdown_est,
        budget_chars=EXPORT_CHAR_BUDGET,
        over_budget=over,
        note="；".join(notes),
    )


def _preview_capture(conn: sqlite3.Connection, rid: str, root: Path | None) -> str | None:
    """预览用 capture 选择：有库根走 R02 选择器；无库根用最新 capture 估。"""
    if root is not None:
        details = read_api.get_resource_details(conn, rid, library_root=root)
        selected = [c for c in details.captures if c.current]
        return selected[0].capture_id if selected else None
    return latest_capture_id(conn, rid)
