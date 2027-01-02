"""混合检索与融合排序（任务卡 P3-4）：keyword 三通道 + 向量 KNN 的统一出口。

设计依据（核验报告 §10.2 + §10.3 + 任务卡原文）：

- **不能只靠向量**：型号、精确金额、代码标识符与版本号经常需要关键词
  命中；也不能只用三字符索引（两字中文词靠 LIKE 回退，P3-2 已交付）。
  因此融合策略先做**查询分类**（:func:`classify_query`）：
- **precise 档**（查询含数字/型号/版本号形态或带引号/书名号）：keyword
  命中在前（FTS/LIKE 原排序不动），向量命中只补充 keyword 未覆盖的 doc
  （按 distance 升序）排在全部 keyword 命中之后——「v2.11.3」「X-100」
  这类查询**关键词命中永远第一**，语义相近但无关键词的 doc 只能补尾；
- **semantic 档**（其余查询）：RRF（Reciprocal Rank Fusion，k=60）——
  keyword 排名表与 vector 排名表各贡献 ``1/(60+rank)``（rank 为 0 基
  位次，与 FTS 通道 ``1/(1+位次)`` 的 0 基口径一致），双通道命中取两表
  之和（天然加分）；metadata 通道不参与 RRF（无排名依据），仍垫底。

score 口径（诚实标注）：

- ``final_score`` **只在本次查询内有意义，跨查询不可比**（RRF 分与
  keyword 位次分都不是绝对相关度）；precise 档 keyword 命中的
  final_score 沿用其通道口径分（FTS 位次分 / LIKE 0.5 / metadata 0.6），
  向量补充分固定 :data:`VECTOR_SUPPLEMENT_SCORE`（0.3，无关键词口径可
  沿用，排在全部 keyword 命中之后，只作展示不参与排序）；
- ``vec_distance`` 是 vec0 的 L2 距离（越小越近），**不是相似度分数**。

降级透明（向量是增强不是依赖）：embedder 为 None、vec 表缺失、扩展
挂载失败或 embedder 抛其他异常 → 一律跳过向量通道、mode 注明
``keyword_only(<原因>)``，绝不把检索整体炸掉；原因字符串只含脱敏类别
（VecIndexError.category 或异常类型名），不含向量内容与原始报错。

每资源 ≤3 段 / 总量 ≤50 **融合后再裁**（沿用 P3-2 常量：keyword 结果
先按原限额取出，融合排序后对合并列表统一执行同一组限额）。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass

from siftark.catalog.evidence import (
    SOURCE_TITLE_SQL,
    TEXT_CAPTURE_SQL,
    safe_document_text,
)
from siftark.contracts import effective_content_origin
from siftark.search.embeddings import EmbeddingProvider
from siftark.search.keyword import (
    MAX_HITS_PER_RESOURCE,
    MAX_TOTAL_HITS,
    KeywordHit,
    _clean_opt_title,
    _derived_sets_ready,
    _filter_sql,
    _has_significant,
    _hydrate_keyword_candidate,
    _KeywordCandidate,
    _origin_select_sql,
    _search_keyword_candidates,
    _snippet_from_clean,
    _validate_filters,
)
from siftark.search.scope import (
    _SELECTED_CAPTURE_JSON_SQL,
    _SELECTED_CAPTURE_SQL,
    SearchScope,
    resolve_selected_capture_filter,
    scope_where,
    selected_capture_ids,
    selected_capture_ids_json,
)
from siftark.search.vecindex import VecIndexError, query_vec, query_vec_in_memory

_DEFAULT_QUERY_VEC = query_vec

__all__ = [
    "CHANNEL_VECTOR",
    "DEFAULT_VEC_TOP_K",
    "MAX_SCOPED_VEC_K",
    "MAX_VECTOR_L2_DISTANCE",
    "RRF_K",
    "VECTOR_SUPPLEMENT_SCORE",
    "HybridHit",
    "HybridOutcome",
    "classify_query",
    "search_hybrid",
]

logger = logging.getLogger(__name__)

#: RRF 常数 k（Cormack et al. 2009 的经典经验值 60；rank 取 0 基位次 →
#: 第 1 名贡献 1/60，双通道第 1 名 = 1/60 + 1/(60+vec_rank)）
RRF_K = 60

#: precise 档向量补充分的固定分（低于 metadata 0.6 与 LIKE 0.5——补充行
#: 本就排在全部 keyword 命中之后，分值只作展示，不参与排序）
VECTOR_SUPPLEMENT_SCORE = 0.3

#: 向量通道名（'fts'/'like'/'metadata' 之外的第 4 通道；channels 集合成员）
CHANNEL_VECTOR = "vector"

#: 向量 KNN 取回条数默认值（融合前截断；两表都截断后做 RRF 是标准做法）
DEFAULT_VEC_TOP_K = 40

#: scope 下受控补候选的单轮 KNN 上限（从 vec_top_k 起逐轮翻倍到此封顶：
#: 「继续取→过滤→直到预算或耗尽」，V13/V15——禁止取前 N 后过滤返回空）
MAX_SCOPED_VEC_K = 2000

#: 单位归一化向量的 L2 距离相关度阈值（L2=1.22 ≈ 余弦相似度 0.256；
#: 低于此阈值的无意义乱码/完全无关向量不作语义补充，避免整库倾倒）
MAX_VECTOR_L2_DISTANCE = 1.22

#: 参与 RRF 优先加权的元数据子类型（标题/个人命名/笔记/标签/作者）
_HIGH_PRIORITY_META_KINDS: frozenset[str] = frozenset(
    {"title", "user_title", "note", "tag", "author"}
)
_META_KIND_ORDER: dict[str, int] = {
    "user_title": 0,
    "title": 1,
    "note": 2,
    "tag": 3,
    "author": 4,
    "published_at": 5,
    "captured_at": 6,
}

#: 查询分类的精确形态正则（命中任一 → precise；§10.2：型号/金额/版本号/
#: 代码标识符需要关键词命中；引号/书名号 = 用户手动锚定精确短语）
_PRECISE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\d+(?:\.\d+)+"),  # 版本号：v2.11.3 / 2.11 / 2026.10.04
    re.compile(r"[A-Za-z][-–]?\d"),  # 型号：字母+数字连写或经单个连字符（A5/M3/X-100）
    re.compile(r"\d+(?:\.\d+)?\s*[%％]"),  # 百分数：0.5% / 50 %
    re.compile(r"[￥$¥]\s*\d|\d+(?:\.\d+)?\s*[元块]"),  # 金额：￥199 / 199元
    re.compile(r"\d{4,}"),  # ≥4 位连续数字：8848 / 20261004
    re.compile(r'["\'“”‘’「」『』《》]'),  # 引号/书名号（含 CJK 弯引号）
)


def classify_query(query: str) -> str:
    """查询分类：``'precise'``（关键词命中优先）| ``'semantic'``（RRF 融合）。

    含版本号/型号/百分数/金额/≥4 位数字等精确形态，或带引号/书名号 →
    precise；否则 semantic。纯中文自然语言问题（「怎么搭建知识库」）
    落 semantic 档。
    """
    return "precise" if any(p.search(query) for p in _PRECISE_PATTERNS) else "semantic"


@dataclass(frozen=True)
class HybridHit(KeywordHit):
    """混合检索命中（:class:`~siftark.search.keyword.KeywordHit` 子类）。

    keyword 命中字段全保留（``score``/``channel`` 仍是原通道口径），追加
    融合三字段：

    - ``vec_distance``：该 doc 在本轮向量 KNN 的 L2 距离（仅进入向量
      结果的命中非 None；越小越近，不是相似度分数）；
    - ``final_score``：融合排序分（口径见模块 docstring——只在本次查询
      内有意义，跨查询不可比）；
    - ``channels``：命中通道集（'fts'/'like'/'metadata'/'user_note'/
      'user_title'/'vector' 的非空子集；双通道命中 = keyword 通道在前、
      'vector' 在后）。
    """

    vec_distance: float | None = None
    final_score: float = 0.0
    channels: tuple[str, ...] = ()


@dataclass(frozen=True)
class HybridOutcome:
    """混合检索结果（:class:`~siftark.search.keyword.KeywordOutcome`
    兼容结构：hits/total/mode/note 字段同名同义）。

    ``mode``：``'hybrid_precise(<kw_mode>)'`` / ``'hybrid_semantic(<kw_mode>)'``
    （``<kw_mode>`` 为 keyword 侧通道组合）；向量通道未参与时降级为
    ``'keyword_only(<原因>)'``（no_embedder / vec_table_missing /
    extension_load_failed / vec_query_failed(<异常类型名>)）。
    """

    hits: tuple[HybridHit, ...]
    total: int
    mode: str
    note: str | None = None


# ---------------------------------------------------------------------------
# 向量通道（降级透明：任何失败都归一为脱敏原因字符串，不炸整体检索）
# ---------------------------------------------------------------------------


def _vec_pairs(
    conn: sqlite3.Connection,
    embedder: EmbeddingProvider,
    stripped: str,
    *,
    vec_top_k: int,
    max_vec_distance: float | None = MAX_VECTOR_L2_DISTANCE,
) -> tuple[list[tuple[str, float]], str | None]:
    """向量 KNN；成功返回 ``(pairs, None)``，降级返回 ``((), 原因)``。

    原因只含脱敏类别：VecIndexError.category（vec 表缺失 / 扩展挂载
    失败）或 ``vec_query_failed(<异常类型名>)``（embedder 抛其他异常——
    向量是增强不是依赖，如实降级不炸）。
    """
    try:
        pairs = query_vec(conn, embedder, stripped, top_k=vec_top_k)
        if max_vec_distance is not None:
            pairs = [(doc_id, dist) for doc_id, dist in pairs if dist <= max_vec_distance]
        return pairs, None
    except VecIndexError as exc:
        return [], exc.category
    except Exception as exc:  # noqa: BLE001 —— 向量通道整体降级（模式注记可追溯）
        logger.warning("向量通道降级（%s：%s）", type(exc).__name__, exc)
        return [], f"vec_query_failed({type(exc).__name__})"


#: 向量补充行的元数据查询（filters 经 keyword._filter_sql 生成同一 WHERE；
#: origin_select 由 keyword._origin_select_sql 提供固定字面量——v5 前旧库
#: 为 NULL AS origin，旧行 origin 语义本就是 NULL=source）
_SUPPLEMENT_SQL = f"""
SELECT d.doc_id, d.capture_id, d.text, d.ord, {{origin_select}},
       r.resource_id, {SOURCE_TITLE_SQL} AS title, r.platform, r.content_type,
       c.coverage_mode
