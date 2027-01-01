"""检索统一出口（R03-T08，契约 §3）：候选生成前范围过滤 + 有界分页。

search_scoped 是搜索（CLI/UI/MCP）、QA 证据收集（qa.answer）、导出选集
共用的**单一出口**：

- **候选生成之前**应用 SearchScope（软移除/当前集合/专题/标签/读状态/
  平台/内容类型/来源）——FTS/LIKE/元数据/向量四通道的候选 SQL 全部带
  scope 片段（keyword/hybrid 引擎的 ``scope=`` 参数）；向量通道不能在
  KNN 里直接过滤时走**受控补候选**（继续取→过滤→直到预算或耗尽），
  绝不「取前 N→过滤→返回空」（V13/V15 反例的根治位）；
- **分页**（契约 §3.2）：固定排序=引擎相关度序（无相关度通道时
  resource_id/ord/doc_id 字典序稳定）；cursor=base64({scope_hash,
  sort_key, offset})；scope 变化续页→400 脱敏错误；数据变化→
  ``consistency='shifted'`` 提示不报错；total=分页前命中总数
  （满足 scope 的全部命中，每资源 ≤3 段封顶后的可翻页集合）；
  ``hits=()`` 而 ``total>0`` 且锚点未漂移 → 翻页参数错误（明确报错，
  不冒充「无资料」）。**无隐性 50 命中上限**（V19：长文可逐页读完）。

混合降级沿用 hybrid 四级降级（embedder=None / vec 表缺失 / 扩展挂载
失败 / embedder 异常 → mode ``keyword_only(<原因>)``），mode 口径不变。
"""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
from dataclasses import dataclass

from siftark.search.embeddings import EmbeddingProvider
from siftark.search.hybrid import (
    HybridHit,
    _HybridCandidate,
    _hydrate_hybrid_candidate,
    _search_hybrid_candidates,
)
from siftark.search.keyword import MAX_HITS_PER_RESOURCE, _search_keyword_candidates
from siftark.search.scope import SearchScope, scope_hash

__all__ = [
    "DEFAULT_SEARCH_LIMIT",
    "MAX_SEARCH_LIMIT",
    "BadCursorError",
    "RetrievalError",
    "ScopeMismatchError",
    "ScopedOutcome",
    "search_scoped",
]

#: 搜索分页预算（契约 §8：默认 20 / 上限 100 hits）
DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 100

#: cursor JSON 的版本标记（格式演进时旧 cursor 走 BadCursorError 而非误解析）
_CURSOR_VERSION = 1


class RetrievalError(ValueError):
    """检索统一出口的脱敏错误基类（固定文案，不携带数据内容；HTTP/MCP
    层应映射 400）。"""


class BadCursorError(RetrievalError):
    """cursor 坏值 / 翻页越界（脱敏固定文案）。"""

    def __init__(self) -> None:
        super().__init__("cursor 无效或翻页参数越界：请从首页重新发起检索")


class ScopeMismatchError(RetrievalError):
    """续页 scope 与首页不一致（400 脱敏；scope 变化不能续页）。"""

    def __init__(self) -> None:
        super().__init__(
            "续页检索条件（scope）与首页不一致：范围变化请重新发起检索，不能续页"
        )


@dataclass(frozen=True)
class ScopedOutcome:
    """统一出口结果：本页 hits + 分页前总数 + 续页游标 + 一致性提示。

    - ``hits``：本页命中（HybridHit 超集：keyword 通道字段 + 融合字段；
      metadata 命中 doc_id=None 沿用引擎语义）；
    - ``total``：满足 scope 的分页前命中总数（每资源 ≤3 段封顶后）；
    - ``next_cursor``：还有下一页时给出，否则 None；
    - ``consistency``：None（一致）| 'shifted'（续页时底层数据已变化——
      以 offset 续读不报错，调用方应提示用户结果可能漂移）。
    """

    hits: tuple[HybridHit, ...]
    total: int
    mode: str
    next_cursor: str | None = None
    consistency: str | None = None
    note: str | None = None


# ---------------------------------------------------------------------------
# cursor 编解码（base64(json)；坏值一律 BadCursorError，脱敏固定文案）
# ---------------------------------------------------------------------------


def _encode_cursor(current_hash: str, offset: int, sort_key: str | None) -> str:
    payload = json.dumps(
        {"v": _CURSOR_VERSION, "scope_hash": current_hash, "offset": offset, "sort_key": sort_key},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[str, int, str | None]:
    """cursor → (scope_hash, offset, sort_key)；任何坏值 → BadCursorError。"""
    try:
        raw = base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True)
        decoded = json.loads(raw)
    except (binascii.Error, UnicodeError, ValueError, json.JSONDecodeError):
        raise BadCursorError from None
    if not isinstance(decoded, dict) or decoded.get("v") != _CURSOR_VERSION:
        raise BadCursorError
    scope_part = decoded.get("scope_hash")
    offset = decoded.get("offset")
    sort_key = decoded.get("sort_key")
    if not isinstance(scope_part, str) or not isinstance(offset, int) or isinstance(offset, bool):
        raise BadCursorError
    if offset < 0 or (sort_key is not None and not isinstance(sort_key, str)):
        raise BadCursorError
    return scope_part, offset, sort_key


