"""全部收藏列表与个人整理服务（R02-T13，契约 §1.1 / §2.3）。

两类职责（全部字面 SQL + 参数绑定，Mimosa 闸门纪律）：

**一、以 resource 为一行的收藏列表**（:func:`list_resources`）——

- 一资源一行（多 capture 只出一张卡，``capture_count`` 另计）；
- 「当前版本 capture」近似：LEFT JOIN 该资源**最新有非空白 documents span
  的 capture**（select_capture 的 tier-1 规则的库内近似，不探测盘上
  artifact——检索引擎 keyword.py 的 _CURRENT_VERSION_SQL 同口径）；
  全无 span 时退回最新 capture（_TASKS_SQL 口径）。coverage/missing/
  摘要存在性/「最近 capture」排序全部取自**同一** capture——不跨 capture
  混查（T05 教训）。已知偏差：仅 tier-2（盘上 source_text、无 span）的
  老资源若后来又抓过 tier-3 失败 capture，卡面取失败行而详情页取 tier-2；
  列表页不做文件探测，接受该偏差（详情页以 select_capture 为准）；
- 个人状态经 ``resource_user_state`` **稀疏行** LEFT JOIN：无行 =
  unread/未置顶/未移除/无标题覆盖（COALESCE 默认值，不回填全表）；
- 筛选：类型/来源(platform)/标签(精确)/阅读状态/移除状态（默认排除
  ``removed_at`` 非空；``include_removed`` 显式看全部、``removed_only``
  只看已移除——撤销移除入口的数据面）；
- 排序：收藏时间/最近 capture/标题 × 升降序，**置顶在任何排序下浮首**；
  标题排序用 ``COALESCE(title_override, title)``（生效标题）且空标题
  沉底。ORDER BY 经绑定 ``:sort`` 的 CASE 项实现——单条字面语句零拼接；
- 分页：page/page_size（1..500），返回 total/pages。

**二、个人状态服务**（set_read_status / set_pinned / set_title_override /
soft_remove / restore / 标签三件套）——

- ``resource_user_state`` 稀疏行 UPSERT（``ON CONFLICT(resource_id) DO
  UPDATE`` 只动本操作的列）；**updated_at 显式赋值**（表无触发器，契约
  §1.1 纪律：每次 UPDATE 都带 ``strftime('%Y-%m-%dT%H:%M:%fZ','now')``）；
- 标题覆盖只写 ``title_override``，**永不改写 resources.title**（原件
  保留，铁律 4 的个人整理版）；空/纯空白覆盖 = 清除（回用来源标题）；
- 软移除只改可见性（``removed_at`` 置当前时刻），原件与 capture 全保留，
  幂等（已移除再移除 = no-op，保留原移除时间）；restore 把 ``removed_at``
  置 NULL，无行/未移除时自然 no-op。不提供永久删除；
- 标签复用 ``user_notes``（kind='tag'，契约 §2.3）：同资源同标签唯一
  （存在即返回既有行）；不与 kind='note' 互相污染（note_count/tag_count
  分列）。标签经 :func:`add_tag` / :func:`remove_tag` 进出，正文备注仍走
  ``service/notes.py``（本模块不写 kind='note'）；
- :func:`excluded_resource_ids` 供检索层过滤软移除项（search_keyword /
  search_hybrid 的接入归主控——按 resource_id 后滤或 NOT IN 均可）。

读写约定：连接由调用方管理（orchestrator ``_session`` 短生命周期模式）；
写方法的事务边界=无未决事务时自管（BEGIN…COMMIT，异常 ROLLBACK）、调用方
已有未决事务时并入不提交（与 notes.py 的调用方提交模型互操作）；读方法
不开事务。视频/文章的待看/看过文案差异是 UI 层事，本层统一
``unread|read``（契约 §1.1）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from siftark.catalog.visibility import visible_where
from siftark.jobs import new_ulid

__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "READ_STATUSES",
    "SORT_KEYS",
    "SORT_ORDERS",
    "ResourceCard",
    "ResourceFilters",
    "ResourceList",
    "TagCount",
    "TagResult",
    "UnknownResource",
    "UserState",
    "add_tag",
    "all_tags",
    "excluded_resource_ids",
    "get_user_state",
    "list_resources",
    "list_tags",
    "remove_tag",
    "restore",
    "set_pinned",
    "set_read_status",
    "set_title_override",
    "soft_remove",
]


class UnknownResource(LookupError):
    """resource_id 在 catalog 中不存在。

    与 orchestrator 的同名类语义一致但**相互独立**（本模块不 import
    orchestrator——主控挂接时 orchestrator 会 import 本模块，顶层互导
    成环）；二者都是 LookupError 子类，接线侧可按基类捕获。
    """


#: 阅读状态全集（视频 UI 文案=待看/看过，含义统一，契约 §1.1）
READ_STATUSES: frozenset[str] = frozenset({"unread", "read"})

#: 排序键 / 方向（收藏时间 | 最近 capture | 标题 × asc|desc）
SORT_KEYS: frozenset[str] = frozenset({"created", "captured", "title"})
SORT_ORDERS: frozenset[str] = frozenset({"asc", "desc"})

DEFAULT_PAGE_SIZE = 50  # 与 webui TASKS_PAGE_SIZE 同步的收藏页大小
MAX_PAGE_SIZE = 500  # 单页上限（防整库无界装载）

#: 标签聚合分隔符（CHAR(31) 单元分隔控制符，SQL 侧字面书写）
_TAG_SEP = "\x1f"


# ---------------------------------------------------------------------------
# 数据类
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResourceFilters:
    """收藏列表筛选条件（全部可选；None = 不过滤）。

    ``include_removed``/``removed_only``：默认（双 False）排除软移除项；
    ``include_removed=True`` 全部可见；``removed_only=True`` 只看已移除
    （撤销移除入口；隐含 include_removed 语义，优先级更高）。
    """

    content_type: str | None = None
    platform: str | None = None
    tag: str | None = None
    read_status: str | None = None
    include_removed: bool = False
    removed_only: bool = False
    pinned_only: bool = False
    topic_id: str | None = None
    resource_ids: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        """字符串条件 strip、空串归一为 None（空条件不过滤）。"""
        for key in ("content_type", "platform", "tag", "read_status"):
            value = getattr(self, key)
            if isinstance(value, str):
                stripped = value.strip() or None
                object.__setattr__(self, key, stripped)
        if self.read_status is not None and self.read_status not in READ_STATUSES:
            msg = f"read_status 只支持 {sorted(READ_STATUSES)}，收到 {self.read_status!r}"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class ResourceCard:
    """收藏列表一行（以 resource 为单位；渲染层的卡面数据）。

    ``title`` 是来源原始标题（永不被动）；``effective_title`` 是展示标题
    （覆盖优先）。coverage/missing/has_summary/latest_capture_* 取自同一
    「当前版本 capture」（见模块 docstring 的近似口径）。
    """

    resource_id: str
    platform: str
    content_type: str
    title: str | None
    title_override: str | None
    effective_title: str | None
    author: str | None
    save_intent: str | None
    created_at: str
    read_status: str
    pinned: bool
    removed_at: str | None
    latest_capture_id: str | None
    latest_captured_at: str | None
    coverage_mode: str | None
    missing: tuple[str, ...]
    capture_count: int
    note_count: int
    tag_count: int
    tags: tuple[str, ...]
    has_summary: bool


@dataclass(frozen=True, slots=True)
class ResourceList:
    """一页收藏列表 + 计数（pages 至少 1，空库也有第 1 页）。"""

    items: tuple[ResourceCard, ...]
    total: int
    page: int
    page_size: int
    pages: int


@dataclass(frozen=True, slots=True)
class UserState:
    """资源级个人状态（无稀疏行时全默认值，``updated_at=None``）。"""

    resource_id: str
    read_status: str
    pinned: bool
    removed_at: str | None
    title_override: str | None
    updated_at: str | None


@dataclass(frozen=True, slots=True)
class TagResult:
    """一次 add_tag 的结果（``created=False`` = 同资源同标签已存在）。"""

    note_id: str
    resource_id: str
    tag: str
    created: bool


@dataclass(frozen=True, slots=True)
class TagCount:
    """标签云一行（filter 下拉用；count = 打该标签的资源笔记行数）。"""

    tag: str
    count: int


# ---------------------------------------------------------------------------
# 事务与内部工具
# ---------------------------------------------------------------------------


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """写方法的事务边界：无未决事务时自管（BEGIN…COMMIT，异常 ROLLBACK）；
    调用方已有未决事务时**并入不提交**（提交权归调用方）。

    并入模式与 ``service/notes.py`` 的调用方提交模型互操作——同一请求里
    ``attach_note``（不开事务）后接 ``add_tag``/``set_read_status`` 不冲突。
    自管模式下任何异常 ROLLBACK，不留半写状态（铁律 6）。
    """
    joined = conn.in_transaction
    if not joined:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if not joined:
            conn.rollback()
        raise
    if not joined:
        conn.commit()


_EXISTS_SQL = "SELECT 1 FROM resources WHERE resource_id = ?"

_STATE_SQL = """
SELECT resource_id, read_status, pinned, removed_at, title_override, updated_at
FROM resource_user_state WHERE resource_id = ?
"""

_REMOVED_AT_SQL = "SELECT removed_at FROM resource_user_state WHERE resource_id = ?"


def _require_resource(conn: sqlite3.Connection, resource_id: str) -> None:
    row = conn.execute(_EXISTS_SQL, (resource_id,)).fetchone()
    if row is None:
        raise UnknownResource(f"资源不存在: {resource_id}")


def _state_of(row: sqlite3.Row) -> UserState:
    return UserState(
        resource_id=row["resource_id"],
        read_status=row["read_status"],
        pinned=bool(row["pinned"]),
        removed_at=row["removed_at"],
        title_override=row["title_override"],
        updated_at=row["updated_at"],
    )


# ---------------------------------------------------------------------------
# 稀疏行 UPSERT（各写方法只动自己的列；updated_at 显式赋值——时间戳表达式
# 与 DDL 默认逐字一致，每条语句内联书写，不做任何插值拼接）
# ---------------------------------------------------------------------------

_SET_READ_SQL = """
INSERT INTO resource_user_state (resource_id, read_status, updated_at)
VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
ON CONFLICT (resource_id) DO UPDATE SET
  read_status = excluded.read_status,
  updated_at = excluded.updated_at
