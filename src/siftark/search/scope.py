"""检索范围对象与 SQL 片段工厂（R03-T08，契约 §3.1 逐字落地）。

SearchScope 是搜索（CLI/UI/MCP）、QA 证据收集、导出选集的**统一范围对象**：
软移除可见性、当前/历史派生集合、显式 capture、专题、标签、读状态、
平台/内容类型、来源类别（origins）九个维度一处定义、全入口共用。

scope_where 把 scope 翻译成可组合进单行 SQL 的 WHERE 片段：

- 返回 ``(docs_where, resources_where, params)``——docs 片段挂在
  documents/captures/resources 联查（外层别名约定 ``d``/``c``/``r``，
  与 search.keyword 各通道 SQL 一致）；resources 片段挂在 resource 级
  查询（外层别名 ``r``）。**两个片段的占位符序列完全相同**，执行时绑定
 同一个 ``params`` 列表即可（按维度固定顺序出现）。
- SQL 纪律（Mimosa 闸门）：每个过滤维度一个**固定字面片段**（枚举分支
  选字面量），用户输入只经 ``?`` 参数绑定；``IN (?, ?, ...)`` 的占位符
  个数随维度取值数变化，文本里不含任何用户输入。
- 当前集合条件与 service.derivations.CURRENT_DOCS_CONDITION_TEXT 同义
  （该常量按 T07 纪律**逐字内联**于此，不用 f-string 拼接引用）。

origins 维度的资源级语义（R03-T09 假门重构：显式来源过滤按通道路由）：

- documents.origin 的封闭集不含「标题/作者/标签/日期」这些资源级元数据
  （§2.2 只描述 documents 行的来源）。T08 时代的常量假门（origins 显式时
  元数据通道整体停用）已被 T09 替换为**按 origin 请求路由**：资源级通道
  归属来源类别——标题/作者/日期=``source``、笔记/标签=``user_note``、
  个人命名（title_override）=``user_title``——由引擎按 ``scope.origins``
  成员关系决定各子通道是否执行（契约 §3.1「可显式只搜正文」的诚实落地：
  ``origins={'source'}`` 时资源级通道只跑 source 系，个人元数据通道不跑；
  ``{'user_note'}`` 只跑笔记/标签；混合=并集）。
- 片段层职责不变：resources 片段承载资源级维度过滤（软移除/专题/标签/
  读状态/平台/内容类型/capture 反查），origins 的路由不进 SQL 文本——
  resources 片段对每个 origin 值绑定一个**封闭集成员校验比较**（值必在
  契约 §2.2 封闭集内，恒真、不引用任何表），保持与 docs 片段相同的占位
  符个数（同一 params 列表可绑定任一片段）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import weakref
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from siftark.catalog.visibility import visible_where
from siftark.contracts.enums import ContentOrigin

__all__ = [
    "READ_STATUS_VALUES",
    "SearchScope",
    "scope_from_legacy",
    "scope_hash",
    "scope_where",
]

#: read_status 合法值（与 service.organize.READ_STATUSES 同一封闭集）
READ_STATUS_VALUES: frozenset[str] = frozenset({"unread", "read"})

#: origins 显式时资源级片段的成员校验比较（R03-T09 假门重构后的路由
#: 占位）：每个 origin 值绑定一次封闭集成员检查——值已在构造期经
#: ContentOrigin.value_of 校验必为成员，比较恒真；只消费参数、不引用
#: 任何表（真正的通道路由在引擎层按 scope.origins 成员关系分支执行）
_RES_ORIGIN_MEMBER_SQL = (
    " AND ? IN ('source','ai_subtitle','manual_subtitle','asr','ocr',"
    "'user_note','user_title','agent_suggestion')"
)


@dataclass(frozen=True)
class SearchScope:
    """统一检索范围（契约 §3.1 字段逐字；序列值用 tuple 保持可哈希）。

    - ``removed=False``（默认）排除软移除资源；``True`` 显式含已移除
      （范围开关不丢数据，恢复入口/显式范围仍可搜到）；
    - ``history=False``（默认）只检当前有效派生集合 + selected capture
      （资源最新有检索单元的 capture）；``True`` 含全部历史 capture 与
      历史派生集合；
    - ``capture_id`` 显式限定：隐含允许读该 capture（即使它不是最新）；
      该 capture 内的历史派生集合仍受 ``history=False`` 约束；
    - ``origins``：None=全部（含 user_note/user_title 个人元数据通道）；
      显式给出=按来源路由——documents 正文只检这些来源（旧行 origin IS
      NULL 按 source 对待），资源级通道按归属执行（标题/作者/日期=
      source、笔记/标签=user_note、个人命名=user_title；见模块 docstring）。

    构造时做归一与封闭集校验（非法值 ValueError，不静默收编）。
    """

    removed: bool = False
    history: bool = False
    capture_id: str | None = None
    topic_id: str | None = None
    tags: tuple[str, ...] = ()
    read_status: str | None = None
    platforms: tuple[str, ...] = ()
    content_types: tuple[str, ...] = ()
    origins: tuple[str, ...] | None = None
    #: 序列化哈希缓存（scope_hash 计算；不参与相等与构造参数）
    _hash_cache: str | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        """归一（strip / 空串归 None / 序列去空去重）+ 封闭集校验。"""
        for key in ("capture_id", "topic_id", "read_status"):
            value = getattr(self, key)
            if isinstance(value, str):
                stripped = value.strip() or None
                object.__setattr__(self, key, stripped)
        object.__setattr__(self, "tags", _clean_seq(self.tags))
        object.__setattr__(self, "platforms", _clean_seq(self.platforms))
        object.__setattr__(self, "content_types", _clean_seq(self.content_types))
        if self.origins is not None:
            cleaned = _clean_seq(self.origins)
            for raw in cleaned:
                # ContentOrigin.value_of：封闭集外值 ValueError（封闭集文案）
                ContentOrigin.value_of(raw)
            object.__setattr__(self, "origins", cleaned)
        if self.read_status is not None and self.read_status not in READ_STATUS_VALUES:
            msg = f"read_status 只支持 {sorted(READ_STATUS_VALUES)}，收到 {self.read_status!r}"
            raise ValueError(msg)

    def is_open(self) -> bool:
        """是否全开放（removed+history 全开且无任何过滤维度）——此时
        两个片段均为空串、参数为空（等价旧行为的无界形态）。"""
        return (
            self.removed
            and self.history
            and self.capture_id is None
            and self.topic_id is None
            and not self.tags
            and self.read_status is None
            and not self.platforms
            and not self.content_types
            and self.origins is None
        )


def _clean_seq(values: Iterable[str] | None) -> tuple[str, ...]:
    """序列归一：strip、去空、保序去重（tuple 形态）。"""
    if values is None:
        return ()
    seen: dict[str, None] = {}
    for raw in values:
        if not isinstance(raw, str):
            msg = f"范围序列只接受字符串，收到 {type(raw).__name__}: {raw!r}"
            raise ValueError(msg)
        stripped = raw.strip()
        if stripped:
            seen.setdefault(stripped, None)
    return tuple(seen)


# ---------------------------------------------------------------------------
# scope_hash（分页 cursor 的 scope 指纹；序列化口径稳定）
# ---------------------------------------------------------------------------


def _canonical_payload(scope: SearchScope) -> str:
    """scope → 稳定 JSON 文本（键序固定、紧凑分隔；布尔/None 显式区分）。"""
    payload = {
        "capture_id": scope.capture_id,
        "content_types": list(scope.content_types),
        "history": bool(scope.history),
        "origins": None if scope.origins is None else list(scope.origins),
        "platforms": list(scope.platforms),
        "read_status": scope.read_status,
        "removed": bool(scope.removed),
        "tags": list(scope.tags),
        "topic_id": scope.topic_id,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def scope_hash(scope: SearchScope) -> str:
    """scope 序列化哈希（sha256 前 16 hex；同范围同哈希、变维度即变）。

    分页 cursor 携带它做续页一致性校验：scope 变化续页 → 400（契约 §3.2）。
    """
    cached = scope._hash_cache
    if cached is None:
        cached = hashlib.sha256(_canonical_payload(scope).encode("utf-8")).hexdigest()[:16]
        object.__setattr__(scope, "_hash_cache", cached)
    return cached


# ---------------------------------------------------------------------------
# scope_where：维度 → 固定字面 WHERE 片段（枚举分支选字面量）
# ---------------------------------------------------------------------------

#: 软移除排除（docs/resources 同文；NOT EXISTS 可组合进既有 JOIN 形态）
_REMOVED_SQL = (
    " AND NOT EXISTS (SELECT 1 FROM resource_user_state sv_us"
    " WHERE sv_us.resource_id = r.resource_id AND sv_us.removed_at IS NOT NULL)"
)

#: 当前有效派生集合（service.derivations.CURRENT_DOCS_CONDITION_TEXT 同义
#: 内联，别名随本模块 SQL 约定用 d）
_CURRENT_DERIVATION_SQL = (
    " AND (d.derivation_id IS NULL OR d.derivation_id IN ("
    "SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1))"
)

#: selected capture = 资源最新**有检索单元**的 capture（与 keyword 引擎
#: 既有 _CURRENT_VERSION_SQL 同一判据，别名 d2/c2 不与外层冲突）
_SELECTED_CAPTURE_IDS_SQL = (
    "SELECT capture_id FROM ("
    " SELECT c2.capture_id, ROW_NUMBER() OVER (PARTITION BY c2.resource_id"
    " ORDER BY c2.captured_at DESC, c2.capture_id DESC) AS selected_rank"
    " FROM captures c2 WHERE c2.coverage_mode IS NOT 'image_content'"
    " AND c2.capture_id IN ("
    " SELECT d2.capture_id FROM documents d2 WHERE TRIM(d2.text) <> ''"
    " AND (d2.derivation_id IS NULL OR d2.derivation_id IN ("
    " SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1))"
    ")) WHERE selected_rank = 1"
)
_SELECTED_CAPTURE_IDS_LEGACY_SQL = (
    "SELECT capture_id FROM ("
    " SELECT c2.capture_id, ROW_NUMBER() OVER (PARTITION BY c2.resource_id"
    " ORDER BY c2.captured_at DESC, c2.capture_id DESC) AS selected_rank"
    " FROM captures c2 WHERE c2.coverage_mode IS NOT 'image_content'"
    " AND c2.capture_id IN ("
    " SELECT d2.capture_id FROM documents d2 WHERE TRIM(d2.text) <> '')"
    ") WHERE selected_rank = 1"
)
_SELECTED_CAPTURE_SQL = f" AND d.capture_id IN ({_SELECTED_CAPTURE_IDS_SQL})"
_SELECTED_CAPTURE_JSON_SQL = " AND d.capture_id IN (SELECT value FROM json_each(?))"

_SELECTED_CAPTURE_CACHE_LOCK = threading.Lock()
_SELECTED_CAPTURE_CACHE: weakref.WeakKeyDictionary[
    sqlite3.Connection,
    dict[bool, tuple[tuple[object, ...], tuple[object, ...] | None, str, frozenset[str]]],
] = weakref.WeakKeyDictionary()


def _capture_content_signature(
    conn: sqlite3.Connection,
    db_id: tuple[object, ...],
    schema_version: int,
    *,
    include_derived_sets: bool,
) -> tuple[object, ...] | None:
    """Lightweight content signature covering captures/documents/derived_sets only.

    Unrelated table writes (agent_runs, agent_messages, usage_ledger, read_status,
    jobs, user_notes) leave this signature unchanged so selected_capture_ids is not
    recomputed. Pure read-only SELECTs with graceful fallback.
    """
    try:
        cap_row = conn.execute(
            "SELECT COUNT(*), MAX(rowid), MIN(rowid), MAX(captured_at), "
            "SUM(CASE WHEN coverage_mode = 'image_content' THEN 1 ELSE 0 END) "
            "FROM captures"
        ).fetchone()
        doc_row = conn.execute(
            "SELECT COUNT(*), MAX(rowid), MIN(rowid) FROM documents"
        ).fetchone()
        ds_sig: tuple[object, ...] | None = None
        if include_derived_sets:
            ds_row = conn.execute(
                "SELECT COUNT(*), MAX(rowid), "
                "SUM(CASE WHEN kind = 'extraction' AND is_current = 1 THEN rowid ELSE 0 END) "
                "FROM derived_sets"
            ).fetchone()
            ds_sig = (int(ds_row[0]), ds_row[1], ds_row[2])
        return (
            db_id,
            schema_version,
            (int(cap_row[0]), cap_row[1], cap_row[2], cap_row[3], cap_row[4]),
            (int(doc_row[0]), doc_row[1], doc_row[2]),
            ds_sig,
        )
    except sqlite3.Error:
        return None


def _db_identity(conn: sqlite3.Connection) -> tuple[object, ...]:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            db_file = row[2]
            if not db_file:
                return ("memory",)
            try:
                st = os.stat(db_file)
            except OSError:
                return ("path", db_file)
            return ("file", st.st_dev, st.st_ino)
    return ("unknown",)


def selected_capture_ids(
    conn: sqlite3.Connection,
    *,
    include_derived_sets: bool = True,
) -> tuple[str, frozenset[str]]:
    """Return ``(ids_json, ids_frozenset)`` of selected capture IDs, cached per connection state.

    Uses ``WeakKeyDictionary`` keyed by connection object (auto-evicted on GC,
    immune to ``id()`` reuse and per-connection ``PRAGMA data_version`` scopes)
    plus ``(db_identity, data_version, schema_version, total_changes)``.
    Uncommitted transactions bypass the cache so rollbacks cannot leave stale data.
    """
    sql = _SELECTED_CAPTURE_IDS_SQL if include_derived_sets else _SELECTED_CAPTURE_IDS_LEGACY_SQL
    if conn.in_transaction:
        ids = [str(row[0]) for row in conn.execute(sql)]
        return json.dumps(ids, separators=(",", ":")), frozenset(ids)
    try:
        weakref.ref(conn)
    except TypeError:
        ids = [str(row[0]) for row in conn.execute(sql)]
        return json.dumps(ids, separators=(",", ":")), frozenset(ids)
    db_id = _db_identity(conn)
    data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
    schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
    fast_key = (
        db_id,
        data_version,
        schema_version,
        conn.total_changes,
    )
    with _SELECTED_CAPTURE_CACHE_LOCK:
        per_conn = _SELECTED_CAPTURE_CACHE.get(conn)
        cached = per_conn.get(include_derived_sets) if per_conn is not None else None
    if cached is not None and cached[0] == fast_key:
        return cached[2], cached[3]
    content_sig = _capture_content_signature(
        conn, db_id, schema_version, include_derived_sets=include_derived_sets
    )
    if (
        cached is not None
        and content_sig is not None
        and cached[1] is not None
        and cached[1] == content_sig
    ):
        with _SELECTED_CAPTURE_CACHE_LOCK:
            per_conn = _SELECTED_CAPTURE_CACHE.get(conn)
            if per_conn is None:
                per_conn = {}
                _SELECTED_CAPTURE_CACHE[conn] = per_conn
            per_conn[include_derived_sets] = (fast_key, content_sig, cached[2], cached[3])
        return cached[2], cached[3]
    ids = [str(row[0]) for row in conn.execute(sql)]
    payload = json.dumps(ids, separators=(",", ":"))
    id_set = frozenset(ids)
    with _SELECTED_CAPTURE_CACHE_LOCK:
        per_conn = _SELECTED_CAPTURE_CACHE.get(conn)
        if per_conn is None:
            per_conn = {}
            _SELECTED_CAPTURE_CACHE[conn] = per_conn
        per_conn[include_derived_sets] = (fast_key, content_sig, payload, id_set)
    return payload, id_set


def selected_capture_ids_json(
    conn: sqlite3.Connection,
    *,
    include_derived_sets: bool = True,
) -> str:
    """Return JSON array of selected capture IDs, cached per connection state."""
    return selected_capture_ids(conn, include_derived_sets=include_derived_sets)[0]


def resolve_selected_capture_filter(
    conn: sqlite3.Connection,
    docs_where: str,
    params: Sequence[str],
    *,
    selected_json: str | None = None,
    include_derived_sets: bool = True,
) -> tuple[str, list[str], str | None]:
    """Replace ``_SELECTED_CAPTURE_SQL`` with cached ``json_each(?)`` in ``docs_where``."""
    out_params = list(params)
    if _SELECTED_CAPTURE_SQL not in docs_where:
        return docs_where, out_params, selected_json
    idx = docs_where.index(_SELECTED_CAPTURE_SQL)
    param_pos = docs_where.count("?", 0, idx)
    if selected_json is None:
        selected_json = selected_capture_ids_json(
            conn, include_derived_sets=include_derived_sets
        )
    out_where = docs_where.replace(_SELECTED_CAPTURE_SQL, _SELECTED_CAPTURE_JSON_SQL, 1)
    out_params.insert(param_pos, selected_json)
    return out_where, out_params, selected_json

#: 显式 capture（docs 直限 d.capture_id；resources 经 captures 反查资源）
_CAPTURE_DOCS_SQL = " AND d.capture_id = ?"
_CAPTURE_RESOURCES_SQL = (
    " AND r.resource_id IN (SELECT sv_cap.resource_id FROM captures sv_cap"
    " WHERE sv_cap.capture_id = ?)"
)

#: 专题（topic_members 反查；docs/resources 同文）
_TOPIC_SQL = (
    " AND r.resource_id IN (SELECT sv_tm.resource_id FROM topic_members sv_tm"
    " WHERE sv_tm.topic_id = ?)"
)

#: 标签（user_notes kind='tag' 精确等值；AND 语义——列出的标签须全有）
_TAG_SQL = (
    " AND r.resource_id IN (SELECT sv_nt.resource_id FROM user_notes sv_nt"
    " WHERE sv_nt.kind = 'tag' AND sv_nt.author = 'user' AND sv_nt.status = 'active'"
    " AND sv_nt.body = ?)"
)

#: 读状态（无稀疏行 = 默认 unread，与 resource_user_state DDL 默认一致）
_READ_STATUS_SQL = (
    " AND COALESCE((SELECT sv_rs.read_status FROM resource_user_state sv_rs"
    " WHERE sv_rs.resource_id = r.resource_id), 'unread') = ?"
)


def _in_clause(column: str, values: Sequence[str]) -> str:
    """`` AND <column> IN (?, ?, ...)`` 固定占位符片段（无用户输入进文本）。"""
    placeholders = ",".join("?" * len(values))
    return f" AND {column} IN ({placeholders})"


def scope_where(scope: SearchScope) -> tuple[str, str, list[str]]:
    """scope → ``(docs_where, resources_where, params)``。

    - docs 片段：引用外层 ``d``/``r`` 别名（documents 联查通道）；
    - resources 片段：引用外层 ``r`` 别名（资源级元数据通道）；
    - 两片段占位符序列**完全一致**（维度按固定顺序贡献参数），同一
      ``params`` 可绑定任一片段；
    - 维度顺序固定：capture_id → topic → tags → read_status → platforms
      → content_types → origins（removed/history 不带参数）。调用方不得
      重排或增删片段，保证占位符对位。
    """
    docs_parts: list[str] = []
    res_parts: list[str] = []
    params: list[str] = []

    if not scope.removed:
        docs_parts.append(_REMOVED_SQL)
        res_parts.append(_REMOVED_SQL)
        vis_sql = " AND " + visible_where("r")
        docs_parts.append(vis_sql)
        res_parts.append(vis_sql)

    if not scope.history:
        docs_parts.append(_CURRENT_DERIVATION_SQL)
        if scope.capture_id is None:
            docs_parts.append(_SELECTED_CAPTURE_SQL)

    if scope.capture_id is not None:
        docs_parts.append(_CAPTURE_DOCS_SQL)
        res_parts.append(_CAPTURE_RESOURCES_SQL)
        params.append(scope.capture_id)

    if scope.topic_id is not None:
        docs_parts.append(_TOPIC_SQL)
        res_parts.append(_TOPIC_SQL)
        params.append(scope.topic_id)

    for tag in scope.tags:
        docs_parts.append(_TAG_SQL)
        res_parts.append(_TAG_SQL)
        params.append(tag)

    if scope.read_status is not None:
        docs_parts.append(_READ_STATUS_SQL)
        res_parts.append(_READ_STATUS_SQL)
        params.append(scope.read_status)

    if scope.platforms:
        clause = _in_clause("r.platform", scope.platforms)
        docs_parts.append(clause)
        res_parts.append(clause)
        params.extend(scope.platforms)

    if scope.content_types:
        clause = _in_clause("r.content_type", scope.content_types)
        docs_parts.append(clause)
        res_parts.append(clause)
        params.extend(scope.content_types)

    if scope.origins is not None:
        if "source" in scope.origins:
            docs_parts.append(
                f" AND (d.origin IN ({','.join('?' * len(scope.origins))})"
                " OR d.origin IS NULL)"
            )
        else:
            docs_parts.append(f" AND d.origin IN ({','.join('?' * len(scope.origins))})")
        params.extend(scope.origins)
        # 资源级通道路由（R03-T09）：origins 路由在引擎层按成员关系分支
        # （source→标题/作者/日期、user_note→笔记/标签、user_title→个人
        # 命名）；片段只绑定等数占位的封闭集成员校验（恒真），见模块
        # docstring
        for _origin in scope.origins:
            res_parts.append(_RES_ORIGIN_MEMBER_SQL)

    return "".join(docs_parts), "".join(res_parts), params


# ---------------------------------------------------------------------------
# 旧 filters 兼容映射（orchestrator/MCP 接线用）
# ---------------------------------------------------------------------------


def scope_from_legacy(
    filters: Mapping[str, str] | None,
    *,
    include_history: bool = False,
    exclude_removed: bool = True,
) -> SearchScope:
    """旧 ``{platform, content_type}`` filters dict → SearchScope（接线兼容）。

    映射：``platform`` → ``platforms=[v]``、``content_type`` →
    ``content_types=[v]``、``include_history`` → ``history``、
    ``exclude_removed`` → ``removed``（取反）。未知键 ValueError（口径与
    引擎旧白名单一致——升级接线期旧调用方的报错行为不变）。
    """
    clean: dict[str, str] = dict(filters) if filters else {}
    unknown = set(clean) - {"platform", "content_type"}
    if unknown:
        msg = (
            f"不支持的 filter 键: {', '.join(sorted(unknown))}；"
            "当前支持 platform/content_type（新范围维度走 SearchScope）"
        )
        raise ValueError(msg)
    return SearchScope(
        removed=not exclude_removed,
        history=include_history,
        platforms=(clean["platform"],) if "platform" in clean else (),
        content_types=(clean["content_type"],) if "content_type" in clean else (),
    )