FROM documents d
JOIN captures c ON c.capture_id = d.capture_id
JOIN resources r ON r.resource_id = c.resource_id
WHERE d.doc_id IN ({{placeholders}}){{extra_where}}{TEXT_CAPTURE_SQL}
"""


def _supplement_rows(
    conn: sqlite3.Connection,
    doc_ids: list[str],
    extra_where: str,
    extra_params: list[str],
    *,
    append_current_version: bool = False,
    selected_json: str | None = None,
) -> dict[str, sqlite3.Row]:
    """向量补充目标的 doc 行（过滤在此生效——query_vec 本身不支持过滤）。

    ``extra_where`` 为空（scope 全开放或无 filters）时不加任何条件；
    ``append_current_version=True`` 只给**旧调用形态**（filters/include_history
    路径）追加当前版本条件；scope 路径的 docs 片段已自带当前集合条件，
    传 False（避免重复追加）。
    """
    if not doc_ids:
        return {}
    placeholders = ",".join("?" * len(doc_ids))
    bound_params = list(extra_params)
    if append_current_version:
        # R02-T06：向量补充行剔除非当前版本（与 keyword 正文通道同范围；
        # 复用缓存的 selected_capture 集合，避免重复全表扫描 documents）
        if selected_json is None:
            selected_json = selected_capture_ids_json(
                conn, include_derived_sets=_derived_sets_ready(conn)
            )
        extra_where = extra_where + _SELECTED_CAPTURE_JSON_SQL
        bound_params.append(selected_json)
    sql = _SUPPLEMENT_SQL.format(
        placeholders=placeholders,
        extra_where=extra_where,
        origin_select=_origin_select_sql(conn),
    )
    return {str(row["doc_id"]): row for row in conn.execute(sql, (*doc_ids, *bound_params))}


def _scoped_vec_pairs(
    conn: sqlite3.Connection,
    embedder: EmbeddingProvider,
    stripped: str,
    *,
    docs_where: str,
    scope_params: list[str],
    start_k: int,
    target: int,
    allowed_capture_ids: frozenset[str] | None = None,
    max_vec_distance: float | None = MAX_VECTOR_L2_DISTANCE,
) -> tuple[list[tuple[str, float]], str | None, dict[str, sqlite3.Row]]:
    """scope 下的向量通道：**受控补候选**（契约 §3.1）。

    vec0 的 KNN 无法在虚拟表内联 scope 条件，若「取前 N → 过滤 →返回」
    就会在已移除/历史候选占满前 N 时把有效命中挤掉（V13/V15 反例）。
    这里改为：优先走 ``query_vec_in_memory``（按 ``allowed_capture_ids``
    前置过滤再取 top-k），不可用时自动回退 ``sqlite-vec``；每轮仍用
    ``docs_where`` 与 ``max_vec_distance`` 过滤，未到目标且未耗尽且最远
    距离未越阈值则翻倍继续取（上限 :data:`MAX_SCOPED_VEC_K`）。

    返回 ``(eligible_pairs, None, rows)``（eligible 按 KNN 距离序、全部通过
    scope 与距离阈值、至多 ``target`` 条）或降级 ``([], 原因, {})``。
    """
    bounded_target = max(1, min(target, MAX_SCOPED_VEC_K))
    k = max(1, min(start_k, MAX_SCOPED_VEC_K))
    while True:
        try:
            if query_vec is not _DEFAULT_QUERY_VEC:
                pairs = query_vec(conn, embedder, stripped, top_k=k)
            else:
                pairs = query_vec_in_memory(
                    conn,
                    embedder,
                    stripped,
                    top_k=k,
                    allowed_capture_ids=allowed_capture_ids,
                )
        except VecIndexError as exc:
            return [], exc.category, {}
        except Exception as exc:  # noqa: BLE001 —— 向量通道整体降级（脱敏类别）
            logger.warning("向量通道降级（%s：%s）", type(exc).__name__, exc)
            return [], f"vec_query_failed({type(exc).__name__})", {}
        # pairs 按 L2 距离升序：一旦尾部已超过相关度阈值，后续整库只会更远，立即截停
        beyond_cutoff = (
            max_vec_distance is not None
            and bool(pairs)
            and pairs[-1][1] > max_vec_distance
        )
        within_cutoff = (
            [(doc_id, dist) for doc_id, dist in pairs if dist <= max_vec_distance]
            if max_vec_distance is not None
            else pairs
        )
        rows = _supplement_rows(
            conn, [doc_id for doc_id, _distance in within_cutoff], docs_where, scope_params
        )
        eligible = [(doc_id, distance) for doc_id, distance in within_cutoff if doc_id in rows]
        exhausted = len(pairs) < k
        if exhausted or beyond_cutoff or len(eligible) >= bounded_target or k >= MAX_SCOPED_VEC_K:
            return eligible[:bounded_target], None, rows
        k = min(k * 2, MAX_SCOPED_VEC_K)


@dataclass(frozen=True)
class _HybridCandidate:
    """Internal lightweight hybrid candidate before title/snippet hydration."""

    keyword: _KeywordCandidate
    vec_distance: float | None = None
    final_score: float = 0.0
    channels: tuple[str, ...] = ()


@dataclass(frozen=True)
class _HybridCandidateOutcome:
    hits: tuple[_HybridCandidate, ...]
    total: int
    mode: str
    note: str | None = None


def _hydrate_hybrid_candidate(
    conn: sqlite3.Connection, candidate: _HybridCandidate
) -> HybridHit:
    """Hydrate and redact a single selected hybrid candidate."""
    kw_cand = candidate.keyword
    if kw_cand.kind == "vector_supplement":
        assert kw_cand.row is not None
        row = kw_cand.row
        try:
            raw_kind = row["kind"]
        except (KeyError, IndexError):
            raw_kind = None
        return HybridHit(
            doc_id=kw_cand.doc_id,
            resource_id=kw_cand.resource_id,
            capture_id=kw_cand.capture_id,
            title=(
                _clean_opt_title(kw_cand.raw_title)
                if isinstance(kw_cand.raw_title, str) and kw_cand.raw_title
                else kw_cand.raw_title
            ),
            platform=kw_cand.platform,
            content_type=kw_cand.content_type,
            coverage=kw_cand.coverage,
            # 无命中词可定位 → 段首窗口（对齐 keyword 引擎无命中定位的口径）
            snippet=_snippet_from_clean(safe_document_text(conn, row), []),
            score=kw_cand.score,
            channel=CHANNEL_VECTOR,
            origin=kw_cand.origin,
            kind=str(raw_kind) if raw_kind else "paragraph",
            vec_distance=candidate.vec_distance,
            final_score=candidate.final_score,
            channels=candidate.channels,
        )
    hit = _hydrate_keyword_candidate(conn, kw_cand)
    return _as_hybrid(
        hit,
        vec_distance=candidate.vec_distance,
        final_score=candidate.final_score,
        channels=candidate.channels,
    )


def _as_hybrid(hit: KeywordHit, **extra: object) -> HybridHit:
    """KeywordHit → HybridHit（父字段原样 + 融合字段覆盖式追加）。"""
    return HybridHit(**asdict(hit), **extra)  # type: ignore[arg-type]


def _search_hybrid_candidates(
    conn: sqlite3.Connection,
    query: str,
    *,
    embedder: EmbeddingProvider | None,
    limit_per_resource: int = MAX_HITS_PER_RESOURCE,
    total_limit: int | None = MAX_TOTAL_HITS,
    filters: Mapping[str, str] | None = None,
    vec_top_k: int = DEFAULT_VEC_TOP_K,
    include_history: bool = False,
    scope: SearchScope | None = None,
    max_vec_distance: float | None = MAX_VECTOR_L2_DISTANCE,
) -> _HybridCandidateOutcome:
    """Two-phase phase 1: fuse, rank, and slice hybrid candidates without redaction."""
    if scope is not None:
        if filters:
            msg = "scope 与 filters 不能同时提供（platform/content_type 请并入 scope）"
            raise ValueError(msg)
        if include_history:
            msg = "scope 与 include_history 不能同时提供（历史范围用 scope.history 表达）"
            raise ValueError(msg)
        docs_where, _res_where, scope_params = scope_where(scope)
    kw = _search_keyword_candidates(
        conn,
        query,
        limit_per_resource=limit_per_resource,
        total_limit=total_limit,
        filters=filters,
        include_history=include_history,
        scope=scope,
    )
    stripped = (query or "").strip()
    if not _has_significant(stripped):
        # 空查询口径与 keyword 引擎逐字一致（mode 'like' + 注记），不碰 embedder
        return _HybridCandidateOutcome((), 0, kw.mode, note=kw.note)

    notes: list[str] = [kw.note] if kw.note else []

    if embedder is None:
        pairs, degrade = [], "no_embedder"
    elif scope is not None:
        selected_json = kw.selected_json
        allowed_capture_ids = kw.selected_ids
        if scope.capture_id is not None:
            allowed_capture_ids = frozenset((scope.capture_id,))
        elif _SELECTED_CAPTURE_SQL in docs_where and selected_json is None:
            selected_json, allowed_capture_ids = selected_capture_ids(
                conn, include_derived_sets=True
            )
        resolved_docs_where, resolved_docs_params, _ = resolve_selected_capture_filter(
            conn,
            docs_where,
            scope_params,
            selected_json=selected_json,
            include_derived_sets=True,
        )
        # 受控补候选：向量预算固定封顶为 vec_top_k（不因 total_limit=None 膨胀至 2000）
        vec_target = max(1, vec_top_k)
        pairs, degrade, scoped_rows = _scoped_vec_pairs(
            conn,
            embedder,
            stripped,
            docs_where=resolved_docs_where,
            scope_params=resolved_docs_params,
            start_k=vec_top_k,
            target=vec_target,
            allowed_capture_ids=allowed_capture_ids,
            max_vec_distance=max_vec_distance,
        )
    else:
        pairs, degrade = _vec_pairs(
            conn,
            embedder,
            stripped,
            vec_top_k=vec_top_k,
            max_vec_distance=max_vec_distance,
        )

    if degrade is not None:
        mode = f"keyword_only({degrade})"
        notes.append(f"向量通道未参与：{degrade}")
        return _HybridCandidateOutcome(
            hits=tuple(_HybridCandidate(cand, channels=(cand.channel,)) for cand in kw.hits),
            total=kw.total,
            mode=mode,
            note="；".join(notes) or None,
        )

    # ---------------- 融合准备：排名表 / 距离表 / 补充行 ----------------
    vec_map = {doc_id: distance for doc_id, distance in pairs}  # doc_id → distance
    vec_rank = {doc_id: rank for rank, (doc_id, _) in enumerate(pairs)}
    kw_body = [cand for cand in kw.hits if cand.doc_id is not None]
    kw_meta = [cand for cand in kw.hits if cand.doc_id is None]
    kw_doc_ids = {cand.doc_id for cand in kw_body}

    if scope is not None:
        rows = {doc_id: row for doc_id, row in scoped_rows.items() if doc_id not in kw_doc_ids}
    else:
        extra_where, extra_params = _filter_sql(_validate_filters(filters))
        rows = _supplement_rows(
            conn,
            [doc_id for doc_id, _ in pairs if doc_id not in kw_doc_ids],
            extra_where,
            extra_params,
            append_current_version=not include_history,
            selected_json=kw.selected_json,
        )

    def supplement_candidate(doc_id: str, distance: float, final: float) -> _HybridCandidate:
        """向量补充行 → 轻量候选（keyword 未覆盖的 doc；段首窗口片段延迟脱敏）。"""
        row = rows[doc_id]
        return _HybridCandidate(
            keyword=_KeywordCandidate(
                doc_id=row["doc_id"],
                resource_id=row["resource_id"],
                capture_id=row["capture_id"],
                raw_title=row["title"],
                platform=row["platform"],
                content_type=row["content_type"],
                coverage=row["coverage_mode"],
                score=final,
                channel=CHANNEL_VECTOR,
                origin=effective_content_origin(row["origin"]),
                kind="vector_supplement",
                row=row,
            ),
            vec_distance=distance,
            final_score=final,
            channels=(CHANNEL_VECTOR,),
        )

    strategy = classify_query(stripped)

    if strategy == "precise":
        # keyword 命中在前（原排序不动，final_score 沿用通道口径分）；
        # 向量只补充未覆盖 doc（distance 升序）垫在全部 keyword 命中之后
        cands: list[_HybridCandidate] = []
        for cand in kw.hits:
            in_vec = cand.doc_id is not None and cand.doc_id in vec_map
            cands.append(
                _HybridCandidate(
                    keyword=cand,
                    vec_distance=vec_map.get(cand.doc_id) if in_vec else None,
                    final_score=cand.score,
                    channels=(cand.channel, CHANNEL_VECTOR) if in_vec else (cand.channel,),
                )
            )
        cands.extend(
            supplement_candidate(doc_id, distance, VECTOR_SUPPLEMENT_SCORE)
            for doc_id, distance in pairs
            if doc_id not in kw_doc_ids and doc_id in rows
        )
        mode = f"hybrid_precise({kw.mode})"
    else:
        # RRF：keyword 正文排名表 + 元数据通道（带精确/标题/笔记/标签优先加权）
        # + 向量排名表共同参与融合，杜绝精确标题/笔记/标签被大量向量结果埋在末尾。
        needle_lower = stripped.lower()
        kw_rank = {cand.doc_id: rank for rank, cand in enumerate(kw_body)}
        entries: list[tuple[float, int, str, _HybridCandidate]] = []
        for cand in kw_body:
            score = 1.0 / (RRF_K + kw_rank[cand.doc_id or ""])
            in_vec = cand.doc_id is not None and cand.doc_id in vec_rank
            if in_vec:
                score += 1.0 / (RRF_K + vec_rank[cand.doc_id or ""])
            # 精确命中资源标题段（ord=0）加权，确保搜精确标题必进前排
            if (
                cand.raw_title
                and cand.raw_title.strip().lower() == needle_lower
                and cand.row is not None
                and cand.row["ord"] == 0
            ):
                score += 1.5 / RRF_K
            entries.append(
                (
                    score,
                    0,
                    cand.doc_id or "",
                    _HybridCandidate(
                        keyword=cand,
                        vec_distance=vec_map.get(cand.doc_id) if in_vec else None,
                        final_score=score,
                        channels=(cand.channel, CHANNEL_VECTOR) if in_vec else (cand.channel,),
                    ),
                )
            )
        sorted_meta = sorted(
            kw_meta,
            key=lambda c: (
                0 if (c.raw_value or "").strip().lower() == needle_lower else 1,
                _META_KIND_ORDER.get(c.kind, 7),
                c.resource_id,
            ),
        )
        for meta_rank, cand in enumerate(sorted_meta):
            score = 1.0 / (RRF_K + meta_rank)
            if cand.kind in _HIGH_PRIORITY_META_KINDS:
                is_exact = (cand.raw_value or "").strip().lower() == needle_lower
                score += (1.5 if is_exact else 0.5) / RRF_K
            entries.append(
                (
                    score,
                    1,
                    f"meta:{cand.resource_id}:{cand.channel}",
                    _HybridCandidate(
                        keyword=cand,
                        final_score=score,
                        channels=(cand.channel,),
                    ),
                )
            )
        for doc_id, distance in pairs:
            if doc_id in kw_doc_ids or doc_id not in rows:
                continue
            score = 1.0 / (RRF_K + vec_rank[doc_id])
            entries.append((score, 2, doc_id, supplement_candidate(doc_id, distance, score)))
        entries.sort(key=lambda entry: (-entry[0], entry[1], entry[2]))
        cands = [entry[3] for entry in entries]
        mode = f"hybrid_semantic({kw.mode})"

    # total = 截断前命中总数：keyword 侧沿用引擎的截断前计数（kw.total），
    # 向量补充可能召回被 per-resource 限额裁掉的 keyword 命中（doc 级不重复
    # 地回到 merged），两者取大——只计 distinct 命中，不因通道重入而双计
    total = max(kw.total, len(cands))

    # 每资源 ≤3 段 / 总量 ≤50：融合排序后统一裁（沿用 keyword 限额纪律；
    # total_limit=None = 分页前不截断，retrieval 统一出口用）
    final_cands: list[_HybridCandidate] = []
    per_resource: dict[str, int] = {}
    for cand in cands:
        if total_limit is not None and len(final_cands) >= total_limit:
            break
        rid = cand.keyword.resource_id
        if per_resource.get(rid, 0) >= limit_per_resource:
            continue
        per_resource[rid] = per_resource.get(rid, 0) + 1
        final_cands.append(cand)
    return _HybridCandidateOutcome(tuple(final_cands), total, mode, note="；".join(notes) or None)


def search_hybrid(
    conn: sqlite3.Connection,
    query: str,
    *,
    embedder: EmbeddingProvider | None,
    limit_per_resource: int = MAX_HITS_PER_RESOURCE,
    total_limit: int | None = MAX_TOTAL_HITS,
    filters: Mapping[str, str] | None = None,
    vec_top_k: int = DEFAULT_VEC_TOP_K,
    include_history: bool = False,
    scope: SearchScope | None = None,
    max_vec_distance: float | None = MAX_VECTOR_L2_DISTANCE,
) -> HybridOutcome:
    """混合检索主入口：keyword 三通道（P3-2）+ 向量 KNN（P3-3）融合。

    :param conn: catalog 连接（row_factory=sqlite3.Row）
    :param query: 用户查询串（strip；空/仅标点 → 空 Outcome，与 keyword
        引擎口径一致，不触发 embedder）
    :param embedder: 向量提供方；None → 纯 keyword 降级
        （mode ``keyword_only(no_embedder)``）
    :param limit_per_resource: 每资源最多命中段数（**融合排序后**统一裁）
    :param total_limit: 总命中上限（同上，融合后再裁）；**None = 不截断**
        （分页统一出口 retrieval.search_scoped 用 None 取分页前全量，V19）
    :param filters: ``{platform, content_type}`` 精确过滤（白名单校验在
        keyword 引擎内；向量补充行在本函数按同一 WHERE 过滤）
    :param vec_top_k: 向量 KNN 取回条数（融合前截断；scope 下为受控
        补候选的起始批量，不足时逐轮翻倍）
    :param scope: R03-T08 统一范围——keyword 三通道与向量补充行全部在
        **候选生成之前**过滤；向量通道走受控补候选（继续取→过滤→直到
        预算或耗尽，禁止取前 N 后过滤返回空）。与 filters/include_history
        互斥（同时给出 ValueError）。
    :param max_vec_distance: 向量 L2 距离相关度阈值（默认
        :data:`MAX_VECTOR_L2_DISTANCE`；None 表示不设阈值）。
    :return: :class:`HybridOutcome`（hits 已按融合序 + 限额裁剪；
        total = 截断前 distinct 命中总数 = max(keyword 截断前计数,
        融合合并列表长度)，不因通道重入双计）
    """
    outcome = _search_hybrid_candidates(
        conn,
        query,
        embedder=embedder,
        limit_per_resource=limit_per_resource,
        total_limit=total_limit,
        filters=filters,
        vec_top_k=vec_top_k,
        include_history=include_history,
        scope=scope,
        max_vec_distance=max_vec_distance,
    )
    hits = tuple(_hydrate_hybrid_candidate(conn, cand) for cand in outcome.hits)
    return HybridOutcome(hits, outcome.total, outcome.mode, note=outcome.note)
