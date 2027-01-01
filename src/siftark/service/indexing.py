"""导入正文索引（任务卡 R02-T03，契约 §2.2）。

统一 span 写入 + 向量增量任务登记 + 存量缺索引修复，三个入口全部离线
可测（临时库 + fake provider；向量执行复用 :mod:`siftark.search.vecindex`
的三预算切批，arena-off 由 FastembedProvider 构造参数承担——本模块不再
自建批切分）。

冻结语义（契约 v1.1 §2.2，T01 主控决策，后续不再议）：

- ``write_document_spans``：**ord 基数 0**、空串段落跳过不占 ord（与
  adapters/web/pipeline.py 现行语义一致；backfill 历史行 ord=0 是标题、
  正文自 1——旧行不动，仅新写入统一 0 基）。``replace=True`` 时同 capture
  重写 = 单事务内删旧插新；**doc_id 复用规则 = 仅 (capture_id, ord) 且
  文本逐字未变的行保留原 doc_id**，其余行删除重建（防 P11 ord 撞号教训
  复发：重写后按 ord 拼接的全文必须与新序列逐字一致）。FTS 由 v2 触发器
  自动同步。返回写入/复用/删除统计。
- ``index_capture_vector``：增量向量任务登记（``jobs.kind='index'``，
  幂等：同 capture 已有活跃 index job 不重复登记）；注入 provider 时同步
  执行（经 vecindex 复用三预算切批，并清理该 capture 已删除 span 的陈旧
  向量——向量增量跟随正文版本）。
- ``dry_run_missing_indexes`` / ``repair_missing_indexes``：存量缺索引
  （有 ``source_text`` artifact 但 documents=0 的 capture）清单与幂等修复；
  **只写 catalog 行，绝不改写盘上任何原件**（修复前后 SHA256 相同）。

R03-T07 冻结语义（契约 §1.1/§1.2，简报
``.superpowers/sdd/r03-t07-brief.md``）：

- ``write_blocks``：结构块（:class:`siftark.contracts.records.ContentBlock`，
  T04 提取产物）写为该 capture 的 **extraction 派生集合**。每次写入经
  ``new_derivation`` 开新集合；doc_id 复用规则沿用 §2.2——仅
  ``(capture_id, ord)`` 且文本逐字未变的行保留原 doc_id（块列
  kind/origin/section/anchor/meta/时间码刷新为新块值）；绑定帧 SHA256 的
  OCR 块还须图像与采样时刻一致，旧无绑定或异图/异时刻行保留历史；未命中的旧行
  **不删除**（历史引用可 resolve，``current=False``），只随旧集合翻出
  current。same-basis 短路：内容指纹 + origins 作用域 + 声明 basis 与
  当前集合记录一致且在库行数吻合 → 零写入零翻转（同内容重跑 revision
  不涨）。``origins`` 作用域参数：只替换指定 origin 的行，作用域外的
  当前行按原 doc_id 迁入新集合（重转写不清 OCR/来源字幕，重做 OCR 不
  清转写）。**只写不 commit**（attach_note 同款契约）。
- ``summary_input_blocks``：当前集合按 ord 序全量块（T10 摘要输入的
  纯供给端；60000 字符预算的分层裁剪归 T10，本函数不截断）。
- ``index_capture_vector`` 升级为**当前集合收窄**：向量只收当前集合
  doc_id（历史派生行永不进 vec_docs），孤儿向量（documents 已无此
  doc_id）全局清理——原「NOT IN 本 capture documents」形态会误删其他
  capture 的向量，本版修正。

接线范围（契约 §2.2，接线本身归主控）：HTML/Markdown 手动导入与 web
capture 正文写入调用本模块；bilibili 字幕/asr 深读的 span 写入暂不强改
（doc_id 复用承诺仅对导入与 web capture 路径）。本卡不修改
orchestrator/pipeline——接线说明见任务报告。

事务策略：``_maybe_transaction``——连接已在事务中则**加入**外层（原子性
由外层保证，orchestrator 的 captures/artifacts/documents 单事务登记依赖
此行为），否则自带 BEGIN/COMMIT，失败回滚零残留。

全程字面 SQL + 参数绑定；错误信息脱敏（类别串，不携带正文/凭证）。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from siftark.catalog import connect as catalog_connect
from siftark.contracts import (
    BlockKind,
    ContentBlock,
    ContentOrigin,
    DerivationKind,
    effective_content_origin,
)
from siftark.jobs import JobNotFound
from siftark.jobs.states import (
    FAILURE_STATES,
    JobState,
    validate_error_category,
)
from siftark.jobs.states import (
    transition as transition_state,
)
from siftark.jobs.ulid import new_ulid
from siftark.policy.engine import PermissionSnapshot
from siftark.search.embeddings import EmbeddingProvider
from siftark.search.vecindex import (
    SourceChanged,
    prepare_capture_vectors,
    record_deleted_doc_ids,
)
from siftark.service.derivations import current_derivation, new_derivation

__all__ = [
    "INDEXING_ERROR_CATEGORIES",
    "BlockWriteStats",
    "DocSpan",
    "IndexVectorResult",
    "IndexingError",
    "REPAIR_STATUSES",
    "RepairItem",
    "RepairOutcome",
    "RepairReport",
    "SpanWriteStats",
    "UnknownCapture",
    "dry_run_missing_indexes",
    "index_capture_vector",
    "markdown_paragraphs",
    "repair_missing_indexes",
    "summary_input_blocks",
    "write_blocks",
    "write_document_spans",
]


class UnknownCapture(LookupError):
    """capture_id 在 catalog 中不存在（脱敏：消息只含 id）。"""


#: IndexingError.category 的封闭集合
INDEXING_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "catalog_missing",  # 库根下没有 catalog.sqlite（没库可修）
    }
)


class IndexingError(RuntimeError):
    """索引修复失败的脱敏异常（category + 固定文案，不携带正文内容）。"""

    def __init__(self, category: str, detail: str = "") -> None:
        if category not in INDEXING_ERROR_CATEGORIES:
            raise ValueError(f"unknown indexing error category: {category!r}")
        self.category = category
        self.detail = detail
        parts = [f"indexing error (category={category}"]
        if detail:
            parts.append(f"detail={detail}")
        super().__init__("; ".join(parts) + ")")


@dataclass(frozen=True, slots=True)
class DocSpan:
    """一个待写入的检索单元：纯文本 + 可选时间码（文章段为 NULL）。

    ``str`` 段落在 :func:`write_document_spans` 中自动按 ``DocSpan(text=s)``
    处理（文章路径直接传 ``article.paragraphs`` 即可）。
    """

    text: str
    start_ms: int | None = None
    end_ms: int | None = None


@dataclass(frozen=True, slots=True)
class SpanWriteStats:
    """``write_document_spans`` 的返回统计。

    ``spans`` = 本次序列中的非空段数；``reused`` = 文本逐字未变而保留
    doc_id 的行数；``written`` = 新插入行数；``deleted`` = 删除的旧行数。
    幂等重写（同序列）：``reused == spans``、``written == deleted == 0``。
    """

    spans: int
    written: int
    reused: int
    deleted: int


@dataclass(frozen=True, slots=True)
class IndexVectorResult:
    """``index_capture_vector`` 的返回。

    - ``registered``：本次是否新登记 job（False = 幂等复用或无事可做）；
    - ``reason``：``None`` | ``'existing_active_job'``（同 capture 已有
      活跃 index job）| ``'superseded'``（旧租约已失效）|
      ``'no_documents'``（capture 无检索单元，不登记）；
    - ``indexed``：注入 provider 执行时写入的向量行数；未执行为 None。
    """

    job_id: str | None
    capture_id: str
    registered: bool
    state: str | None
    reason: str | None
    indexed: int | None


#: RepairItem.status 的封闭集合
REPAIR_STATUSES: frozenset[str] = frozenset(
    {
        "ok",  # 可修复：文件可读且切出非空正文段
        "file_missing",  # artifacts 登记了 source_text 但盘上文件缺失
        "unreadable",  # 非 UTF-8 内容（二进制伪装），跳过不污染索引
        "empty_body",  # 切段后无正文（如 frontmatter 空壳）
        "path_unsafe",  # artifact 相对路径越出 objects/（防穿越，跳过）
    }
)


@dataclass(frozen=True, slots=True)
class RepairItem:
    """一条存量缺索引记录（dry-run 与修复共用）。"""

    capture_id: str
    resource_id: str
    adapter: str | None
    coverage_mode: str
    artifact_path: Path
    artifact_sha256: str | None
    status: str
    paragraphs: int


@dataclass(frozen=True, slots=True)
class RepairOutcome:
    """单条修复结果（``status`` = repaired/skipped/failed，``reason`` 脱敏）。"""

    item: RepairItem
    status: str
    reason: str | None
    spans: int


@dataclass(frozen=True, slots=True)
class RepairReport:
    """``repair_missing_indexes`` 的返回：三类结果互斥且互不牵连。"""

    repaired: tuple[RepairOutcome, ...]
    skipped: tuple[RepairOutcome, ...]
    failed: tuple[RepairOutcome, ...]


# ---------------------------------------------------------------------------
# 事务：在事务中加入外层，否则自带 BEGIN/COMMIT
# ---------------------------------------------------------------------------


@contextmanager
def _maybe_transaction(conn: sqlite3.Connection, *, immediate: bool = False) -> Iterator[None]:
    """单事务保证：连接已有未决事务则加入（原子性由外层保证），否则
    BEGIN ... COMMIT，任何异常 ROLLBACK（失败输入不污染索引）。"""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


# ---------------------------------------------------------------------------
# write_document_spans（契约 §2.2 冻结语义）
# ---------------------------------------------------------------------------


def _as_span(segment: str | DocSpan) -> DocSpan:
    if isinstance(segment, str):
        return DocSpan(text=segment)
    if isinstance(segment, DocSpan):
        return segment
    msg = f"segment 类型必须是 str 或 DocSpan（收到 {type(segment).__name__}）"
    raise TypeError(msg)


def write_document_spans(
    conn: sqlite3.Connection,
    capture_id: str,
    segments: Sequence[str | DocSpan],
    *,
    replace: bool = True,
) -> SpanWriteStats:
    """把正文段落/转写段写为该 capture 的检索单元（documents）。

    - ord 基数 0；空串段跳过且不占 ord（契约冻结，与现行 web 管道一致）；
    - ``replace=True``（默认）：单事务内删除该 capture 旧行再插入新序列；
      仅 ``(capture_id, ord)`` 且文本逐字未变的行保留原 doc_id（时间码
      变化时原地 UPDATE 时间列，不换 doc_id），其余删除重建；
    - ``replace=False``：要求该 capture 尚无检索单元，否则 ValueError
      （用守卫而非静默续号，ord 撞号从构造上不可能）；
    - FTS 同步由 v2 触发器自动接手，此处不碰 docs_fts；
    - capture 行必须已存在（FK；orchestrator 在同事务先登记 captures 再
      调本函数——加入外层事务的语义为此设计）。
    """
    kept = [s for s in (_as_span(seg) for seg in segments) if s.text]
    reused = 0
    written = 0
    deleted = 0
    with _maybe_transaction(conn):
        if (
            conn.execute("SELECT 1 FROM captures WHERE capture_id=?", (capture_id,)).fetchone()
            is None
        ):
            raise UnknownCapture(f"capture 不存在: {capture_id}")
        existing = conn.execute(
            "SELECT doc_id, ord, start_ms, end_ms, text FROM documents WHERE capture_id=?",
            (capture_id,),
        ).fetchall()
        if not replace and existing:
            msg = (
                f"capture {capture_id} 已有检索单元 {len(existing)} 行："
                "replace=False 只允许写入空 capture（防 ord 撞号）"
            )
            raise ValueError(msg)
        # doc_id 复用决策：每个新 (ord, text) 匹配一条同 ord 且文本逐字
        # 相同的未占用旧行；找不到即删除重建（P11：文本变化绝不沿用旧
        # doc_id）。按 (ord, text) 建桶 O(E+N) 查找（长转写重写不做平方
        # 级扫）；ord 为 NULL 的历史行无从对位，一律删除重建。
        candidates: dict[tuple[int, str], list[tuple[str, int | None, int | None]]] = {}
        for row in existing:
            ord_value = row["ord"]
            if ord_value is None:
                continue
            bucket = candidates.setdefault((ord_value, row["text"]), [])
            bucket.append((row["doc_id"], row["start_ms"], row["end_ms"]))
        chosen: dict[int, tuple[str, int | None, int | None]] = {}
        reused_ids: dict[str, None] = {}  # 保序集合（命中即复用的 doc_id）
        for ord_, span in enumerate(kept):
            bucket = candidates.get((ord_, span.text))
            if bucket:
                entry = bucket.pop(0)
                chosen[ord_] = entry
                reused_ids[entry[0]] = None
        deleted_ids: list[str] = []
        for row in existing:
            if row["doc_id"] in reused_ids:
                reused += 1
                continue
            conn.execute("DELETE FROM documents WHERE doc_id=?", (row["doc_id"],))
            deleted_ids.append(row["doc_id"])
            deleted += 1
        if deleted_ids:
            record_deleted_doc_ids(conn, capture_id, deleted_ids)
        for ord_, span in enumerate(kept):
            entry = chosen.get(ord_)
            if entry is not None:
                doc_id, old_start, old_end = entry
                if (old_start, old_end) != (span.start_ms, span.end_ms):
                    # 文本未变仅时间码变化：保留 doc_id，原地修正定位
                    conn.execute(
                        "UPDATE documents SET start_ms=?, end_ms=? WHERE doc_id=?",
                        (span.start_ms, span.end_ms, doc_id),
                    )
                continue
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (new_ulid(), capture_id, ord_, span.start_ms, span.end_ms, span.text),
            )
            written += 1
    return SpanWriteStats(spans=len(kept), written=written, reused=reused, deleted=deleted)


# ---------------------------------------------------------------------------
# write_blocks：结构块 → extraction 派生集合（R03-T07，契约 §1.1/§1.2）
# ---------------------------------------------------------------------------

#: write_blocks 记录在 derived_sets.basis 的操作指纹版本（形态变化 → 旧记录
#: 不再匹配 → 不短路，走全量重建，安全方向）
_OP_BASIS_VERSION = 1


@dataclass(frozen=True, slots=True)
class BlockWriteStats:
    """``write_blocks`` 的返回统计（T06 质量链的「正文→索引有无遗漏」素材）。

    - ``blocks``：本次写入的非空块数，恒等于 ``written + reused``（调用方
      据此断言与传入块数一致，漏写即暴露）；
    - ``written``：新插入行数（新 doc_id）；``reused``：``(capture, ord)``
      且文本逐字未变而保留原 doc_id 的行数（块列刷新为新块值）；
    - ``preserved``：``origins`` 作用域外的当前行按原 doc_id 迁入新集合的
      行数（全量重写时恒 0）；
    - ``revision`` / ``derivation_id``：本次操作生效后的当前 extraction
      集合（no-op 时为原集合，revision 不涨）；
    - ``no_op``：same-basis 短路命中（零写入、零集合翻转）。
    """

    blocks: int
    written: int
    reused: int
    preserved: int
    revision: int
    derivation_id: str
    no_op: bool


@dataclass(frozen=True, slots=True)
class _OpBasis:
    """从 derived_sets.basis 读回的操作指纹（same-basis 短路的比对依据）。"""

    blocks_sha256: str
    origins: list[str] | None
    declared: str | None


def _section_json(section: tuple[str, ...]) -> str | None:
    """章节路径元组 → JSON 数组文本；空路径 → None（无章节信息）。"""
    if not section:
        return None
    return json.dumps(list(section), ensure_ascii=False)


def _meta_json(meta: dict) -> str | None:
    """块 meta → JSON 文本（键排序，确定性序列化）；空 meta → None。"""
    if not meta:
        return None
    return json.dumps(meta, ensure_ascii=False, sort_keys=True)


def _ocr_frame_identity(
    origin: str | None,
    meta: dict | str | None,
    start_ms: int | None,
    end_ms: int | None,
) -> tuple[str, int | None, int | None] | None:
    """已绑定图像的 OCR 身份；旧无绑定记录不能推定为同一图像。"""
    if effective_content_origin(origin) != "ocr":
        return None
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (TypeError, ValueError):
            return None
    if not isinstance(meta, dict):
        return None
    value = meta.get("frame_sha256")
    return (value, start_ms, end_ms) if isinstance(value, str) and value else None


def _blocks_op_digest(kept: Sequence[ContentBlock], origins_key: list[str] | None) -> str:
    """写入操作的内容指纹：全部块字段（含 ord/text/kind/origin/section/
    anchor/meta/时间码）+ origins 作用域的规范性 JSON 的 SHA-256。任一字段
    变化 → 指纹变化 → 不短路（防「锚点/表头变了却被当同内容跳过」）。"""
    payload = json.dumps(
        {
            "v": _OP_BASIS_VERSION,
            "origins": origins_key,
            "blocks": [
                {
                    "ord": b.ord,
                    "text": b.text,
                    "kind": b.kind,
                    "origin": b.origin,
                    "section": list(b.section),
                    "anchor": b.anchor,
                    "meta": b.meta,
                    "start_ms": b.start_ms,
                    "end_ms": b.end_ms,
                }
                for b in kept
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _record_op_basis(digest: str, origins_key: list[str] | None, declared: str | None) -> str:
    """组装写入 derived_sets.basis 的操作指纹 JSON（契约 §1.2：输入内容
    哈希/模型/切分参数——``declared`` 承载调用方给的模型/prompt 版本串）。"""
    return json.dumps(
        {
            "v": _OP_BASIS_VERSION,
            "blocks_sha256": digest,
            "origins": origins_key,
            "declared": declared,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _parse_op_basis(raw: str | None) -> _OpBasis | None:
    """读回操作指纹；非 write_blocks 记录的形态 → None（不猜测、不短路）。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("v") != _OP_BASIS_VERSION:
        return None
    digest = data.get("blocks_sha256")
    origins = data.get("origins")
    declared = data.get("declared")
    if not isinstance(digest, str):
        return None
    if origins is not None and not isinstance(origins, list):
        return None
    if declared is not None and not isinstance(declared, str):
        return None
    origins_value = None if origins is None else [str(item) for item in origins]
    return _OpBasis(blocks_sha256=digest, origins=origins_value, declared=declared)