# ---------------------------------------------------------------------------
# 统一出口
# ---------------------------------------------------------------------------


def search_scoped(
    conn: sqlite3.Connection,
    query: str,
    scope: SearchScope | None = None,
    *,
    limit: int = DEFAULT_SEARCH_LIMIT,
    cursor: str | None = None,
    embedder: EmbeddingProvider | None = None,
) -> ScopedOutcome:
    """范围化检索 + 分页（全入口单一出口；契约 §3）。

    :param conn: catalog 连接（row_factory=sqlite3.Row）
    :param query: 查询串（空/仅标点 → 引擎空结果口径，不触发 embedder）
    :param scope: 检索范围；None → :class:`SearchScope` 默认（排除软移除、
        仅当前集合）——QA 与默认搜索的安全默认
    :param limit: 本页条数（1..100，契约 §8；越界 ValueError）
    :param cursor: 续页游标（首页 None）；坏值→BadCursorError、scope 变化
        →ScopeMismatchError（均脱敏固定文案，HTTP 层映射 400）
    :param embedder: 向量提供方；None → 纯关键词（mode 降级口径不变）
    :return: :class:`ScopedOutcome`（hits=本页切片；total=分页前命中总数）

    排序冻结：本出口分页顺序 = 引擎融合序（相关度降序；无相关度通道时
    引擎的 resource_id/ord/doc_id 字典序稳定排序）。同一 (query, scope,
    数据版本) 下顺序确定——分页不漏不重复；数据变化以 ``consistency='shifted'``
    如实提示（锚点 doc_id 不在本页预期位置或已消失）。
    """
    limit_bad = isinstance(limit, bool) or not isinstance(limit, int)
    if limit_bad or limit < 1 or limit > MAX_SEARCH_LIMIT:
        msg = f"limit 必须是 1..{MAX_SEARCH_LIMIT} 的整数，收到 {limit!r}"
        raise ValueError(msg)
    effective_scope = SearchScope() if scope is None else scope
    current_hash = scope_hash(effective_scope)

    offset = 0
    anchor: str | None = None
    if cursor is not None:
        cursor_hash, offset, anchor = _decode_cursor(cursor)
        if cursor_hash != current_hash:
            raise ScopeMismatchError

    engine_common = dict(
        limit_per_resource=MAX_HITS_PER_RESOURCE,
        total_limit=None,  # 分页前不截断：禁止隐性 50 上限（V19）
        scope=effective_scope,
    )
    if embedder is None:
        outcome = _search_keyword_candidates(conn, query, **engine_common)
        # 统一命中形态：keyword 路径候选 → HybridCandidate 超集
        # （channels=(channel,)；mode 保持 keyword 引擎口径——service 层
        # 纯关键词搜索的 mode 字符串不变）
        full = tuple(
            _HybridCandidate(keyword=cand, channels=(cand.channel,), final_score=cand.score)
            for cand in outcome.hits
        )
        mode = outcome.mode
        note = outcome.note
    else:
        outcome_h = _search_hybrid_candidates(conn, query, embedder=embedder, **engine_common)
        full = outcome_h.hits
        mode = outcome_h.mode
        note = outcome_h.note

    total = len(full)

    def _anchor_key(cand: _HybridCandidate) -> str:
        kw = cand.keyword
        return kw.doc_id if kw.doc_id is not None else f"meta:{kw.resource_id}:{kw.channel}"

    consistency: str | None = None
    if cursor is not None and anchor is not None:
        try:
            anchor_index = [_anchor_key(cand) for cand in full].index(anchor)
        except ValueError:
            anchor_index = -1
        if anchor_index != offset - 1:
            consistency = "shifted"
    if consistency is None and offset > 0 and offset >= total:
        # 锚点未漂移却翻出界 = 翻页参数错误（契约 §3.1：明确报错，非「无资料」）
        raise BadCursorError

    page_cands = full[offset : offset + limit]
    next_cursor: str | None = None
    if offset + limit < total:
        last_sort_key = _anchor_key(page_cands[-1]) if page_cands else anchor
        next_cursor = _encode_cursor(current_hash, offset + limit, last_sort_key)
    page = tuple(_hydrate_hybrid_candidate(conn, cand) for cand in page_cands)
    return ScopedOutcome(
        hits=page,
        total=total,
        mode=mode,
        next_cursor=next_cursor,
        consistency=consistency,
        note=note,
    )