"""

_SET_PINNED_SQL = """
INSERT INTO resource_user_state (resource_id, pinned, updated_at)
VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
ON CONFLICT (resource_id) DO UPDATE SET
  pinned = excluded.pinned,
  updated_at = excluded.updated_at
"""

_SET_TITLE_OVERRIDE_SQL = """
INSERT INTO resource_user_state (resource_id, title_override, updated_at)
VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
ON CONFLICT (resource_id) DO UPDATE SET
  title_override = excluded.title_override,
  updated_at = excluded.updated_at
"""

_SOFT_REMOVE_SQL = """
INSERT INTO resource_user_state (resource_id, removed_at, updated_at)
VALUES (?, strftime('%Y-%m-%dT%H:%M:%fZ','now'), strftime('%Y-%m-%dT%H:%M:%fZ','now'))
ON CONFLICT (resource_id) DO UPDATE SET
  removed_at = excluded.removed_at,
  updated_at = excluded.updated_at
"""

_RESTORE_SQL = """
UPDATE resource_user_state
SET removed_at = NULL, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
WHERE resource_id = ?
"""


def get_user_state(conn: sqlite3.Connection, resource_id: str) -> UserState:
    """读资源个人状态（无稀疏行 = 全默认值；不校验资源存在性）。"""
    row = conn.execute(_STATE_SQL, (resource_id,)).fetchone()
    if row is None:
        return UserState(
            resource_id=resource_id,
            read_status="unread",
            pinned=False,
            removed_at=None,
            title_override=None,
            updated_at=None,
        )
    return _state_of(row)


def set_read_status(
    conn: sqlite3.Connection, resource_id: str, status: str
) -> UserState:
    """未读↔已读（视频语境=待看/看过，含义统一）。幂等：同值重复写只刷新 updated_at。"""
    if status not in READ_STATUSES:
        msg = f"read_status 只支持 {sorted(READ_STATUSES)}，收到 {status!r}"
        raise ValueError(msg)
    with _transaction(conn):
        _require_resource(conn, resource_id)
        conn.execute(_SET_READ_SQL, (resource_id, status))
    return get_user_state(conn, resource_id)


def set_pinned(conn: sqlite3.Connection, resource_id: str, pinned: bool) -> UserState:
    """置顶开关（列表任何排序下置顶浮首）。"""
    with _transaction(conn):
        _require_resource(conn, resource_id)
        conn.execute(_SET_PINNED_SQL, (resource_id, 1 if pinned else 0))
    return get_user_state(conn, resource_id)


def set_title_override(
    conn: sqlite3.Connection, resource_id: str, title: str | None
) -> UserState:
    """用户标题覆盖；空/纯空白 = 清除（回用来源标题）。

    只写 ``title_override``，**永不改写 resources.title**（原件保留）。
    """
    text = (title or "").strip() or None
    with _transaction(conn):
        _require_resource(conn, resource_id)
        conn.execute(_SET_TITLE_OVERRIDE_SQL, (resource_id, text))
    return get_user_state(conn, resource_id)


def soft_remove(conn: sqlite3.Connection, resource_id: str) -> UserState:
    """软移除：只改可见性（removed_at=now），原件与 capture 全保留。

    幂等：已移除再移除 = no-op（保留原移除时间，不刷新）。无永久删除。
    """
    with _transaction(conn):
        _require_resource(conn, resource_id)
        row = conn.execute(_REMOVED_AT_SQL, (resource_id,)).fetchone()
        if row is None or row["removed_at"] is None:
            conn.execute(_SOFT_REMOVE_SQL, (resource_id,))
    return get_user_state(conn, resource_id)


def restore(conn: sqlite3.Connection, resource_id: str) -> UserState:
    """撤销移除：removed_at 置 NULL，恢复列表/检索可见。

    无行或未移除时 UPDATE 命中 0 行，自然 no-op（不创建稀疏行）。
    """
    with _transaction(conn):
        _require_resource(conn, resource_id)
        conn.execute(_RESTORE_SQL, (resource_id,))
    return get_user_state(conn, resource_id)


#: 人工纠正分类允许的目标（R02-T14：类型与来源分开——article↔site 纠正；
#: video 等由采集管道决定，不在此列）
MANUAL_CONTENT_TYPES: frozenset[str] = frozenset({"article", "site"})


def set_content_type(conn: sqlite3.Connection, resource_id: str, value: str) -> str:
    """人工纠正内容类型（article↔site）；返回纠正后的 content_type。

    只改 ``resources.content_type``，身份/平台（来源信息）原样保留。
    """
    if value not in MANUAL_CONTENT_TYPES:
        msg = f"content_type 人工纠正只支持 {sorted(MANUAL_CONTENT_TYPES)}，收到 {value!r}"
        raise ValueError(msg)
    with _transaction(conn):
        _require_resource(conn, resource_id)
        conn.execute(
            "UPDATE resources SET content_type = ? WHERE resource_id = ?",
            (value, resource_id),
        )
    return value


# ---------------------------------------------------------------------------
# 标签（复用 user_notes kind='tag'，契约 §2.3；同资源同标签唯一）
# ---------------------------------------------------------------------------

_TAG_EXISTS_SQL = """
SELECT note_id FROM user_notes
WHERE resource_id = ? AND kind = 'tag' AND body = ?
ORDER BY created_at DESC, note_id DESC LIMIT 1
"""

_TAG_INSERT_SQL = (
    "INSERT INTO user_notes (note_id, resource_id, kind, body) VALUES (?, ?, 'tag', ?)"
)

_TAG_DELETE_SQL = "DELETE FROM user_notes WHERE resource_id = ? AND kind = 'tag' AND body = ?"

_TAG_LIST_SQL = """
SELECT body FROM user_notes
WHERE resource_id = ? AND kind = 'tag'
ORDER BY created_at, note_id
"""

_TAG_ALL_SQL = """
SELECT body AS tag, COUNT(*) AS n FROM user_notes
WHERE kind = 'tag'
GROUP BY body
ORDER BY n DESC, body
"""


def add_tag(conn: sqlite3.Connection, resource_id: str, tag: str | None) -> TagResult | None:
    """给资源打标签（strip；空/纯空白 → None 不建行）。

    同资源同标签唯一：已存在返回既有行（``created=False``），不重复插入。
    """
    text = (tag or "").strip()
    if not text:
        return None
    if _TAG_SEP in text:
        raise ValueError("tag cannot contain control separator character \\x1f")
    with _transaction(conn):
        _require_resource(conn, resource_id)
        existing = conn.execute(_TAG_EXISTS_SQL, (resource_id, text)).fetchone()
        if existing is not None:
            return TagResult(existing["note_id"], resource_id, text, created=False)
        note_id = new_ulid()
        conn.execute(_TAG_INSERT_SQL, (note_id, resource_id, text))
        return TagResult(note_id, resource_id, text, created=True)


def remove_tag(conn: sqlite3.Connection, resource_id: str, tag: str) -> int:
    """摘掉资源的一个标签（strip 后精确匹配）；返回删除行数（0=本就没打）。

    只动 kind='tag' 行；kind='note' 的用户备注不受影响。
    """
    text = tag.strip()
    if not text:
        return 0
    with _transaction(conn):
        _require_resource(conn, resource_id)
        cursor = conn.execute(_TAG_DELETE_SQL, (resource_id, text))
        return int(cursor.rowcount)


def list_tags(conn: sqlite3.Connection, resource_id: str) -> tuple[str, ...]:
    """资源的全部标签，按打标签顺序（created_at, note_id——ULID 单调）。"""
    return tuple(str(row["body"]) for row in conn.execute(_TAG_LIST_SQL, (resource_id,)))


def all_tags(conn: sqlite3.Connection) -> tuple[TagCount, ...]:
    """全库标签清单（标签筛选下拉用）：count 降序、字典序稳定。"""
    return tuple(
        TagCount(tag=str(row["tag"]), count=int(row["n"]))
        for row in conn.execute(_TAG_ALL_SQL)
    )


# ---------------------------------------------------------------------------
# 收藏列表查询（单条字面 SQL：WHERE 全参数化、ORDER BY 经 :sort 的 CASE 项；
# 「当前版本 capture」= 最新有非空白 documents span 的 capture——select_capture
# tier-1 的库内近似，TRIM 口径与 keyword._CURRENT_VERSION_SQL 一致——全无
# span 时退回最新 capture。卡面的 coverage/missing/摘要存在性/最近 capture
# 时间全部取自这一个 capture，不跨 capture 混查。两条语句的 JOIN/WHERE
# 逐字重复：不做任何插值/拼接，Mimosa 闸门纪律）
# ---------------------------------------------------------------------------

# Two-phase pagination: first select ONLY the page's resource_ids from
# resources LEFT JOIN resource_user_state (using indexed MAX(captured_at) for
# captured sort), then enrich ONLY those <= page_size rows with captures,
# documents, user_notes, and summary artifacts.
# All SQL fragments are static literals (no user-input interpolation);
# per-sort queries avoid per-row CASE dispatch and temp materialization.
_FILTERED_FROM_WHERE = """
FROM resources r
LEFT JOIN resource_user_state us ON us.resource_id = r.resource_id
WHERE (r.content_type = :content_type OR :content_type IS NULL)
  AND (r.platform = :platform OR :platform IS NULL)
  AND (:tag IS NULL OR r.resource_id IN (
       SELECT nf.resource_id FROM user_notes nf WHERE nf.kind = 'tag' AND nf.body = :tag))
  AND (COALESCE(us.read_status, 'unread') = :read_status OR :read_status IS NULL)
  AND (:pinned_only = 0 OR us.pinned = 1)
  AND (:topic_id IS NULL OR EXISTS (
       SELECT 1 FROM topic_members tm
       WHERE tm.resource_id = r.resource_id AND tm.topic_id = :topic_id))
  AND (:resource_ids IS NULL OR r.resource_id IN (
       SELECT value FROM json_each(:resource_ids)))
  AND ((us.removed_at IS NULL AND :removed_only = 0)
       OR (us.removed_at IS NOT NULL AND :include_removed <> 0))
  AND __VISIBLE_WHERE__