def write_blocks(
    conn: sqlite3.Connection,
    capture_id: str,
    blocks: Sequence[ContentBlock],
    *,
    basis: str | None = None,
    origins: Iterable[str] | None = None,
) -> BlockWriteStats:
    """把结构块写为该 capture 的 extraction 派生集合（**只写不 commit**，
    事务边界由调用方管——attach_note 同款契约）。

    语义（契约 §1.1/§1.2 + R03-T07 简报冻结）：

    - 每次写入经 ``new_derivation`` 开新集合并翻旧集合 ``is_current``；
      首次写入时 T02 的 legacy 物化先收编全部 ``derivation_id IS NULL``
      行（revision 1），本次集合为 revision 2；
    - **doc_id 复用**：仅翻转前当前集合中 ``(capture, ord)`` 且文本逐字
      未变的行保留原 doc_id（块列刷新为新块值；时间码变化原地修正，不换
      doc_id）；新 OCR 带 ``meta.frame_sha256`` 时仅复用同帧 SHA 与采样时刻的 OCR，
      旧无绑定或异图不复用；未命中的旧行**不删除**——留在旧集合作历史引用
      （``resolve_doc`` 可读，``current=False``）；
    - **origins 作用域**（重转写/重 OCR 的隔离闸）：默认 ``None`` = 全量
      重写（当前集合全部行为替换范围）；给 ``{'asr'}`` 等集合时只替换
      指定 origin 的行，作用域外的当前行按原 doc_id 迁入新集合（内容与
      块列不动）——重转写不清 OCR/来源字幕，重做 OCR 不清转写。传入块
      的 origin 必须全部落在作用域内，否则 ValueError（防静默丢写）；
    - **same-basis 短路**：当前集合由本函数创建、内容指纹 + origins +
      声明 basis 全一致且在库行数吻合 → no-op（零写入零翻转，revision
      不涨）；basis 不同但内容相同 → 照常开新集合（doc_id 全复用）；
    - FTS 由 v2 触发器自动同步（本函数不碰 docs_fts；历史行仍在 FTS 中，
      检索侧的当前集合过滤由 T08 消费 ``CURRENT_DOCS_CONDITION_TEXT``）；
    - 空白块跳过；ord 由块自带（extract.finalize_blocks 保证 0 基连续），
      本函数不重排。

    :raises UnknownCapture: capture_id 不存在（FK 前置）
    :raises ValueError: kind/origin 不在封闭集，或块 origin 落在 origins
        作用域外
    """
    kept: list[ContentBlock] = []
    for item in blocks:
        if not isinstance(item, ContentBlock):
            msg = f"blocks 元素必须是 ContentBlock（收到 {type(item).__name__}）"
            raise TypeError(msg)
        if not item.text or not item.text.strip():
            continue
        BlockKind.value_of(item.kind)
        ContentOrigin.value_of(item.origin)
        kept.append(item)
    scope: frozenset[str] | None = None
    if origins is not None:
        scope = frozenset(ContentOrigin.value_of(str(item)).value for item in origins)
    if scope is not None:
        outside = sorted({b.origin for b in kept} - scope)
        if outside:
            msg = (
                f"origins 作用域外出现块 origin: {', '.join(outside)}"
                f"（origins={sorted(scope)}）；作用域外的行不由本次写入替换"
            )
            raise ValueError(msg)
    origins_key = None if scope is None else sorted(scope)
    digest = _blocks_op_digest(kept, origins_key)

    sql_capture = "SELECT 1 FROM captures WHERE capture_id=?"
    if conn.execute(sql_capture, (capture_id,)).fetchone() is None:
        raise UnknownCapture(f"capture 不存在: {capture_id}")

    # same-basis 短路：指纹 + 作用域 + 声明 basis 与当前集合记录一致，
    # 且该集合在库行数与传入块数吻合（防在库状态漂移时误跳过重建）
    cur_set = current_derivation(conn, capture_id, DerivationKind.EXTRACTION)
    if cur_set is not None:
        sql_set = "SELECT basis, revision FROM derived_sets WHERE derivation_id=?"
        set_row = conn.execute(sql_set, (cur_set,)).fetchone()
        recorded = _parse_op_basis(set_row["basis"]) if set_row is not None else None
        if (
            recorded is not None
            and recorded.blocks_sha256 == digest
            and recorded.origins == origins_key
            and recorded.declared == basis
        ):
            sql_current_rows = "SELECT origin, derivation_id FROM documents WHERE capture_id=?"
            rows = conn.execute(sql_current_rows, (capture_id,)).fetchall()
            n_scope = sum(
                1
                for r in rows
                if r["derivation_id"] == cur_set
                and (scope is None or effective_content_origin(r["origin"]) in scope)
            )
            if n_scope == len(kept):
                return BlockWriteStats(
                    blocks=len(kept),
                    written=0,
                    reused=n_scope,
                    preserved=0,
                    revision=int(set_row["revision"]),
                    derivation_id=cur_set,
                    no_op=True,
                )

    # 翻转前的当前集合行 = 替换/迁移的作用对象（prev 为 None 时当前行 =
    # legacy NULL 行；更早的历史集合行不动——不复活已替换内容）
    prev_set = cur_set
    sql_existing = (
        "SELECT doc_id, ord, text, origin, meta, start_ms, end_ms, derivation_id "
        "FROM documents WHERE capture_id=?"
    )
    existing = conn.execute(sql_existing, (capture_id,)).fetchall()
    current_rows = [
        r
        for r in existing
        if (r["derivation_id"] is None if prev_set is None else r["derivation_id"] == prev_set)
    ]
    derivation_id = new_derivation(
        conn,
        capture_id,
        DerivationKind.EXTRACTION,
        basis=_record_op_basis(digest, origins_key, basis),
    )

    preserved_rows: list[sqlite3.Row] = []
    scope_rows: list[sqlite3.Row] = []
    for row in current_rows:
        if scope is not None and effective_content_origin(row["origin"]) not in scope:
            preserved_rows.append(row)
        else:
            scope_rows.append(row)
    # 作用域外当前行：原 doc_id/内容全不动，只迁入新集合（仍是当前）
    sql_migrate = "UPDATE documents SET derivation_id=? WHERE doc_id=?"
    for row in preserved_rows:
        conn.execute(sql_migrate, (derivation_id, row["doc_id"]))

    # doc_id 复用匹配：普通桶 = (ord, text)，绑定图像的 OCR 另加帧 SHA 与采样时刻。
    # O(E+N)；NULL ord 历史行无从对位，
    # 留在旧集合作历史）。仅限翻转前当前集合的作用域行——作用域外保留行
    # 不参与匹配（防新块按 (ord, text) 撞号吃掉 OCR/来源字幕行的 doc_id）
    candidates: dict[tuple[int, str], list[str]] = {}
    ocr_candidates: dict[tuple[int, str, tuple[str, int | None, int | None]], list[str]] = {}
    for row in scope_rows:
        ord_value = row["ord"]
        if ord_value is None:
            continue
        bucket = candidates.setdefault((int(ord_value), row["text"]), [])
        bucket.append(row["doc_id"])
        frame_identity = _ocr_frame_identity(
            row["origin"], row["meta"], row["start_ms"], row["end_ms"]
        )
        if frame_identity is not None:
            frame_bucket = ocr_candidates.setdefault(
                (int(ord_value), row["text"], frame_identity), []
            )
            frame_bucket.append(row["doc_id"])
    for bucket in (*candidates.values(), *ocr_candidates.values()):
        bucket.reverse()
    chosen: dict[int, str] = {}
    used: set[str] = set()
    for index, block in enumerate(kept):
        frame_identity = _ocr_frame_identity(
            block.origin, block.meta, block.start_ms, block.end_ms
        )
        bucket = (
            ocr_candidates.get((block.ord, block.text, frame_identity))
            if frame_identity is not None
            else candidates.get((block.ord, block.text))
        )
        while bucket:
            doc_id = bucket.pop()
            if doc_id not in used:
                chosen[index] = doc_id
                used.add(doc_id)
                break

    written = 0
    reused = 0
    sql_reuse = "UPDATE documents SET kind=?, origin=?, section=?, anchor=?, meta=?, start_ms=?, end_ms=?, derivation_id=? WHERE doc_id=?"  # noqa: E501
    sql_insert = "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text, kind, origin, section, anchor, meta, derivation_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"  # noqa: E501
    for index, block in enumerate(kept):
        doc_id = chosen.get(index)
        if doc_id is not None:
            conn.execute(
                sql_reuse,
                (
                    block.kind,
                    block.origin,
                    _section_json(block.section),
                    block.anchor,
                    _meta_json(block.meta),
                    block.start_ms,
                    block.end_ms,
                    derivation_id,
                    doc_id,
                ),
            )
            reused += 1
            continue
        conn.execute(
            sql_insert,
            (
                new_ulid(),
                capture_id,
                block.ord,
                block.start_ms,
                block.end_ms,
                block.text,
                block.kind,
                block.origin,
                _section_json(block.section),
                block.anchor,
                _meta_json(block.meta),
                derivation_id,
            ),
        )
        written += 1
    sql_revision = "SELECT revision FROM derived_sets WHERE derivation_id=?"
    revision = int(conn.execute(sql_revision, (derivation_id,)).fetchone()["revision"])
    return BlockWriteStats(
        blocks=len(kept),
        written=written,
        reused=reused,
        preserved=len(preserved_rows),
        revision=revision,
        derivation_id=derivation_id,
        no_op=False,
    )


