"""专题、段落批注、资源关系与 Agent 建议确认流服务（R03-T20，契约 §1.4）。

从「标签收藏」升级为「项目资料整理」的后端半边：专题（topics/topic_members，
表已由 migrations_v5 建好，本模块零 DDL）、段落批注（user_notes 绑定
capture/doc）、用户确认的资源关系（relations 用户确认集）、Agent 整理建议
的独立待确认流（user_notes author=agent）。UI/CLI/MCP 接线归主控（C2 批），
本模块只提供纯服务函数 + 检索/问答范围适配函数。

分层惯例（与 service/notes.py、service/organize.py 同族）：

- **事务边界=调用方管**（notes.py「调用方管」惯例）：本模块写方法只执行
  语句、**不开事务不 COMMIT**——同一请求内的多语句写（如 decide_suggestion
  的「物化笔记/写 relations + 状态落账」）由调用方统一提交，异常由调用方
  ROLLBACK，不留半写状态。接线侧每请求一次 commit（orchestrator ``_session``
  短生命周期模式）。
- **SQL 全部单行字面量 + 参数绑定**（Mimosa 闸门；超长行 ``# noqa: E501``，
  与 catalog/migrations_v5 同款）；用户输入只经 ``?`` 进语句，文本零拼接。
- **序列化纪律**：出参全部 frozen dataclass / str / int，零 HTML；异常消息
  里的 id 一律「前 8 位 + …」脱敏（不含 URL/正文/凭证/理由）。
- **原件与历史不动**：删除专题只删 topics/topic_members 行（资源/笔记/批注/
  relations 全保留）；软移除资源不物理删成员行（沿用 organize
  excluded_resource_ids 的「读侧排除」惯例，默认视图带排除标注）；批注与
  建议永不改写旧行正文（R02「插入新行」惯例的延续；确认流的 status 列是
  唯一允许 UPDATE 的整理状态，updated_at 每次落账）。

## Agent 建议的存储形态（契约无独立列，本模块冻结如下）

- 行形态：``user_notes(kind='suggestion', author='agent', status='pending',
  body=<JSON 信封>)``。**kind='suggestion' 是本模块引入的新 kind 值**（v1
  DDL 的 ``note|tag`` 是列注释不是约束）：pending/已决建议因此**不进**
  service.notes 的 list_notes/latest_note 与 organize 的 note_count（它们
  只认 kind='note' / kind='tag'）——「pending 不进默认笔记视图」由数据
  分层满足，notes.py 零改动。
- 信封（body，紧凑 JSON、键序固定、ensure_ascii=False）：
  笔记建议 ``{"basis":…,"suggest":"note","text":…}``；
  关系建议 ``{"basis":…,"dst":…,"rtype":…,"src":…,"suggest":"relation"}``
  （行挂在 src 资源上——user_notes.resource_id NOT NULL）。
- decide_suggestion(accept=True)：
  - 笔记建议 → suggestion 行 status='active'（信封原样保留=审计），**另插
    一行** kind='note'/author='user'/status='active'/body=text 的用户笔记
    （对应契约 §2.2「agent_suggestion 确认后转 user_note 语义」，进既有
    笔记视图，note_id 不同于 suggestion 行）；
  - 关系建议 → suggestion 行 status='active'，**此时**才写 relations 行
    （pending 阶段零 relations 写入）；relations.note 不写 basis（关系是
    用户确认的事实，agent 依据留在 suggestion 行审计）。
- decide_suggestion(accept=False) → status='rejected'，无任何物化。
- ``by`` 封闭集 ``{'user'}``：确认/拒绝只能来自人类（模型建议不自动成
  事实）；无独立 decided_by 列，决策记录=status 迁移 + updated_at 落账。
- 重复 decide（非 pending 行）→ ValueError；note_id 不存在 → LookupError。

## relations 语义

- 用户确认集（add/remove 写侧封闭集）：``related|supports|contradicts|
  supplements``（contracts.enums.RelationType）；方向有意义（A supports B
  ≠ B supports A）。
- 既有结构关系（读侧并容、写侧只读）：``part_of``（B站合集：src=分集、
  dst=合集）、``embedded_in``（微信嵌入：src=子、dst=父）——由采集管道
  维护，list_relations 归入「结构关系」组，不可经 remove_relation 删除。
  其余非用户确认集的历史值（如导出 manifest 语义里的 repost/similar）读侧
  同归结构/历史组展示。
- 对侧资源软移除不删关系行（无悬挂删除），list 以 ``other_removed`` 标注。

## 范围适配（给主控的接线面）

- :func:`topic_resource_ids`：专题内 resource_id（成员序）。默认排除软移除
  ——与 ``SearchScope(topic_id=…, removed=False)`` 语义一致（search.scope
  的专题片段取全部成员、软移除由 removed 维度另行排除），检索/问答/导出
  范围共用本清单，保证「移除资料在专题与问答范围一致」。
- :func:`topic_scope_note`：范围描述串（成员数/软移除数）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from siftark.contracts.enums import NoteStatus, RelationType
from siftark.jobs import new_ulid
from siftark.service.organize import TagCount, UnknownResource

__all__ = [
    "AgentSuggestion",
    "Annotation",
    "CaptureAnnotations",
    "MemberResult",
    "RelationGroups",
    "RelationItem",
    "RelationResult",
    "SuggestionDecision",
    "TopicDetails",
    "TopicMember",
    "TopicSummary",
    "UnknownCapture",
    "UnknownDocument",
    "UnknownMember",
    "UnknownRelation",
    "UnknownSuggestion",
    "UnknownTopic",
    "USER_RELATION_TYPES",
    "STRUCTURAL_RELATION_TYPES",
    "add_member",
    "add_relation",
    "annotate",
    "create_topic",
    "decide_suggestion",
    "delete_topic",
    "list_annotations",
    "list_relations",
    "list_suggestions",
    "list_topics",
    "remove_member",
    "remove_relation",
    "rename_topic",
    "reorder_members",
    "resource_annotations",
    "set_description",
    "suggest_note",
    "suggest_relation",
    "topic_details",
    "topic_resource_ids",
    "topic_scope_note",
]

#: relations.type 用户确认集（写侧封闭集；契约 §1.4，与 RelationType 同源）
USER_RELATION_TYPES: frozenset[str] = frozenset(
    member.value for member in RelationType
)

#: 既有结构关系（采集管道维护，本模块只读展示；含 manifest 历史语义值）
STRUCTURAL_RELATION_TYPES: frozenset[str] = frozenset({"part_of", "embedded_in"})

#: decide_suggestion 的决策者封闭集（决策只能来自人类）
DECIDERS: frozenset[str] = frozenset({"user"})

#: 建议信封的 suggest 判别值
_SUGGEST_NOTE = "note"
_SUGGEST_RELATION = "relation"


# ---------------------------------------------------------------------------
# 异常（全部 LookupError 子类：目标行不存在；调用方可按基类统一捕获）
# ---------------------------------------------------------------------------


class UnknownTopic(LookupError):
    """topic_id 在 catalog 中不存在。"""


class UnknownCapture(LookupError):
    """capture_id 在 catalog 中不存在。"""


class UnknownDocument(LookupError):
    """doc_id 在 catalog 中不存在。"""


class UnknownMember(LookupError):
    """资源不是该专题的成员（topic_members 行不存在）。"""


class UnknownRelation(LookupError):
    """relations 行不存在（按 src/dst/type 三元组查）。"""


class UnknownSuggestion(LookupError):
    """note_id 在 user_notes 中不存在。"""


# ---------------------------------------------------------------------------
# 数据类（frozen 直出，零 HTML；序列值用 tuple）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TopicSummary:
    """list_topics 一行：专题基本信息 + 成员计数 + 成员资源标签聚合。"""

    topic_id: str
    title: str
    description: str | None
    created_at: str
    updated_at: str
    member_count: int
    removed_member_count: int
    tags: tuple[TagCount, ...]


@dataclass(frozen=True, slots=True)
class TopicMember:
    """专题成员一行（含软移除标注；``removed=True`` 的成员默认视图带排除）。"""

    resource_id: str
    reason: str | None
    added_at: str
    sort_key: int
    platform: str
    content_type: str
    effective_title: str | None
    removed: bool


@dataclass(frozen=True, slots=True)
class TopicDetails:
    """topic_details：专题信息 + 成员清单（成员序）+ 标签聚合。"""

    topic_id: str
    title: str
    description: str | None
    created_at: str
    updated_at: str
    members: tuple[TopicMember, ...]
    tags: tuple[TagCount, ...]


@dataclass(frozen=True, slots=True)
class MemberResult:
    """一次 add_member 的结果（``created=False`` = 幂等命中既有成员行）。"""

    topic_id: str
    resource_id: str
    created: bool


@dataclass(frozen=True, slots=True)
class Annotation:
    """一条段落/快照批注（绑定 capture，可再绑定 doc；doc_ord 供原位定位）。"""

    note_id: str
    capture_id: str
    doc_id: str | None
    doc_ord: int | None
    body: str
    author: str
    created_at: str


@dataclass(frozen=True, slots=True)
class CaptureAnnotations:
    """一个 capture 下的批注组（重抓后旧 capture 组原样保留，V27）。"""

    capture_id: str
    captured_at: str
    items: tuple[Annotation, ...]


@dataclass(frozen=True, slots=True)
class RelationItem:
    """一条关系（双向返回时的行形态；``other_removed`` 标注对侧软移除）。"""

    src: str
    dst: str
    rtype: str
    note: str | None
    direction: str  # outgoing（src=本资源）| incoming（dst=本资源）
    other_removed: bool


@dataclass(frozen=True, slots=True)
class RelationGroups:
    """资源的关系全集：结构关系（管道维护，只读）+ 用户确认关系两组。"""

    structural: tuple[RelationItem, ...]
    user_confirmed: tuple[RelationItem, ...]


@dataclass(frozen=True, slots=True)
class RelationResult:
    """一次 add_relation 的结果（``created=False`` = 三元组已存在，幂等）。"""

    src: str
    dst: str
    rtype: str
    created: bool


@dataclass(frozen=True, slots=True)
class SuggestionDecision:
    """一次 decide_suggestion 的落账结果。

    ``note_id`` = accept 笔记建议时物化的用户笔记行（其余场景 None）；
    ``relation_written`` = accept 关系建议时是否实际写入 relations 行
    （三元组已存在的幂等 accept 为 False，但确认本身成功）。
    """

    suggestion_id: str
    status: str  # active | rejected
    note_id: str | None
    relation_written: bool


@dataclass(frozen=True, slots=True)
class AgentSuggestion:
    """一条 Agent 建议（list_suggestions 视图；信封损坏时结构字段为 None）。"""

    note_id: str
    resource_id: str
    status: str
    suggest: str | None
    text: str | None
    src: str | None
    dst: str | None
    rtype: str | None
    basis: str | None
    created_at: str
    updated_at: str | None


# ---------------------------------------------------------------------------
# 内部工具（脱敏 / 校验 / 事务内时间戳）
# ---------------------------------------------------------------------------


def _brief_id(value: str) -> str:
    """id 脱敏：前 8 位 + …（异常消息里的 id 一律经此，防整值外泄）。"""
    text = value.strip()
    return text if len(text) <= 8 else f"{text[:8]}…"


def _clean(value: str | None) -> str | None:
    """strip；空/纯空白 → None。"""
    text = (value or "").strip()
    return text or None


def _touch_topic(conn: sqlite3.Connection, topic_id: str) -> None:
    """topics.updated_at 落账（表无触发器，契约纪律：每次 UPDATE 显式赋值）。"""
    conn.execute(
        "UPDATE topics SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')"
        " WHERE topic_id = ?",
        (topic_id,),
    )


def _require_topic(conn: sqlite3.Connection, topic_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT topic_id, title, description, created_at, updated_at"
        " FROM topics WHERE topic_id = ?",
        (topic_id,),
    ).fetchone()
    if row is None:
        raise UnknownTopic(f"专题不存在: {_brief_id(topic_id)}")
    return row


def _require_resource(conn: sqlite3.Connection, resource_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM resources WHERE resource_id = ?", (resource_id,)
    ).fetchone()
    if row is None:
        raise UnknownResource(f"资源不存在: {_brief_id(resource_id)}")


def _require_relation(
    conn: sqlite3.Connection, src: str, dst: str, rtype: str
) -> None:
    row = conn.execute(
        "SELECT 1 FROM relations WHERE src_resource_id = ?"
        " AND dst_resource_id = ? AND type = ?",
        (src, dst, rtype),
    ).fetchone()
    if row is None:
        raise UnknownRelation(
            f"关系不存在: {_brief_id(src)} → {_brief_id(dst)} ({rtype})"
        )


# ---------------------------------------------------------------------------
# SQL（全部单行字面量 + 参数绑定；Mimosa 闸门纪律）
# ---------------------------------------------------------------------------

_TOPIC_INSERT_SQL = (
    "INSERT INTO topics (topic_id, title, description) VALUES (?, ?, ?)"
)

_TOPIC_RENAME_SQL = (
    "UPDATE topics SET title = ?,"
    " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE topic_id = ?"
)

_TOPIC_SET_DESC_SQL = (
    "UPDATE topics SET description = ?,"
    " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE topic_id = ?"
)

_TOPIC_DELETE_MEMBERS_SQL = "DELETE FROM topic_members WHERE topic_id = ?"

_TOPIC_DELETE_SQL = "DELETE FROM topics WHERE topic_id = ?"

_TOPICS_LIST_SQL = "SELECT t.topic_id AS topic_id, t.title AS title, t.description AS description, t.created_at AS created_at, t.updated_at AS updated_at, (SELECT COUNT(*) FROM topic_members m WHERE m.topic_id = t.topic_id) AS member_count, (SELECT COUNT(*) FROM topic_members m2 JOIN resource_user_state s ON s.resource_id = m2.resource_id WHERE m2.topic_id = t.topic_id AND s.removed_at IS NOT NULL) AS removed_member_count FROM topics t ORDER BY t.updated_at DESC, t.topic_id"  # noqa: E501

_TOPIC_TAGS_ALL_SQL = "SELECT tm.topic_id AS topic_id, un.body AS tag, COUNT(*) AS n FROM topic_members tm JOIN user_notes un ON un.resource_id = tm.resource_id AND un.kind = 'tag' AND un.author = 'user' AND un.status = 'active' LEFT JOIN resource_user_state s ON s.resource_id = tm.resource_id WHERE s.removed_at IS NULL GROUP BY tm.topic_id, un.body ORDER BY tm.topic_id, COUNT(*) DESC, un.body"  # noqa: E501

_TOPIC_TAGS_ONE_SQL = "SELECT un.body AS tag, COUNT(*) AS n FROM topic_members tm JOIN user_notes un ON un.resource_id = tm.resource_id AND un.kind = 'tag' AND un.author = 'user' AND un.status = 'active' LEFT JOIN resource_user_state s ON s.resource_id = tm.resource_id WHERE tm.topic_id = ? AND s.removed_at IS NULL GROUP BY un.body ORDER BY COUNT(*) DESC, un.body"  # noqa: E501

_TOPIC_MEMBERS_SQL = "SELECT tm.resource_id AS resource_id, tm.reason AS reason, tm.added_at AS added_at, tm.sort_key AS sort_key, r.platform AS platform, r.content_type AS content_type, COALESCE(s.title_override, r.title) AS effective_title, CASE WHEN s.removed_at IS NULL THEN 0 ELSE 1 END AS removed FROM topic_members tm JOIN resources r ON r.resource_id = tm.resource_id LEFT JOIN resource_user_state s ON s.resource_id = tm.resource_id WHERE tm.topic_id = ? ORDER BY tm.sort_key, tm.added_at, tm.resource_id"  # noqa: E501

_MEMBER_REASON_SQL = (
    "SELECT reason FROM topic_members WHERE topic_id = ? AND resource_id = ?"
)

_MEMBER_MAX_SORT_SQL = (
    "SELECT MAX(sort_key) AS max_key FROM topic_members WHERE topic_id = ?"
)

_MEMBER_INSERT_SQL = (
    "INSERT INTO topic_members (topic_id, resource_id, reason, sort_key)"
    " VALUES (?, ?, ?, ?)"
)

_MEMBER_SET_REASON_SQL = (
    "UPDATE topic_members SET reason = ? WHERE topic_id = ? AND resource_id = ?"
)

_MEMBER_DELETE_SQL = (
    "DELETE FROM topic_members WHERE topic_id = ? AND resource_id = ?"
)

_MEMBER_SET_SORT_SQL = (
    "UPDATE topic_members SET sort_key = ? WHERE topic_id = ? AND resource_id = ?"
)

_TOPIC_IDS_ACTIVE_SQL = "SELECT tm.resource_id AS resource_id FROM topic_members tm LEFT JOIN resource_user_state s ON s.resource_id = tm.resource_id WHERE tm.topic_id = ? AND s.removed_at IS NULL ORDER BY tm.sort_key, tm.added_at, tm.resource_id"  # noqa: E501

_TOPIC_IDS_ALL_SQL = "SELECT tm.resource_id AS resource_id FROM topic_members tm LEFT JOIN resource_user_state s ON s.resource_id = tm.resource_id WHERE tm.topic_id = ? ORDER BY tm.sort_key, tm.added_at, tm.resource_id"  # noqa: E501

_TOPIC_SCOPE_COUNTS_SQL = "SELECT COUNT(*) AS total, COALESCE(SUM(CASE WHEN s.removed_at IS NULL THEN 0 ELSE 1 END), 0) AS removed FROM topic_members tm LEFT JOIN resource_user_state s ON s.resource_id = tm.resource_id WHERE tm.topic_id = ?"  # noqa: E501

_CAPTURE_GET_SQL = (
    "SELECT capture_id, resource_id, captured_at FROM captures WHERE capture_id = ?"
)

_DOC_GET_SQL = "SELECT doc_id, capture_id FROM documents WHERE doc_id = ?"

_NOTE_ANNOTATE_SQL = "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status, capture_id, doc_id, updated_at) VALUES (?, ?, 'note', ?, 'user', 'active', ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))"  # noqa: E501

_ANNOTATIONS_SQL = "SELECT n.note_id AS note_id, n.capture_id AS capture_id, n.doc_id AS doc_id, d.ord AS doc_ord, n.body AS body, n.author AS author, n.created_at AS created_at, c.captured_at AS captured_at FROM user_notes n JOIN captures c ON c.capture_id = n.capture_id LEFT JOIN documents d ON d.doc_id = n.doc_id WHERE n.resource_id = ? AND n.kind = 'note' AND n.capture_id IS NOT NULL ORDER BY c.captured_at DESC, c.capture_id DESC, n.created_at, n.note_id"  # noqa: E501

_ANNOTATIONS_ONE_SQL = "SELECT n.note_id AS note_id, n.capture_id AS capture_id, n.doc_id AS doc_id, d.ord AS doc_ord, n.body AS body, n.author AS author, n.created_at AS created_at, c.captured_at AS captured_at FROM user_notes n JOIN captures c ON c.capture_id = n.capture_id LEFT JOIN documents d ON d.doc_id = n.doc_id WHERE n.resource_id = ? AND n.kind = 'note' AND n.capture_id = ? ORDER BY n.created_at, n.note_id"  # noqa: E501

_RELATION_EXISTS_SQL = (
    "SELECT 1 FROM relations WHERE src_resource_id = ?"
    " AND dst_resource_id = ? AND type = ?"
)

_RELATION_INSERT_SQL = (
    "INSERT INTO relations (src_resource_id, dst_resource_id, type, note)"
    " VALUES (?, ?, ?, ?)"
)

_RELATION_SET_NOTE_SQL = (
    "UPDATE relations SET note = ? WHERE src_resource_id = ?"
    " AND dst_resource_id = ? AND type = ?"
)

_RELATION_DELETE_SQL = (
    "DELETE FROM relations WHERE src_resource_id = ?"
    " AND dst_resource_id = ? AND type = ?"
)

_RELATION_OUT_SQL = "SELECT rel.src_resource_id AS src, rel.dst_resource_id AS dst, rel.type AS rtype, rel.note AS note, CASE WHEN s.removed_at IS NULL THEN 0 ELSE 1 END AS other_removed FROM relations rel LEFT JOIN resource_user_state s ON s.resource_id = rel.dst_resource_id WHERE rel.src_resource_id = ? ORDER BY rel.type, rel.dst_resource_id"  # noqa: E501

_RELATION_IN_SQL = "SELECT rel.src_resource_id AS src, rel.dst_resource_id AS dst, rel.type AS rtype, rel.note AS note, CASE WHEN s.removed_at IS NULL THEN 0 ELSE 1 END AS other_removed FROM relations rel LEFT JOIN resource_user_state s ON s.resource_id = rel.src_resource_id WHERE rel.dst_resource_id = ? ORDER BY rel.type, rel.src_resource_id"  # noqa: E501

_NOTE_SUGGESTION_SQL = "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status, updated_at) VALUES (?, ?, 'suggestion', ?, 'agent', 'pending', strftime('%Y-%m-%dT%H:%M:%fZ','now'))"  # noqa: E501

_NOTE_MATERIALIZED_SQL = "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status, updated_at) VALUES (?, ?, 'note', ?, 'user', 'active', strftime('%Y-%m-%dT%H:%M:%fZ','now'))"  # noqa: E501

_NOTE_BY_ID_SQL = (
    "SELECT note_id, resource_id, kind, body, author, status, created_at,"
    " updated_at FROM user_notes WHERE note_id = ?"
)

_SUGGESTION_DECIDE_SQL = (
    "UPDATE user_notes SET status = ?,"
    " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE note_id = ?"
)

_SUGGESTIONS_ALL_SQL = "SELECT note_id, resource_id, status, body, created_at, updated_at FROM user_notes WHERE kind = 'suggestion' AND status = ? ORDER BY created_at DESC, note_id DESC"  # noqa: E501

_SUGGESTIONS_ONE_SQL = "SELECT note_id, resource_id, status, body, created_at, updated_at FROM user_notes WHERE kind = 'suggestion' AND status = ? AND resource_id = ? ORDER BY created_at DESC, note_id DESC"  # noqa: E501


# ---------------------------------------------------------------------------
# 专题 CRUD
# ---------------------------------------------------------------------------


def create_topic(
    conn: sqlite3.Connection, *, title: str, description: str | None = None
) -> TopicSummary:
    """建专题（title 必填非空白；description 可选，纯空白视作无）。

    不做同名去重（重名专题是合法的项目形态，靠 id 区分）。调用方管提交。
    """
    clean_title = _clean(title)
    if clean_title is None:
        raise ValueError("专题标题不能为空")
    clean_desc = _clean(description)
    topic_id = new_ulid()
    conn.execute(_TOPIC_INSERT_SQL, (topic_id, clean_title, clean_desc))
    row = _require_topic(conn, topic_id)
    return TopicSummary(
        topic_id=row["topic_id"],
        title=row["title"],
        description=row["description"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        member_count=0,
        removed_member_count=0,
        tags=(),
    )


def rename_topic(conn: sqlite3.Connection, topic_id: str, title: str) -> TopicDetails:
    """改专题标题（非空白；updated_at 落账）；返回改名后的详情。"""
    clean_title = _clean(title)
    if clean_title is None:
        raise ValueError("专题标题不能为空")
    _require_topic(conn, topic_id)
    conn.execute(_TOPIC_RENAME_SQL, (clean_title, topic_id))
    return topic_details(conn, topic_id)


def set_description(
    conn: sqlite3.Connection, topic_id: str, description: str | None
) -> TopicDetails:
    """设置/清除专题说明（空/纯空白 = 清除）；updated_at 落账。"""
    row = _require_topic(conn, topic_id)
    conn.execute(_TOPIC_SET_DESC_SQL, (_clean(description), topic_id))
    return topic_details(conn, row["topic_id"])


def delete_topic(conn: sqlite3.Connection, topic_id: str) -> None:
    """删除专题：只删 topics/topic_members 行。

    资源、capture、笔记、批注、relations、软移除状态全部不动（契约 §1.4）。
    """
    _require_topic(conn, topic_id)
    conn.execute(_TOPIC_DELETE_MEMBERS_SQL, (topic_id,))
    conn.execute(_TOPIC_DELETE_SQL, (topic_id,))


def list_topics(conn: sqlite3.Connection) -> tuple[TopicSummary, ...]:
    """全部专题（updated_at DESC，近期活跃浮首）+ 成员计数 + 标签聚合。

    标签聚合与 organize.all_tags 同源查询形态（user_notes kind='tag' 按
    body GROUP BY），范围限定为各专题成员资源。
    """
    tags_by_topic: dict[str, list[TagCount]] = {}
    for row in conn.execute(_TOPIC_TAGS_ALL_SQL):
        tags_by_topic.setdefault(row["topic_id"], []).append(
            TagCount(tag=str(row["tag"]), count=int(row["n"]))
        )
    summaries: list[TopicSummary] = []
    for row in conn.execute(_TOPICS_LIST_SQL):
        topic_id = row["topic_id"]
        summaries.append(
            TopicSummary(
                topic_id=topic_id,
                title=row["title"],
                description=row["description"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                member_count=int(row["member_count"]),
                removed_member_count=int(row["removed_member_count"]),
                tags=tuple(tags_by_topic.get(topic_id, ())),
            )
        )
    return tuple(summaries)


def _topic_tags(
    conn: sqlite3.Connection, topic_id: str
) -> tuple[TagCount, ...]:
    return tuple(
        TagCount(tag=str(row["tag"]), count=int(row["n"]))
        for row in conn.execute(_TOPIC_TAGS_ONE_SQL, (topic_id,))
    )


def topic_details(conn: sqlite3.Connection, topic_id: str) -> TopicDetails:
    """专题详情：信息 + 成员清单（成员序，软移除带标注）+ 标签聚合。"""
    row = _require_topic(conn, topic_id)
    members = tuple(
        TopicMember(
            resource_id=member["resource_id"],
            reason=member["reason"],
            added_at=member["added_at"],
            sort_key=int(member["sort_key"]),
            platform=member["platform"],
            content_type=member["content_type"],
            effective_title=member["effective_title"],
            removed=bool(member["removed"]),
        )
        for member in conn.execute(_TOPIC_MEMBERS_SQL, (topic_id,))
    )
    return TopicDetails(
        topic_id=row["topic_id"],
        title=row["title"],
        description=row["description"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        members=members,
        tags=_topic_tags(conn, topic_id),
    )


# ---------------------------------------------------------------------------
# 专题成员
# ---------------------------------------------------------------------------


def add_member(
    conn: sqlite3.Connection,
    topic_id: str,
    resource_id: str,
    *,
    reason: str | None = None,
) -> MemberResult:
    """资源加入专题（带加入理由；软移除资源也允许加入，读侧默认带排除标注）。

    幂等：已在专题内 → 不重复插行，reason 非 None 时更新理由（None 不清空
    既有理由——粗心的无参重放不应抹掉已写的理由；显式清理由留待接线层
    补充入口）。新成员 sort_key=当前最大值+1（追加到末尾）。
    """
    _require_topic(conn, topic_id)
    _require_resource(conn, resource_id)
    clean_reason = _clean(reason)
    existing = conn.execute(
        _MEMBER_REASON_SQL, (topic_id, resource_id)
    ).fetchone()
    if existing is not None:
        if clean_reason is not None:
            conn.execute(_MEMBER_SET_REASON_SQL, (clean_reason, topic_id, resource_id))
        _touch_topic(conn, topic_id)
        return MemberResult(topic_id, resource_id, created=False)
    max_row = conn.execute(_MEMBER_MAX_SORT_SQL, (topic_id,)).fetchone()
    # 注意 0 是合法 sort_key（首成员）：None 判空不能用 or 短路
    next_key = 0 if max_row["max_key"] is None else int(max_row["max_key"]) + 1
    conn.execute(_MEMBER_INSERT_SQL, (topic_id, resource_id, clean_reason, next_key))
    _touch_topic(conn, topic_id)
    return MemberResult(topic_id, resource_id, created=True)


def remove_member(conn: sqlite3.Connection, topic_id: str, resource_id: str) -> None:
    """把资源移出专题（只删 topic_members 行；资源本身与软移除状态不动）。"""
    _require_topic(conn, topic_id)
    existing = conn.execute(
        _MEMBER_REASON_SQL, (topic_id, resource_id)
    ).fetchone()
    if existing is None:
        raise UnknownMember(
            f"资源不是该专题成员: {_brief_id(resource_id)} @ {_brief_id(topic_id)}"
        )
    conn.execute(_MEMBER_DELETE_SQL, (topic_id, resource_id))
    _touch_topic(conn, topic_id)


def reorder_members(
    conn: sqlite3.Connection, topic_id: str, ordered_ids: Sequence[str]
) -> int:
    """按给定顺序重排成员（ordered_ids 必须是当前成员的全排列）。

    未知 id（不是该专题成员）→ LookupError；缺成员/重复 → ValueError；
    sort_key 按列表下标 0..n-1 重写，updated_at 落账。返回成员数。
    """
    _require_topic(conn, topic_id)
    cleaned: list[str] = []
    for raw in ordered_ids:
        value = (raw or "").strip()
        if not value:
            raise ValueError("成员清单含空 id")
        if value in cleaned:
            raise ValueError(f"成员清单重复: {_brief_id(value)}")
        cleaned.append(value)
    current = [
        str(row["resource_id"])
        for row in conn.execute(_TOPIC_IDS_ALL_SQL, (topic_id,))
    ]
    current_set = set(current)
    for value in cleaned:
        if value not in current_set:
            raise UnknownMember(
                f"资源不是该专题成员: {_brief_id(value)} @ {_brief_id(topic_id)}"
            )
    missing = current_set - set(cleaned)
    if missing:
        raise ValueError(
            f"成员清单缺 {len(missing)} 个成员（须为全排列），示例:"
            f" {_brief_id(sorted(missing)[0])}"
        )
    for index, resource_id in enumerate(cleaned):
        conn.execute(_MEMBER_SET_SORT_SQL, (index, topic_id, resource_id))
    _touch_topic(conn, topic_id)
    return len(cleaned)


# ---------------------------------------------------------------------------
# 范围适配（SearchScope 专题维度 / 问答范围的共用接线面）
# ---------------------------------------------------------------------------


def topic_resource_ids(
    conn: sqlite3.Connection, topic_id: str, *, include_removed: bool = False
) -> tuple[str, ...]:
    """专题内 resource_id（成员序：sort_key, added_at, resource_id）。

    默认排除软移除资源（与检索/问答默认范围一致——「移除资料在专题与问答
    范围一致」）；``include_removed=True`` 返回全部成员。未知专题 →
    LookupError。与 ``SearchScope(topic_id=…, removed=False)`` 语义等价。
    """
    _require_topic(conn, topic_id)
    sql = _TOPIC_IDS_ALL_SQL if include_removed else _TOPIC_IDS_ACTIVE_SQL
    return tuple(str(row["resource_id"]) for row in conn.execute(sql, (topic_id,)))


def topic_scope_note(conn: sqlite3.Connection, topic_id: str) -> str:
    """范围描述串（成员数/软移除数），供检索/问答的范围声明展示。"""
    _require_topic(conn, topic_id)
    row = conn.execute(_TOPIC_SCOPE_COUNTS_SQL, (topic_id,)).fetchone()
    total = int(row["total"])
    removed = int(row["removed"])
    active = total - removed
    return f"专题成员 {total} 个（默认有效 {active}，软移除 {removed}）"


# ---------------------------------------------------------------------------
# 段落批注（user_notes kind='note' + capture/doc 绑定；V27 原位置保留）
# ---------------------------------------------------------------------------


def _require_capture(
    conn: sqlite3.Connection, capture_id: str, resource_id: str
) -> sqlite3.Row:
    row = conn.execute(_CAPTURE_GET_SQL, (capture_id,)).fetchone()
    if row is None:
        raise UnknownCapture(f"capture 不存在: {_brief_id(capture_id)}")
    if row["resource_id"] != resource_id:
        raise ValueError(
            f"capture 不属于该资源: {_brief_id(capture_id)}"
            f" @ {_brief_id(resource_id)}"
        )
    return row


def annotate(
    conn: sqlite3.Connection,
    *,
    resource_id: str,
    body: str,
    capture_id: str | None = None,
    doc_id: str | None = None,
) -> str:
    """写一条段落批注（每次插入新行，不覆盖旧行；调用方管提交）。

    绑定语义（契约 §1.4）：``capture_id``+``doc_id`` 绑定快照与段落；重抓
    产生新 capture 后，本行仍指旧 capture 旧 doc_id（原位置保留，V27）。
    只给 ``doc_id`` 时自动绑定其所属 capture；只给 ``capture_id`` 是快照级
    批注；两者都无是资源级批注（等价 notes.attach_note 的 manual 形态）。

    校验：body 非空白（ValueError）；doc/capture 不存在 → LookupError；
    doc 与显式 capture 不一致、或 capture 属于别的资源 → ValueError。
    author='user'、status='active'（批注是用户内容，不走确认流）。
    返回 note_id。
    """
    text = _clean(body)
    if text is None:
        raise ValueError("批注正文不能为空")
    _require_resource(conn, resource_id)
    resolved_capture = _clean(capture_id)
    resolved_doc = _clean(doc_id)
    if resolved_doc is not None:
        doc_row = conn.execute(_DOC_GET_SQL, (resolved_doc,)).fetchone()
        if doc_row is None:
            raise UnknownDocument(f"document 不存在: {_brief_id(resolved_doc)}")
        doc_capture = str(doc_row["capture_id"])
        if resolved_capture is None:
            resolved_capture = doc_capture
        elif resolved_capture != doc_capture:
            raise ValueError(
                f"doc 与 capture 不匹配: {_brief_id(resolved_doc)}"
                f" ∉ {_brief_id(resolved_capture)}"
            )
    if resolved_capture is not None:
        _require_capture(conn, resolved_capture, resource_id)
    note_id = new_ulid()
    conn.execute(
        _NOTE_ANNOTATE_SQL,
        (note_id, resource_id, text, resolved_capture, resolved_doc),
    )
    return note_id


def _annotation(row: sqlite3.Row) -> Annotation:
    return Annotation(
        note_id=row["note_id"],
        capture_id=row["capture_id"],
        doc_id=row["doc_id"],
        doc_ord=row["doc_ord"],
        body=row["body"],
        author=row["author"],
        created_at=row["created_at"],
    )


def list_annotations(
    conn: sqlite3.Connection, resource_id: str
) -> tuple[CaptureAnnotations, ...]:
    """资源的全部快照绑定批注，按 capture 分组（新 capture 组在前）。

    含旧 capture 的历史批注——重抓后原位置批注仍可整组查出（V27）。
    组内按写入顺序（created_at, note_id）。资源级批注（无 capture 绑定）
    不在本视图（那是 notes.list_notes 的领地）。
    """
    groups: list[CaptureAnnotations] = []
    items: list[Annotation] = []
    current: str | None = None
    current_at: str | None = None
    for row in conn.execute(_ANNOTATIONS_SQL, (resource_id,)):
        if current != row["capture_id"]:
            if current is not None:
                groups.append(
                    CaptureAnnotations(current, current_at or "", tuple(items))
                )
            current = str(row["capture_id"])
            current_at = row["captured_at"]
            items = []
        items.append(_annotation(row))
    if current is not None:
        groups.append(CaptureAnnotations(current, current_at or "", tuple(items)))
    return tuple(groups)


def resource_annotations(
    conn: sqlite3.Connection, resource_id: str, capture_id: str
) -> CaptureAnnotations:
    """单 capture 视图：该快照下的批注组（含 captured_at 供历史标注）。

    capture 不存在 → LookupError；属于别的资源 → ValueError。无批注时
    返回空 items 组（重抓前查旧 capture、新旧对照等 UI 场景需要组壳）。
    """
    capture_row = _require_capture(conn, capture_id, resource_id)
    items = tuple(
        _annotation(row)
        for row in conn.execute(_ANNOTATIONS_ONE_SQL, (resource_id, capture_id))
    )
    return CaptureAnnotations(
        capture_id=str(capture_row["capture_id"]),
        captured_at=str(capture_row["captured_at"]),
        items=items,
    )


# ---------------------------------------------------------------------------
# 资源关系（用户确认集写、结构关系只读）
# ---------------------------------------------------------------------------


def _check_relation_args(
    conn: sqlite3.Connection, src: str, dst: str, rtype: str
) -> tuple[str, str, str]:
    clean_src = (src or "").strip()
    clean_dst = (dst or "").strip()
    clean_type = (rtype or "").strip()
    RelationType.value_of(clean_type)  # 封闭集外（含 part_of 等）→ ValueError
    if not clean_src or not clean_dst:
        raise ValueError("src/dst 不能为空")
    if clean_src == clean_dst:
        raise ValueError(f"关系两端不能是同一资源: {_brief_id(clean_src)}")
    _require_resource(conn, clean_src)
    _require_resource(conn, clean_dst)
    return clean_src, clean_dst, clean_type


def add_relation(
    conn: sqlite3.Connection,
    *,
    src: str,
    dst: str,
    rtype: str,
    note: str | None = None,
) -> RelationResult:
    """新增用户确认关系（rtype ∈ related|supports|contradicts|supplements）。

    封闭集外值（含结构关系 part_of/embedded_in 与任意未知值）→ ValueError
    ——结构关系由采集管道维护，不经此 API 新建。src=dst → ValueError；
    资源不存在 → LookupError。同三元组幂等：已存在时 created=False，note
    非 None 则更新备注。方向有意义（A supports B ≠ B supports A）。
    """
    clean_src, clean_dst, clean_type = _check_relation_args(conn, src, dst, rtype)
    clean_note = _clean(note)
    existing = conn.execute(
        _RELATION_EXISTS_SQL, (clean_src, clean_dst, clean_type)
    ).fetchone()
    if existing is not None:
        if clean_note is not None:
            conn.execute(
                _RELATION_SET_NOTE_SQL,
                (clean_note, clean_src, clean_dst, clean_type),
            )
        return RelationResult(clean_src, clean_dst, clean_type, created=False)
    conn.execute(
        _RELATION_INSERT_SQL, (clean_src, clean_dst, clean_type, clean_note)
    )
    return RelationResult(clean_src, clean_dst, clean_type, created=True)


def remove_relation(
    conn: sqlite3.Connection, *, src: str, dst: str, rtype: str
) -> None:
    """删除一条用户确认关系（只允许用户确认集；结构关系不可经此删）。

    结构关系（part_of/embedded_in）→ ValueError（管道维护的事实不手删）；
    行不存在 → LookupError。
    """
    clean_src = (src or "").strip()
    clean_dst = (dst or "").strip()
    clean_type = (rtype or "").strip()
    if clean_type in STRUCTURAL_RELATION_TYPES:
        raise ValueError(
            f"结构关系（{clean_type}）由采集管道维护，不可经本 API 删除"
        )
    RelationType.value_of(clean_type)
    if not clean_src or not clean_dst:
        raise ValueError("src/dst 不能为空")
    _require_relation(conn, clean_src, clean_dst, clean_type)
    conn.execute(_RELATION_DELETE_SQL, (clean_src, clean_dst, clean_type))


def list_relations(
    conn: sqlite3.Connection, resource_id: str
) -> RelationGroups:
    """资源的关系全集（双向：outgoing=src 本资源、incoming=dst 本资源）。

    两组：``structural``（既有结构/历史关系：part_of、embedded_in 及其他
    非用户确认集值——只读展示）；``user_confirmed``（related/supports/
    contradicts/supplements）。对侧资源软移除的关系行保留，``other_removed``
    标注（不悬挂删除）。
    """
    _require_resource(conn, resource_id)
    structural: list[RelationItem] = []
    confirmed: list[RelationItem] = []
    for row in conn.execute(_RELATION_OUT_SQL, (resource_id,)):
        item = RelationItem(
            src=row["src"],
            dst=row["dst"],
            rtype=row["rtype"],
            note=row["note"],
            direction="outgoing",
            other_removed=bool(row["other_removed"]),
        )
        if row["rtype"] in USER_RELATION_TYPES:
            confirmed.append(item)
        else:
            structural.append(item)
    for row in conn.execute(_RELATION_IN_SQL, (resource_id,)):
        item = RelationItem(
            src=row["src"],
            dst=row["dst"],
            rtype=row["rtype"],
            note=row["note"],
            direction="incoming",
            other_removed=bool(row["other_removed"]),
        )
        if row["rtype"] in USER_RELATION_TYPES:
            confirmed.append(item)
        else:
            structural.append(item)
    return RelationGroups(structural=tuple(structural), user_confirmed=tuple(confirmed))


# ---------------------------------------------------------------------------
# Agent 建议确认流（user_notes kind='suggestion' author='agent'；不写 relations）
# ---------------------------------------------------------------------------


def _dump_envelope(payload: dict[str, str]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def suggest_note(
    conn: sqlite3.Connection, *, resource_id: str, body: str, basis: str
) -> str:
    """Agent 建议一条笔记：user_notes(kind='suggestion', author='agent',
    status='pending')，信封 ``{"basis","suggest":"note","text"}``。

    **不进** notes.list_notes/latest_note（kind='suggestion' 分层）；确认后
    由 decide_suggestion 物化为用户笔记。body/basis 非空白（ValueError）；
    资源不存在 → LookupError。返回 suggestion 行 note_id。
    """
    text = _clean(body)
    if text is None:
        raise ValueError("建议正文不能为空")
    clean_basis = _clean(basis)
    if clean_basis is None:
        raise ValueError("建议依据（basis）不能为空")
    _require_resource(conn, resource_id)
    note_id = new_ulid()
    conn.execute(
        _NOTE_SUGGESTION_SQL,
        (note_id, resource_id, _dump_envelope(
            {"basis": clean_basis, "suggest": _SUGGEST_NOTE, "text": text}
        )),
    )
    return note_id


def suggest_relation(
    conn: sqlite3.Connection,
    *,
    src: str,
    dst: str,
    rtype: str,
    basis: str,
) -> str:
    """Agent 建议一条资源关系：落 user_notes pending（**不写 relations**）。

    校验同 add_relation（rtype 用户确认集、src≠dst、两端存在）+ basis 非
    空白。信封 ``{"basis","dst","rtype","src","suggest":"relation"}``，
    行挂在 src 资源上。返回 suggestion 行 note_id。
    """
    clean_src, clean_dst, clean_type = _check_relation_args(conn, src, dst, rtype)
    clean_basis = _clean(basis)
    if clean_basis is None:
        raise ValueError("建议依据（basis）不能为空")
    note_id = new_ulid()
    conn.execute(
        _NOTE_SUGGESTION_SQL,
        (note_id, clean_src, _dump_envelope({
            "basis": clean_basis,
            "dst": clean_dst,
            "rtype": clean_type,
            "src": clean_src,
            "suggest": _SUGGEST_RELATION,
        })),
    )
    return note_id


def _load_suggestion(conn: sqlite3.Connection, note_id: str) -> tuple[sqlite3.Row, dict]:
    row = conn.execute(_NOTE_BY_ID_SQL, (note_id,)).fetchone()
    if row is None:
        raise UnknownSuggestion(f"建议行不存在: {_brief_id(note_id)}")
    if row["kind"] != "suggestion":
        raise ValueError(f"note_id 不是 Agent 建议行: {_brief_id(note_id)}")
    if row["status"] != "pending":
        raise ValueError(
            f"建议已决（{row['status']}），不可重复决定: {_brief_id(note_id)}"
        )
    try:
        envelope = json.loads(row["body"])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"建议信封损坏: {_brief_id(note_id)}") from exc
    if not isinstance(envelope, dict) or envelope.get("suggest") not in (
        _SUGGEST_NOTE,
        _SUGGEST_RELATION,
    ):
        raise ValueError(f"建议信封形态不识别: {_brief_id(note_id)}")
    return row, envelope


def _envelope_str(envelope: dict, key: str) -> str:
    value = envelope.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"建议信封缺字段 {key}")
    return value


def decide_suggestion(
    conn: sqlite3.Connection, note_id: str, *, accept: bool, by: str = "user"
) -> SuggestionDecision:
    """用户确认/拒绝一条 Agent 建议（决策只能来自人类：by 封闭集 {'user'}）。

    - accept 笔记建议 → suggestion 行 status='active'，另插一行
      kind='note'/author='user' 的用户笔记（进既有笔记视图）；
    - accept 关系建议 → suggestion 行 status='active'，**此时**写 relations
      行（幂等：三元组已存在则不重复插，relation_written=False）；
    - reject → status='rejected'，无物化。
    updated_at 落账。非 pending（重复 decide）/信封损坏/非建议行 →
    ValueError；note_id 不存在 → LookupError。调用方管提交（多语句原子性
    由调用方事务保证）。
    """
    if by not in DECIDERS:
        raise ValueError(f"决策者只支持 {sorted(DECIDERS)}，收到 {by!r}")
    row, envelope = _load_suggestion(conn, note_id)
    resource_id = str(row["resource_id"])
    material_note_id: str | None = None
    relation_written = False
    if accept:
        if envelope["suggest"] == _SUGGEST_NOTE:
            text = _envelope_str(envelope, "text")
            material_note_id = new_ulid()
            conn.execute(_NOTE_MATERIALIZED_SQL, (material_note_id, resource_id, text))
        else:
            src = _envelope_str(envelope, "src")
            dst = _envelope_str(envelope, "dst")
            rtype = _envelope_str(envelope, "rtype")
            RelationType.value_of(rtype)  # 防御：信封被改坏时不写脏 relations
            _require_resource(conn, src)
            _require_resource(conn, dst)
            existing = conn.execute(
                _RELATION_EXISTS_SQL, (src, dst, rtype)
            ).fetchone()
            if existing is None:
                conn.execute(_RELATION_INSERT_SQL, (src, dst, rtype, None))
                relation_written = True
        status = NoteStatus.ACTIVE.value
    else:
        status = NoteStatus.REJECTED.value
    conn.execute(_SUGGESTION_DECIDE_SQL, (status, note_id))
    return SuggestionDecision(
        suggestion_id=note_id,
        status=status,
        note_id=material_note_id,
        relation_written=relation_written,
    )


def list_suggestions(
    conn: sqlite3.Connection,
    resource_id: str | None = None,
    *,
    status: str = "pending",
) -> tuple[AgentSuggestion, ...]:
    """Agent 建议清单（默认 pending；供确认流 UI / CLI 渲染）。

    ``status`` ∈ active|pending|rejected（NoteStatus 封闭集）；``resource_id``
    可选过滤（关系建议按其挂载的 src 资源计）。信封损坏的行不炸读路径：
    结构字段为 None、basis 退化为原始 body（如实可见，不伪装成功）。
    """
    clean_status = (status or "").strip()
    NoteStatus.value_of(clean_status)
    clean_resource = _clean(resource_id)
    if clean_resource is None:
        rows = conn.execute(_SUGGESTIONS_ALL_SQL, (clean_status,)).fetchall()
    else:
        rows = conn.execute(
            _SUGGESTIONS_ONE_SQL, (clean_status, clean_resource)
        ).fetchall()
    results: list[AgentSuggestion] = []
    for row in rows:
        suggest: str | None = None
        text: str | None = None
        src: str | None = None
        dst: str | None = None
        rtype: str | None = None
        basis: str | None = row["body"]
        try:
            envelope = json.loads(row["body"])
        except (TypeError, ValueError):
            envelope = None
        if isinstance(envelope, dict):
            raw_suggest = envelope.get("suggest")
            if isinstance(raw_suggest, str):
                suggest = raw_suggest
            raw_text = envelope.get("text")
            if isinstance(raw_text, str):
                text = raw_text
            raw_src = envelope.get("src")
            if isinstance(raw_src, str):
                src = raw_src
            raw_dst = envelope.get("dst")
            if isinstance(raw_dst, str):
                dst = raw_dst
            raw_rtype = envelope.get("rtype")
            if isinstance(raw_rtype, str):
                rtype = raw_rtype
            raw_basis = envelope.get("basis")
            if isinstance(raw_basis, str):
                basis = raw_basis
        results.append(
            AgentSuggestion(
                note_id=row["note_id"],
                resource_id=row["resource_id"],
                status=row["status"],
                suggest=suggest,
                text=text,
                src=src,
                dst=dst,
                rtype=rtype,
                basis=basis,
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
        )
    return tuple(results)