"""

_UNFILTERED_FROM_WHERE = """
FROM resources r
LEFT JOIN resource_user_state us ON us.resource_id = r.resource_id
WHERE us.removed_at IS NULL
  AND __VISIBLE_WHERE__
"""

_ORDER_BY_SORT: dict[str, str] = {
    "created_desc": (
        "ORDER BY COALESCE(us.pinned, 0) DESC, r.created_at DESC, r.resource_id"
    ),
    "created_asc": (
        "ORDER BY COALESCE(us.pinned, 0) DESC, r.created_at ASC, r.resource_id"
    ),
    "title_desc": (
        "ORDER BY COALESCE(us.pinned, 0) DESC, "
        "COALESCE(us.title_override, r.title) DESC, r.resource_id"
    ),
    "title_asc": (
        "ORDER BY COALESCE(us.pinned, 0) DESC, "
        "COALESCE(us.title_override, r.title) ASC NULLS LAST, r.resource_id"
    ),
    "captured_desc": (
        "ORDER BY COALESCE(us.pinned, 0) DESC, "
        "(SELECT MAX(c.captured_at) FROM captures c WHERE c.resource_id = r.resource_id) DESC, "
        "r.resource_id"
    ),
    "captured_asc": (
        "ORDER BY COALESCE(us.pinned, 0) DESC, "
        "(SELECT MAX(c.captured_at) FROM captures c WHERE c.resource_id = r.resource_id) "
        "ASC NULLS LAST, r.resource_id"
    ),
}

_PAGE_SQL_BY_SORT: dict[str, str] = {
    key: (
        f"SELECT r.resource_id\n{_FILTERED_FROM_WHERE}\n"
        f"{order_clause}\nLIMIT :limit OFFSET :offset"
    )
    for key, order_clause in _ORDER_BY_SORT.items()
}

_PAGE_UNFILTERED_SQL_BY_SORT: dict[str, str] = {
    key: (
        f"SELECT r.resource_id\n{_UNFILTERED_FROM_WHERE}\n"
        f"{order_clause}\nLIMIT :limit OFFSET :offset"
    )
    for key, order_clause in _ORDER_BY_SORT.items()
}

_DEFAULT_FILTERS = ResourceFilters()

_ENRICH_SQL = """
WITH page(ord, resource_id) AS MATERIALIZED (
  SELECT CAST(key AS INTEGER), value FROM json_each(:page_ids)
),
cap_base AS MATERIALIZED (
  SELECT
    c.capture_id,
    c.resource_id,
    c.captured_at,
    c.coverage_mode,
    c.missing,
    EXISTS (
      SELECT 1 FROM documents d
      WHERE d.capture_id = c.capture_id AND TRIM(d.text) <> ''
    ) AS has_body
  FROM captures c
  WHERE c.resource_id IN (SELECT resource_id FROM page)
),
ranked AS (
  SELECT
    capture_id,
    resource_id,
    captured_at,
    coverage_mode,
    missing,
    COUNT(*) OVER (PARTITION BY resource_id) AS capture_count,
    ROW_NUMBER() OVER (
      PARTITION BY resource_id
      ORDER BY has_body DESC, captured_at DESC, capture_id DESC
    ) AS position
  FROM cap_base
),
annotations AS (
  SELECT
    un.resource_id,
    COUNT(*) FILTER (WHERE un.kind = 'note') AS note_count,
    COUNT(*) FILTER (WHERE un.kind = 'tag') AS tag_count,
    GROUP_CONCAT(un.body, CHAR(31)) FILTER (WHERE un.kind = 'tag') AS tags_joined
  FROM user_notes un
  WHERE un.resource_id IN (SELECT resource_id FROM page)
    AND un.kind IN ('note', 'tag')
  GROUP BY un.resource_id
)
SELECT
  r.resource_id AS resource_id,
  r.platform AS platform,
  r.content_type AS content_type,
  r.title AS title,
  r.author AS author,
  r.save_intent AS save_intent,
  r.created_at AS created_at,
  us.title_override AS title_override,
  COALESCE(us.title_override, r.title) AS effective_title,
  COALESCE(us.read_status, 'unread') AS read_status,
  COALESCE(us.pinned, 0) AS pinned,
  us.removed_at AS removed_at,
  lc.capture_id AS latest_capture_id,
  lc.captured_at AS latest_captured_at,
  lc.coverage_mode AS coverage_mode,
  lc.missing AS missing,
  COALESCE(lc.capture_count, 0) AS capture_count,
  COALESCE(a.note_count, 0) AS note_count,
  COALESCE(a.tag_count, 0) AS tag_count,
  a.tags_joined,
  CASE
    WHEN lc.capture_id IS NULL THEN 0
    ELSE EXISTS (
      SELECT 1 FROM artifacts art
      WHERE art.capture_id = lc.capture_id AND art.kind = 'summary'
    )
  END AS has_summary