def summary_input_blocks(conn: sqlite3.Connection, capture_id: str) -> list[sqlite3.Row]:
    """该 capture 当前集合的全部块，按 ord 序（T10 摘要输入的纯供给端）。

    - 「当前集合」= ``derivation_id IS NULL``（从未重建）或所属 extraction
      集合 ``is_current=1``（条件文本与 derivations.CURRENT_DOCS_CONDITION_
      TEXT 逐字一致，内联使用）；全部 origin 一起返回（source/asr/ocr
      混合的当前正文）；
    - **不截断**：60000 字符预算的分层裁剪归 T10，本函数忠实返回全量，
      由消费方决定读多少、如何说明所读范围；
    - 行字段：doc_id/ord/kind/origin/section(JSON)/anchor/meta(JSON)/
      start_ms/end_ms/text/derivation_id；NULL ord 的历史形态排在段首
      （与检索排序一致）。
    """
    sql = "SELECT doc_id, ord, kind, origin, section, anchor, meta, start_ms, end_ms, text, derivation_id FROM documents WHERE capture_id=? AND (documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1)) ORDER BY documents.ord IS NULL, documents.ord, documents.doc_id"  # noqa: E501
    return conn.execute(sql, (capture_id,)).fetchall()


# ---------------------------------------------------------------------------
# index_capture_vector（jobs.kind=index 增量任务）
# ---------------------------------------------------------------------------


def _default_permissions_json() -> str:
    """登记 index job 的权限快照：默认全 False（向量嵌入不涉及授权闸门；
    有额外需要时由调用方显式传入 jobs.permissions 形态）。"""
    return json.dumps(PermissionSnapshot(False, False, False).to_json())


def _job_transition(
    conn: sqlite3.Connection,
    job_id: str,
    target: JobState,
    *,
    error_category: str | None = None,
) -> str:
    """job 状态转移（与 JobQueue.transition 同语义：白名单校验、
    retryable_failure 时 attempts+1 且耗尽自动落 unavailable、脱敏类别必填）。
    返回最终落点状态值。"""
    row = conn.execute(
        "SELECT state, attempts, max_attempts, last_error FROM jobs WHERE job_id=?",
        (job_id,),
    ).fetchone()
    if row is None:
        raise JobNotFound(job_id)
    current = JobState(row["state"])
    final = target
    attempts = int(row["attempts"])
    if final is JobState.RETRYABLE_FAILURE:
        attempts += 1
        if attempts >= int(row["max_attempts"]):
            final = JobState.UNAVAILABLE
    transition_state(current, final)
    if error_category is not None:
        validate_error_category(error_category)
    if final in FAILURE_STATES and error_category is None:
        msg = f"转入 {final.value} 必须提供 error_category（脱敏类别）"
        raise ValueError(msg)
    new_last_error = (
        error_category
        if error_category is not None or final in FAILURE_STATES
        else row["last_error"]
    )
    with _maybe_transaction(conn):
        conn.execute(
            "UPDATE jobs SET state=?, last_error=?, attempts=?, "
            "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
            (final.value, new_last_error, attempts, job_id),
        )
    return final.value