FROM page p
JOIN resources r ON r.resource_id = p.resource_id
LEFT JOIN resource_user_state us ON us.resource_id = r.resource_id
LEFT JOIN annotations a ON a.resource_id = r.resource_id
LEFT JOIN ranked lc ON lc.resource_id = r.resource_id AND lc.position = 1
ORDER BY p.ord
"""

_COUNT_SQL = f"SELECT COUNT(*) AS total\n{_FILTERED_FROM_WHERE}"
_COUNT_UNFILTERED_SQL = """
SELECT
  (SELECT COUNT(*) FROM resources r WHERE __VISIBLE_WHERE__) -
  (SELECT COUNT(*)
   FROM resource_user_state us
   JOIN resources r ON r.resource_id = us.resource_id
   WHERE us.removed_at IS NOT NULL AND __VISIBLE_WHERE__) AS total
"""

#: 软移除项 → 检索层过滤用（主控接线：service.search/search_hybrid 调用侧
#: 按 resource_id 后滤命中，或把本清单拼进调用方的查询条件）
_EXCLUDED_SQL = """
SELECT resource_id FROM resource_user_state
WHERE removed_at IS NOT NULL
ORDER BY resource_id
"""


def _card(row: sqlite3.Row) -> ResourceCard:
    """查询行 → 卡面数据（missing JSON 解析防御；标签按字典序稳定）。"""
    raw_tags = row["tags_joined"]
    tags = tuple(sorted(part for part in (raw_tags or "").split(_TAG_SEP) if part))
    missing: tuple[str, ...] = ()
    if row["missing"]:
        try:
            parsed = json.loads(row["missing"])
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
            missing = tuple(parsed)
    return ResourceCard(
        resource_id=row["resource_id"],
        platform=row["platform"],
        content_type=row["content_type"],
        title=row["title"],
        title_override=row["title_override"],
        effective_title=row["effective_title"],
        author=row["author"],
        save_intent=row["save_intent"],
        created_at=row["created_at"],
        read_status=row["read_status"],
        pinned=bool(row["pinned"]),
        removed_at=row["removed_at"],
        latest_capture_id=row["latest_capture_id"],
        latest_captured_at=row["latest_captured_at"],
        coverage_mode=row["coverage_mode"],
        missing=missing,
        capture_count=int(row["capture_count"]),
        note_count=int(row["note_count"]),
        tag_count=int(row["tag_count"]),
        tags=tags,
        has_summary=bool(row["has_summary"]),
    )


def list_resources(
    conn: sqlite3.Connection,
    *,
    filters: ResourceFilters | None = None,
    sort: str = "created",
    order: str = "desc",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> ResourceList:
    """收藏列表（以 resource 为一行）。

    :param filters: :class:`ResourceFilters`（None = 无筛选；默认排除软移除）
    :param sort: ``created``（收藏时间，默认）| ``captured``（最近 capture）|
        ``title``（生效标题，覆盖优先）
    :param order: ``desc``（默认）| ``asc``；置顶在任何排序下浮首
    :param page: 1 基页码
    :param page_size: 1..MAX_PAGE_SIZE（默认 50）
    :raises ValueError: 参数越界或枚举外取值
    """
    clean = filters if filters is not None else ResourceFilters()
    if sort not in SORT_KEYS:
        msg = f"sort 只支持 {sorted(SORT_KEYS)}，收到 {sort!r}"
        raise ValueError(msg)
    if order not in SORT_ORDERS:
        msg = f"order 只支持 {sorted(SORT_ORDERS)}，收到 {order!r}"
        raise ValueError(msg)
    if page < 1:
        msg = f"page 必须 ≥1，收到 {page}"
        raise ValueError(msg)
    if not 1 <= page_size <= MAX_PAGE_SIZE:
        msg = f"page_size 必须在 1..{MAX_PAGE_SIZE}，收到 {page_size}"
        raise ValueError(msg)
    sort_key = f"{sort}_{order}"
    vis = visible_where("r")
    unfiltered = clean == _DEFAULT_FILTERS
    if unfiltered:
        total = int(
            conn.execute(_COUNT_UNFILTERED_SQL.replace("__VISIBLE_WHERE__", vis)).fetchone()[
                "total"
            ]
        )
    else:
        params = {
            "content_type": clean.content_type,
            "platform": clean.platform,
            "tag": clean.tag,
            "read_status": clean.read_status,
            "pinned_only": int(clean.pinned_only),
            "topic_id": clean.topic_id,
            "resource_ids": (
                json.dumps(list(clean.resource_ids)) if clean.resource_ids is not None else None
            ),
            "removed_only": 1 if clean.removed_only else 0,
            "include_removed": 1 if (clean.include_removed or clean.removed_only) else 0,
        }
        total = int(
            conn.execute(_COUNT_SQL.replace("__VISIBLE_WHERE__", vis), params).fetchone()["total"]
        )
    pages = max(1, -(-total // page_size))
    offset = (page - 1) * page_size
    if total == 0 or offset >= total:
        return ResourceList(
            items=(), total=total, page=page, page_size=page_size, pages=pages
        )
    if unfiltered:
        page_rows = conn.execute(
            _PAGE_UNFILTERED_SQL_BY_SORT[sort_key].replace("__VISIBLE_WHERE__", vis),
            {"limit": page_size, "offset": offset},
        ).fetchall()
    else:
        page_rows = conn.execute(
            _PAGE_SQL_BY_SORT[sort_key].replace("__VISIBLE_WHERE__", vis),
            {
                **params,
                "limit": page_size,
                "offset": offset,
            },
        ).fetchall()
    if not page_rows:
        return ResourceList(
            items=(), total=total, page=page, page_size=page_size, pages=pages
        )
    page_ids = [str(row[0]) for row in page_rows]
    rows = conn.execute(
        _ENRICH_SQL,
        {"page_ids": json.dumps(page_ids, separators=(",", ":"))},
    ).fetchall()
    items = tuple(_card(row) for row in rows)
    return ResourceList(
        items=items, total=total, page=page, page_size=page_size, pages=pages
    )


def excluded_resource_ids(conn: sqlite3.Connection) -> tuple[str, ...]:
    """软移除资源的 resource_id 清单（检索层默认排除用，主控接线）。

    恢复（restore）后自动不再出现——清单即 ``removed_at IS NOT NULL`` 的
    稀疏行投影，无独立状态可失同步。
    """
    return tuple(
        str(row["resource_id"]) for row in conn.execute(_EXCLUDED_SQL).fetchall()
    )