def index_capture_vector(
    conn: sqlite3.Connection,
    capture_id: str,
    *,
    provider: EmbeddingProvider | None = None,
    owner: str | None = None,
    stopping: Callable[[], bool] | None = None,
) -> IndexVectorResult:
    """登记（并可选执行）该 capture 的增量向量任务。

    - 登记：``jobs.kind='index'``、state=queued、capture_id/resource_id 就位；
      **幂等**——同 capture 已有活跃（非终态）index job 时不重复登记，
      返回既有 job（``registered=False, reason='existing_active_job'``）；
    - capture 无检索单元 → 不登记（``reason='no_documents'``，诚实 no-op）；
    - ``provider`` 注入且任务处于 queued → 同步执行：状态机走
      queued → probing → metadata_saved → processing →（向量构建）→
      completed；构建异常如实落 retryable_failure（internal_error）并
      重新抛出。非 queued 的活跃任务不执行（执行属 runner/显式重试）。
    """
    capture_row = conn.execute(
        "SELECT resource_id FROM captures WHERE capture_id=?", (capture_id,)
    ).fetchone()
    if capture_row is None:
        raise UnknownCapture(f"capture 不存在: {capture_id}")
    # 判定口径 = **当前集合**行数（历史派生行不算可索引内容；全量重写成
    # 空集合的 capture 如实 no_documents，不为历史行登记空任务）
    sql_doc_count = "SELECT COUNT(*) AS n FROM documents WHERE capture_id=? AND (documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1))"  # noqa: E501
    doc_count = conn.execute(sql_doc_count, (capture_id,)).fetchone()["n"]
    if doc_count == 0 and owner is not None:
        with _maybe_transaction(conn, immediate=True):
            # A previous pass can be invalidated by replacement with an empty source.
            # Check again after acquiring the lock and close only our own queued job.
            if not conn.execute(sql_doc_count, (capture_id,)).fetchone()["n"]:
                pending = conn.execute(
                    "SELECT job_id FROM jobs WHERE capture_id=? AND kind='index' "
                    "AND state='queued' AND owner=?",
                    (capture_id, owner),
                ).fetchone()
                if pending:
                    _job_transition(conn, pending[0], JobState.CANCELLED)
                    return IndexVectorResult(
                        pending[0], capture_id, False, "cancelled", "no_documents", None
                    )
                return IndexVectorResult(None, capture_id, False, None, "superseded", None)
    elif doc_count == 0:
        return IndexVectorResult(
            job_id=None,
            capture_id=capture_id,
            registered=False,
            state=None,
            reason="no_documents",
            indexed=None,
        )
    active = None
    if owner is not None:
        active = conn.execute(
            "SELECT job_id, state FROM jobs WHERE capture_id=? AND kind='index' AND owner=? "
            "AND state NOT IN ('completed', 'unavailable', 'cancelled') "
            "ORDER BY CASE WHEN state='queued' THEN 0 ELSE 1 END, created_at DESC, job_id DESC "
            "LIMIT 1",
            (capture_id, owner),
        ).fetchone()
    if active is None and owner is None:
        active = conn.execute(
            "SELECT job_id, state FROM jobs WHERE capture_id=? AND kind='index' "
            "AND state NOT IN ('completed', 'unavailable', 'cancelled') "
            "ORDER BY CASE WHEN state='queued' THEN 0 ELSE 1 END, created_at DESC, job_id DESC "
            "LIMIT 1",
            (capture_id,),
        ).fetchone()
    if active is None and owner is not None:
        # The claimed task may have been cancelled while the worker was opening its DB.
        return IndexVectorResult(None, capture_id, False, None, "superseded", None)
    if active is not None:
        job_id, state_value, registered, reason = (
            active["job_id"],
            active["state"],
            False,
            "existing_active_job",
        )
    else:
        job_id = new_ulid()
        with _maybe_transaction(conn):
            conn.execute(
                "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions) "
                "VALUES (?, ?, ?, 'index', 'queued', ?)",
                (
                    job_id,
                    capture_row["resource_id"],
                    capture_id,
                    _default_permissions_json(),
                ),
            )
        state_value, registered, reason = "queued", True, None

    indexed: int | None = None
    if provider is not None and state_value == "queued":
        state_value, indexed = _build_index(
            conn, provider, capture_id, job_id, owner=owner, stopping=stopping
        )
    return IndexVectorResult(
        job_id=job_id,
        capture_id=capture_id,
        registered=registered,
        state=state_value,
        reason=reason,
        indexed=indexed,
    )


def _build_index(
    conn: sqlite3.Connection,
    provider: EmbeddingProvider,
    capture_id: str,
    job_id: str,
    *,
    owner: str | None,
    stopping: Callable[[], bool] | None,
) -> tuple[str, int | None]:
    """Only the current lease can finish the job, including on normal desktop shutdown."""
    def current_state() -> str:
        row = conn.execute(
            "SELECT state FROM jobs WHERE job_id=? AND kind='index' AND owner IS ?",
            (job_id, owner),
        ).fetchone()
        return row[0] if row else "superseded"

    with _maybe_transaction(conn, immediate=True):
        state = current_state()
        if state != "queued":
            return state, None
        _job_transition(conn, job_id, JobState.PROBING)
        _job_transition(conn, job_id, JobState.METADATA_SAVED)
        _job_transition(conn, job_id, JobState.PROCESSING)

    try:
        with (
            prepare_capture_vectors(conn, provider, capture_id) as publish,
            _maybe_transaction(conn, immediate=True),
        ):
            state = current_state()
            if state != "processing":
                return state, None
            if not (stopping and stopping()):
                count = publish()
                return _job_transition(conn, job_id, JobState.COMPLETED), count
    except Exception as exc:
        if not isinstance(exc, SourceChanged) and not (stopping and stopping()):
            with _maybe_transaction(conn, immediate=True):
                state = current_state()
                if state != "processing":
                    return state, None
                _job_transition(
                    conn, job_id, JobState.RETRYABLE_FAILURE, error_category="internal_error"
                )
            raise
    # A changed input or a normal stop discards unpublished local vectors. Never
    # spend a retry, touch a paid job or reverse a cancellation. The worker releases
    # its lease in the usual path after this compensating update.
    from siftark.jobs.states import INDEX_COMPENSATING_TRANSITIONS, IllegalTransition

    with _maybe_transaction(conn, immediate=True):
        state = current_state()
        if state != JobState.PROCESSING.value:
            return state, None
        if JobState.QUEUED not in INDEX_COMPENSATING_TRANSITIONS.get(
            JobState.PROCESSING, frozenset()
        ):
            raise IllegalTransition("illegal index compensating transition")
        conn.execute(
            "UPDATE jobs SET state='queued',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
            "WHERE job_id=? AND kind='index' AND owner IS ? AND state='processing'",
            (job_id, owner),
        )
        return current_state(), None


# ---------------------------------------------------------------------------
# markdown → 正文段（手动导入 MD 与存量修复共用切分）
# ---------------------------------------------------------------------------


def markdown_paragraphs(text: str) -> list[str]:
    """Markdown 正文切段：剥 BOM 与 YAML frontmatter，按空行分段，段内
    换行保留、逐段 strip、空段丢弃。

    宽容口径：开头 ``---`` 无闭合线 → 全文当正文（宁多存不丢正文）。
    手动导入的裸 Markdown（无 frontmatter）原样切分——Markdown 是已取得
    的正文（coverage_mode=full_text，不标 extract_failed；该决策在
    orchestrator 接线点落地，本函数只负责切分）。
    """
    cleaned = text.removeprefix("\ufeff")
    lines = cleaned.splitlines()
    first = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first is None:
        return []
    start = first
    if lines[first].strip() == "---":
        close = next((j for j in range(first + 1, len(lines)) if lines[j].strip() == "---"), None)
        if close is not None:
            start = close + 1
    paragraphs: list[str] = []
    current: list[str] = []
    for line in lines[start:]:
        if line.strip():
            current.append(line)
        elif current:
            paragraphs.append("\n".join(current).strip())
            current = []
    if current:
        paragraphs.append("\n".join(current).strip())
    return [p for p in paragraphs if p]


# ---------------------------------------------------------------------------
# 存量缺索引：dry-run 清单 + 幂等修复（原始文件不改写）
# ---------------------------------------------------------------------------


def _missing_index_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """有 source_text artifact 但 documents=0 的 capture（按时间序）。"""
    return conn.execute(
        "SELECT c.capture_id, c.resource_id, c.adapter, c.coverage_mode, "
        "a.path AS artifact_path, a.sha256 AS artifact_sha256 "
        "FROM captures c "
        "JOIN artifacts a ON a.capture_id = c.capture_id AND a.kind = 'source_text' "
        "WHERE NOT EXISTS (SELECT 1 FROM documents d WHERE d.capture_id = c.capture_id) "
        "ORDER BY c.captured_at, c.capture_id, a.artifact_id"
    ).fetchall()


def dry_run_missing_indexes(root: str | Path) -> list[RepairItem]:
    """列出存量缺索引的 capture（只读：catalog 查询 + 原件只读）。

    判定范围 = 有 ``source_text`` artifact 且 documents=0（R01-2 反例类：
    HTML/MD 导入 completed 但 documents=0）。已有检索单位、无 source_text
    （如仅 source_html 的提取失败 capture、纯登记的 file 资源）不在列。
    ``RepairItem.status`` 见 :data:`REPAIR_STATUSES`；``paragraphs`` 为
    可修复时将写入的段数预览。
    """
    library_root = Path(root)
    catalog = library_root / "catalog.sqlite"
    if not catalog.is_file():
        raise IndexingError("catalog_missing", detail=str(catalog))
    conn = catalog_connect(catalog)
    try:
        rows = _missing_index_rows(conn)
    finally:
        conn.close()
    items: list[RepairItem] = []
    seen: set[str] = set()
    objects_root = (library_root / "objects").resolve()
    for row in rows:
        if row["capture_id"] in seen:
            continue  # 同 capture 多 source_text 行只取首条
        seen.add(row["capture_id"])
        artifact_abs = (
            library_root / "objects" / str(row["resource_id"]) / str(row["artifact_path"])
        )
        status = "ok"
        paragraphs = 0
        try:
            resolved = artifact_abs.resolve()
            resolved.relative_to(objects_root)
        except ValueError:
            status = "path_unsafe"
        else:
            if not resolved.is_file():
                status = "file_missing"
            else:
                data = resolved.read_bytes()
                try:
                    body = data.decode("utf-8")
                except UnicodeDecodeError:
                    status = "unreadable"
                else:
                    paragraphs = len(markdown_paragraphs(body))
                    if paragraphs == 0:
                        status = "empty_body"
        items.append(
            RepairItem(
                capture_id=row["capture_id"],
                resource_id=row["resource_id"],
                adapter=row["adapter"],
                coverage_mode=row["coverage_mode"],
                artifact_path=artifact_abs,
                artifact_sha256=row["artifact_sha256"],
                status=status,
                paragraphs=paragraphs,
            )
        )
    return items


def repair_missing_indexes(root: str | Path) -> RepairReport:
    """幂等修复存量缺索引：从已存 source_text 重建 documents span 并登记
    向量增量任务。

    - **只写 catalog 行**（documents + jobs），绝不改写盘上任何文件
      （验收：修复前后全库 SHA256 逐字节相同）；
    - 幂等：修复后 documents>0，再跑 dry-run 为空 → repaired=()；
    - 单条失败不牵连其余（各自独立事务）；失败/跳过原因脱敏
      （internal_error/decode_error 或 REPAIR_STATUSES 之一），失败者
      documents 保持 0（零残留，不污染索引）。
    """
    items = dry_run_missing_indexes(root)
    conn = catalog_connect(Path(root) / "catalog.sqlite")
    repaired: list[RepairOutcome] = []
    skipped: list[RepairOutcome] = []
    failed: list[RepairOutcome] = []
    try:
        for item in items:
            if item.status != "ok":
                skipped.append(RepairOutcome(item, "skipped", item.status, 0))
                continue
            try:
                body = item.artifact_path.read_bytes().decode("utf-8")
                paragraphs = markdown_paragraphs(body)
                if not paragraphs:
                    skipped.append(RepairOutcome(item, "skipped", "empty_body", 0))
                    continue
                stats = write_document_spans(conn, item.capture_id, paragraphs)
                index_capture_vector(conn, item.capture_id)
                repaired.append(RepairOutcome(item, "repaired", None, stats.spans))
            except UnicodeDecodeError:
                skipped.append(RepairOutcome(item, "skipped", "decode_error", 0))
            except Exception:  # noqa: BLE001 — 单条隔离：脱敏记录后继续其余
                failed.append(RepairOutcome(item, "failed", "internal_error", 0))
    finally:
        conn.close()
    return RepairReport(repaired=tuple(repaired), skipped=tuple(skipped), failed=tuple(failed))
