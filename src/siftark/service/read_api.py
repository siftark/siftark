"""有界只读 MCP 契约的服务层装配（R03-T14，契约 §4.1/§4.2/§4.4/§8）。

Agent 详细阅读的四个数据装配入口 + search hit 的 ``kind`` 补齐助手；
``mcp_server/server.py`` 的工具注册/协议级验收归主控（本模块是薄包装的
数据面）。全部**纯读**：不写库、不开事务、零 HTML 拼接、零凭证面。

四个装配入口（契约 §4.2 工具形态的服务层超集）：

- :func:`list_resources`：资源清单分页（默认 50/上限 100；排序
  ``updated_at`` 降序 + ``resource_id`` 平局锚——契约 §3.2）。
  ``updated_at`` 是派生值：最新 capture 的 ``captured_at``，无 capture
  回退 ``resources.created_at``。cursor=base64 JSON
  ``{v, scope_hash, sort_key, offset}``（与 search/retrieval 同构自研：
  数据变化以 ``consistency='shifted'`` 如实提示不报错；filters 变化
  → :class:`ScopeMismatchError`；坏值 → :class:`BadCursorError`）。
- :func:`get_resource_details`：resource 全档案 + captures 列表
  （selected 标注 = :func:`siftark.service.capture_select.select_capture`
  的 R02 语义——失败重抓不挤掉可读旧版本）+ 分层质量 + 笔记（含
  pending 的 agent 建议，status 如实标注）+ 附件**仅描述**（登记形态
  直出，path 原样描述、绝不解析拼接——契约 §6 防穿越纪律的读侧形态）。
- :func:`read_outline`：capture 目录（capture_id 缺省走 select_capture）；
  直接包 :func:`siftark.service.reader_nav.outline`——目录不回正文
  （Outline 数据类本就不含块文本）。
- :func:`read_documents`：正文块有界分页（默认 20/上限 50；邻接 ≤10 块/
  侧）。cursor 解码为 ``start_doc_id``（reader_nav 续读锚）；``around``
  邻接按锚解析路由：当前集合锚 → ``read_range`` 窗口（带 total/续读
  cursor）；历史集合锚 → ``adjacent`` 在其**所属历史集合**内导航
  （块带 ``current=False`` + ``revision``，契约 §4.4——T11 引擎已保证，
  本层序列化不丢字段）。

预算校验（契约 §8，越界 ValueError 不静默夹取；server 层转 400）：
清单 limit 1..100（默认 50）；正文 limit 1..50（默认 20）；before/after
0..10；around（before/after>0）必须配 ``around_doc_id``，且与 cursor /
section 过滤互斥（窗口按锚所在集合展开，不按章节过滤）。

错误纪律（脱敏）：未知 resource/capture/doc → :class:`LookupError`，
消息只含 id 前 8 位 + …（与 reader_nav 同款）；入参越界 ValueError 的
参数值可回显（用户自己给的）；固定文案错误（cursor/scope）不携带任何
数据内容。**origins 语义提醒（主控已拍板）**：来源元数据（标题/作者/
日期）命中 origin='source'——工具描述应写明 ``origins={source}`` 含
来源标题命中（T09 的 KeywordHit docstring 语义）。

SQL 纪律（Mimosa 闸门）：主语句单行字面量 + ``?`` 绑定；filters 片段
沿用 search/scope 的固定字面片段风格（占位符个数随维度取值数变化，
文本里只有 ``?`` 与列名字面量，无用户输入）。本卡过滤全等值匹配
（IN），无 LIKE 面（search/keyword 的 ``_escape_like`` 因此未引入）。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from siftark.catalog.evidence import SOURCE_TITLE_SQL
from siftark.catalog.visibility import visible_where
from siftark.contracts import QualityReport
from siftark.contracts.enums import SaveIntent, effective_save_intent
from siftark.search.scope import READ_STATUS_VALUES
from siftark.service import reader_nav
from siftark.service.capture_select import UnknownCapture, select_capture
from siftark.service.derivations import resolve_doc
from siftark.service.quality import get_quality
from siftark.service.reader_nav import (
    DEFAULT_READ_LIMIT,
    ReaderBlock,
    _id_prefix,
    _section_param_to_path,
)

__all__ = [
    "DEFAULT_LIST_LIMIT",
    "MAX_LIST_LIMIT",
    "LIST_FILTER_KEYS",
    "AttachmentInfo",
    "BadCursorError",
    "CaptureInfo",
    "DocumentsPage",
    "NoteInfo",
    "ResourceDetails",
    "ResourcePage",
    "ResourceProfile",
    "ResourceSummary",
    "ScopeMismatchError",
    "get_resource_details",
    "hit_kind",
    "list_resources",
    "read_documents",
    "read_outline",
]

#: 资源清单分页预算（契约 §8：默认 50 / 上限 100）
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 100

#: list_resources filters 白名单（契约 §4.2；removed 默认排除软移除——
#: 与 SearchScope.removed=False 的安全默认一致，软移除资源仍可按 id
#: 直接 get_resource_details）
LIST_FILTER_KEYS: frozenset[str] = frozenset(
    {"platform", "content_type", "save_intent", "read_status", "removed"}
)

#: cursor JSON 的版本标记（格式演进时旧 cursor 走 BadCursorError 而非误解析）
_CURSOR_VERSION = 1

#: 附件 kind → 人读描述（登记形态的描述面；未知 kind 原样回显 kind 本身）
_ARTIFACT_KIND_LABELS: dict[str, str] = {
    "source_html": "来源 HTML 快照",
    "source_text": "正文全文",
    "transcript_readable": "可读转写",
    "transcript_raw": "原始转写",
    "summary": "AI 摘要",
    "audio": "音频轨",
    "video": "视频轨",
    "video_cache": "导入的视频缓存",
    "frame": "视频帧",
    "screenshot": "页面截图",
    "video_cover": "视频封面",
    "repository_profile": "仓库档案",
    "readme_raw": "原始 README",
    "post_discussion": "可见评论",
    "note": "备注附件",
}


class BadCursorError(ValueError):
    """cursor 坏值 / 翻页越界（脱敏固定文案；server 层映射 400）。"""

    def __init__(self) -> None:
        super().__init__("cursor 无效或翻页参数越界：请从首页重新发起")


class ScopeMismatchError(ValueError):
    """续页范围（filters / resource / capture / section）与首页不一致。"""

    def __init__(self) -> None:
        super().__init__("续页条件（范围）与首页不一致：范围变化请重新发起，不能续页")


# ---------------------------------------------------------------------------
# 返回类型（全部 dataclass 直出；序列化纪律=数据形态，零转义零拼接）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResourceSummary:
    """清单条目（契约 §4.2 list_resources item；不含正文）。

    - ``title``：有效标题（``title_override`` 优先，无覆盖行回退来源标题）；
    - ``updated_at``：派生值——最新 capture 的 ``captured_at``，无 capture
      回退 ``resources.created_at``（排序键，契约 §3.2）；
    - ``quality_digest``：最新 capture 的覆盖度摘要串
      （``{coverage_mode}·完整|不完整``；无 capture → ``无 capture``）。
    """

    resource_id: str
    title: str | None
    platform: str
    content_type: str
    save_intent: str | None
    updated_at: str
    quality_digest: str


@dataclass(frozen=True, slots=True)
class ResourcePage:
    """``list_resources`` 的返回：本页条目 + 分页导航素材。

    - ``total``：满足 filters 的资源总数（分页前；含软移除与否取决于
      ``removed`` 过滤）；
    - ``next_cursor``：还有下一页时给出（透传即续页）；
    - ``consistency``：None（一致）| ``'shifted'``（续页时底层数据已
      变化——以 offset 续读不报错，消费方应提示结果可能漂移）。
    """

    items: tuple[ResourceSummary, ...]
    total: int
    next_cursor: str | None
    consistency: str | None


@dataclass(frozen=True, slots=True)
class ResourceProfile:
    """resource 全档案（契约 §4.2 get_resource_details.resource 超集）。

    ``title``=有效标题（覆盖优先）；``source_title``=来源原题（V12：改名后
    原标题仍可见）；个人整理三列来自 resource_user_state（稀疏行→默认值：
    unread / 未置顶 / 未移除 / 无覆盖）。
    """

    resource_id: str
    platform: str
    native_id: str
    part_id: str | None
    content_type: str
    title: str | None
    source_title: str | None
    author: str | None
    save_intent: str | None
    created_at: str
    title_override: str | None
    read_status: str
    pinned: bool
    removed_at: str | None


@dataclass(frozen=True, slots=True)
class CaptureInfo:
    """capture 列表条目；``current``=selected 标注（R02 选择器语义：
    失败重抓（tier 退化）不挤掉可读旧版本）。"""

    capture_id: str
    captured_at: str
    access_state: str
    coverage_mode: str
    current: bool


@dataclass(frozen=True, slots=True)
class NoteInfo:
    """笔记条目（契约 §4.2 并入 get_resource_details 的 notes 形态）。

    pending 的 agent 建议行 ``author='agent'`` + ``status='pending'``
    如实标注（契约 §1.4；凭证类永不入库——user_notes 无凭证面）。
    """

    note_id: str
    kind: str
    body: str
    author: str
    status: str
    capture_id: str | None
    doc_id: str | None
    created_at: str


@dataclass(frozen=True, slots=True)
class AttachmentInfo:
    """附件**仅描述**条目（登记形态直出；绝不回内容、绝不解析路径）。

    ``path`` 是登记的相对路径**原样字符串**（本模块不 resolve、不拼接、
    不探测存在性——恶意文件名以数据形态描述，无路径穿越面）；
    ``description``=kind 的人读标签（未知 kind 回显 kind 本身）。
    """

    artifact_id: str
    capture_id: str
    kind: str
    path: str
    mime: str | None
    bytes: int | None
    sha256: str | None
    description: str


@dataclass(frozen=True, slots=True)
class ResourceDetails:
    """``get_resource_details`` 的返回（契约 §4.2 形态 + notes 全量并入）。"""

    resource: ResourceProfile
    captures: tuple[CaptureInfo, ...]
    quality: QualityReport | None
    notes: tuple[NoteInfo, ...]
    attachments: tuple[AttachmentInfo, ...]


@dataclass(frozen=True, slots=True)
class DocumentsPage:
    """``read_documents`` 的返回：一页正文块（ReaderBlock 全字段+provenance）。

    - 翻页模式（无 around）：``total``=过滤范围内总块数、``has_more``、
      ``next_cursor``（透传即续页；锚漂移成历史集合时引擎 LookupError
      如实报错，不静默回退）；
    - around 邻接模式（before/after>0）：当前集合锚 → ``total``/``has_more``
      /``next_cursor`` 同翻页；**历史集合锚** → ``total``/``has_more``/
      ``next_cursor`` 为 None，页级带 ``current=False``+``revision``+
      ``version_note``（契约 §4.4 历史注记），``anchor_index``=锚在
      blocks 内位置（首尾有界）。
    """

    resource_id: str
    capture_id: str
    blocks: tuple[ReaderBlock, ...]
    total: int | None
    has_more: bool | None
    next_cursor: str | None
    anchor_doc_id: str | None = None
    anchor_index: int | None = None
    current: bool | None = None
    revision: int | None = None
    version_note: str | None = None


# ---------------------------------------------------------------------------
# cursor 编解码（base64(json)；与 search/retrieval 同构，坏值一律脱敏固定文案）
# ---------------------------------------------------------------------------


def _encode_cursor(payload: dict) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> dict:
    """cursor → payload dict；任何坏值 → BadCursorError（脱敏固定文案）。"""
    try:
        raw = base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True)
        decoded = json.loads(raw)
    except (binascii.Error, UnicodeError, ValueError, json.JSONDecodeError):
        raise BadCursorError from None
    if not isinstance(decoded, dict) or decoded.get("v") != _CURSOR_VERSION:
        raise BadCursorError
    return decoded


def _scope_hash(payload: dict) -> str:
    """范围字典 → 稳定指纹（sha256 前 16 hex；键序固定、紧凑分隔）。"""
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 入参校验（与 reader_nav/search.retrieval 同形态：不静默夹取，失败如实）
# ---------------------------------------------------------------------------


def _validate_list_limit(limit: int) -> None:
    bad = isinstance(limit, bool) or not isinstance(limit, int)
    if bad or limit < 1 or limit > MAX_LIST_LIMIT:
        msg = f"limit 必须是 1..{MAX_LIST_LIMIT} 的整数，收到 {limit!r}"
        raise ValueError(msg)


def _filter_values(key: str, raw: object) -> tuple[str, ...]:
    """单维 filter 值 → 归一元组（str=逗号分隔多值，Sequence=元素直取）。"""
    if isinstance(raw, str):
        values = tuple(v for v in (part.strip() for part in raw.split(",")) if v)
    elif isinstance(raw, Sequence):
        if not all(isinstance(v, str) for v in raw):
            msg = f"filter {key} 只接受字符串值，收到 {raw!r}"
            raise ValueError(msg)
        values = tuple(v for v in (s.strip() for s in raw) if v)
    else:
        msg = f"filter {key} 只接受字符串或字符串序列，收到 {raw!r}"
        raise ValueError(msg)
    if not values:
        msg = f"filter {key} 的值不能为空（不过滤请移除该键）"
        raise ValueError(msg)
    return values


def _normalize_list_filters(filters: Mapping[str, object] | None) -> dict[str, object]:
    """filters 白名单校验 + 归一（封闭集维度拒绝集外值，不静默收编）。

    返回键序稳定的归一形态：platform/content_type/save_intent/read_status
    → tuple[str, ...]；removed → bool（**恒在**——缺省 False=排除软移除，
    与 SearchScope.removed=False 的安全默认一致）。
    """
    clean: dict[str, object] = {"removed": False}
    if not filters:
        return clean
    unknown = set(filters) - LIST_FILTER_KEYS
    if unknown:
        msg = (
            f"不支持的 filter 键: {', '.join(sorted(unknown))}；"
            f"支持 {', '.join(sorted(LIST_FILTER_KEYS))}"
        )
        raise ValueError(msg)
    for key in sorted(filters):
        raw = filters[key]
        if key == "removed":
            if isinstance(raw, bool):
                clean[key] = raw
                continue
            text = raw if isinstance(raw, str) else None
            if text is None or text.strip().lower() not in ("true", "false"):
                msg = f"filter removed 只接受 true/false，收到 {raw!r}"
                raise ValueError(msg)
            clean[key] = text.strip().lower() == "true"
            continue
        values = _filter_values(key, raw)
        if key == "save_intent":
            for value in values:  # 封闭集校验（契约 §2.3）
                SaveIntent.value_of(value)
        if key == "read_status":
            for value in values:  # 封闭集校验（与 organize.READ_STATUSES 同集）
                if value not in READ_STATUS_VALUES:
                    msg = f"read_status 只支持 {sorted(READ_STATUS_VALUES)}，收到 {value!r}"
                    raise ValueError(msg)
        clean[key] = values
    return clean


# ---------------------------------------------------------------------------
# 资源/capture 解析（LookupError 脱敏；capture_id 缺省走 R02 选择器）
# ---------------------------------------------------------------------------

_SQL_RESOURCE_EXISTS = "SELECT resource_id FROM resources WHERE resource_id=?"  # noqa: E501

_SQL_CAPTURE_BELONGS = "SELECT capture_id FROM captures WHERE capture_id=? AND resource_id=?"  # noqa: E501


def _require_resource(conn: sqlite3.Connection, resource_id: str) -> None:
    """resource 存在性校验；未知 → LookupError（id 前缀脱敏）。"""
    row = conn.execute(_SQL_RESOURCE_EXISTS, (resource_id,)).fetchone()
    if row is None:
        msg = f"resource 不存在: {_id_prefix(resource_id)}"
        raise LookupError(msg)


def _resolve_capture(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str | None,
    library_root: Path | None,
) -> str:
    """读取用 capture 解析：显式 capture_id=归属校验；缺省=R02 选择器。

    缺省路径需要 ``library_root``（tier2 盘上 artifact 探测）；未提供 →
    ValueError 如实说明（不猜 tier、不静默降级为「最新 capture」）。
    """
    _require_resource(conn, resource_id)
    if capture_id is not None:
        row = conn.execute(_SQL_CAPTURE_BELONGS, (capture_id, resource_id)).fetchone()
        if row is None:
            msg = f"capture 不存在或不属于资源 {_id_prefix(resource_id)}: {_id_prefix(capture_id)}"
            raise LookupError(msg)
        return capture_id
    if library_root is None:
        msg = "capture_id 缺省时必须提供 library_root（默认 capture 选择需要盘上探测）"
        raise ValueError(msg)
    try:
        selected = select_capture(conn, resource_id, library_root=library_root)
    except UnknownCapture as exc:  # 资源存在但无 capture（任务未完成）
        raise LookupError(f"资源 {_id_prefix(resource_id)} 无可用 capture") from exc
    return selected.capture_id


# ---------------------------------------------------------------------------
# list_resources
# ---------------------------------------------------------------------------

#: 以最近抓取时间排序。时间相同取 ID 较大的版本，覆盖范围取自同一行。
#: 不采用阅读页的正文优先规则，清单须反映新近的失败和仅元数据版本。
_SQL_LIST_RESOURCES = """
WITH recent AS (
    SELECT resource_id, captured_at, coverage_mode, coverage_complete,
           ROW_NUMBER() OVER (
               PARTITION BY resource_id ORDER BY captured_at DESC, capture_id DESC
           ) AS position
    FROM captures
)
SELECT r.resource_id, COALESCE(u.title_override, r.title) AS title,
       r.platform, r.content_type, r.save_intent,
       COALESCE(c.captured_at, r.created_at) AS updated_at,
       c.coverage_mode, c.coverage_complete
FROM resources r
LEFT JOIN resource_user_state u ON u.resource_id = r.resource_id
LEFT JOIN recent c ON c.resource_id = r.resource_id AND c.position = 1
WHERE 1=1
"""

#: 排序冻结（契约 §3.2）：updated_at 降序 + resource_id 平局锚（过滤片段
#: 拼在其前——全部字面量常量，无用户输入进文本）
_ORDER_BY_SQL = " ORDER BY updated_at DESC, r.resource_id"

#: 过滤片段（固定字面量 + ``?`` 占位；占位符个数随维度取值数变化——与
#: search/scope 的 _in_clause 同风格，文本无用户输入）
_PLATFORM_SQL = " AND r.platform IN ({q})"
_CONTENT_TYPE_SQL = " AND r.content_type IN ({q})"
_SAVE_INTENT_SQL = " AND CASE WHEN r.save_intent IS NOT NULL THEN r.save_intent WHEN r.content_type='site' THEN 'site_entry' WHEN r.content_type='file' THEN 'file_register' ELSE 'page' END IN ({q})"  # noqa: E501
_READ_STATUS_SQL = " AND COALESCE(u.read_status, 'unread') IN ({q})"
_NOT_REMOVED_SQL = " AND u.removed_at IS NULL"


def _in_fragment(template: str, count: int) -> str:
    """``{q}`` → 逗号相连的 ``?`` 占位（无用户输入进文本）。"""
    return template.format(q=",".join("?" * count))


def _quality_digest(coverage_mode: str | None, coverage_complete: int | None) -> str:
    """最新 capture 的覆盖度摘要串（无 capture → 如实「无 capture」）。"""
    if coverage_mode is None:
        return "无 capture"
    label = "完整" if coverage_complete else "不完整"
    return f"{coverage_mode}·{label}"


def list_resources(
    conn: sqlite3.Connection,
    *,
    cursor: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    filters: Mapping[str, object] | None = None,
    safe_titles: bool = False,
) -> ResourcePage:
    """资源清单分页（契约 §4.2 list_resources / §8 预算 50/100）。

    :param conn: catalog 连接（row_factory=sqlite3.Row）
    :param cursor: 续页游标（首页 None）；坏值→BadCursorError、filters
        变化→ScopeMismatchError（均脱敏固定文案，server 层映射 400）
    :param limit: 本页条数（1..100，默认 50；越界 ValueError）
    :param filters: ``{platform, content_type, save_intent, read_status,
        removed}``——前四维等值过滤（值支持逗号分隔多值或序列；save_intent/
        read_status 封闭集校验）；``removed`` 缺省/False=排除软移除
        （SearchScope 同款安全默认），True=显式含已移除
    :return: :class:`ResourcePage`（items 不含正文；total=分页前总数）

    排序冻结（契约 §3.2）：``updated_at`` 降序 + ``resource_id`` 平局锚——
    同一 (filters, 数据版本) 下顺序确定，分页不漏不重；数据变化以
    ``consistency='shifted'`` 如实提示（锚位校验：上页末条不在预期位置）。
    """
    _validate_list_limit(limit)
    clean = _normalize_list_filters(filters)
    current_hash = _scope_hash(
        {key: (list(value) if isinstance(value, tuple) else value) for key, value in clean.items()}
    )

    offset = 0
    anchor: str | None = None
    if cursor is not None:
        decoded = _decode_cursor(cursor)
        cursor_hash = decoded.get("scope_hash")
        raw_offset = decoded.get("offset")
        raw_sort_key = decoded.get("sort_key")
        if cursor_hash != current_hash:
            raise ScopeMismatchError
        if not isinstance(raw_offset, int) or isinstance(raw_offset, bool) or raw_offset < 0:
            raise BadCursorError
        if raw_sort_key is not None and not isinstance(raw_sort_key, str):
            raise BadCursorError
        offset = raw_offset
        anchor = raw_sort_key

    where_parts: list[str] = []
    params: list[str] = []
    for key in sorted(clean):
        value = clean[key]
        if key == "platform":
            where_parts.append(_in_fragment(_PLATFORM_SQL, len(value)))
            params.extend(value)
        elif key == "content_type":
            where_parts.append(_in_fragment(_CONTENT_TYPE_SQL, len(value)))
            params.extend(value)
        elif key == "save_intent":
            where_parts.append(_in_fragment(_SAVE_INTENT_SQL, len(value)))
            params.extend(value)
        elif key == "read_status":
            where_parts.append(_in_fragment(_READ_STATUS_SQL, len(value)))
            params.extend(value)
        elif key == "removed" and value is False:
            where_parts.append(_NOT_REMOVED_SQL)

    query_sql = _SQL_LIST_RESOURCES.replace("WHERE 1=1", f"WHERE {visible_where('r')}", 1)
    if safe_titles:
        query_sql = query_sql.replace(
            "COALESCE(u.title_override, r.title) AS title",
            f"CASE WHEN ({SOURCE_TITLE_SQL}) IS NULL THEN "
            f"CASE WHEN u.title_override = r.title THEN '' ELSE COALESCE(u.title_override, '') END "
            f"ELSE COALESCE(u.title_override, ({SOURCE_TITLE_SQL})) END AS title",
        )
    rows = conn.execute(query_sql + "".join(where_parts) + _ORDER_BY_SQL, params).fetchall()
    total = len(rows)

    consistency: str | None = None
    if cursor is not None and anchor is not None and offset >= 1:
        # 越界判断先行（审查 P1-1；契约 §3.2「续页时数据变化不报错」）：
        # 结果集收缩到 offset 之下（含 total==0）时锚位行已不存在，按数据
        # 变化如实提示 shifted——绝不读 rows[offset-1] 让 IndexError 逃逸。
        # 注：判据用 ``offset > total``——``offset == total`` 时 rows[offset-1]
        # 仍是合法末行（锚可验证），锚未漂移的翻出界走下方 BadCursorError。
        if offset > total:
            consistency = "shifted"
        else:
            expected = rows[offset - 1]
            actual_key = f"{expected['updated_at']}|{expected['resource_id']}"
            if actual_key != anchor:
                consistency = "shifted"
    if consistency is None and offset > 0 and total > 0 and offset >= total:
        # 锚未漂移却翻出界 = 翻页参数错误（契约 §3.1：明确报错，非「无资料」）
        raise BadCursorError

    page = rows[offset : offset + limit]
    items = tuple(
        ResourceSummary(
            resource_id=row["resource_id"],
            title=row["title"],
            platform=row["platform"],
            content_type=row["content_type"],
            # R03-T18：NULL 行按 content_type 推断（契约 §2.3 读侧统一出口）
            save_intent=effective_save_intent(row["save_intent"], row["content_type"]),
            updated_at=row["updated_at"],
            quality_digest=_quality_digest(row["coverage_mode"], row["coverage_complete"]),
        )
        for row in page
    )
    next_cursor: str | None = None
    if offset + limit < total and page:
        last = page[-1]
        next_cursor = _encode_cursor(
            {
                "v": _CURSOR_VERSION,
                "scope_hash": current_hash,
                "sort_key": f"{last['updated_at']}|{last['resource_id']}",
                "offset": offset + limit,
            }
        )
    return ResourcePage(items=items, total=total, next_cursor=next_cursor, consistency=consistency)


# ---------------------------------------------------------------------------
# get_resource_details
# ---------------------------------------------------------------------------

_SQL_RESOURCE_PROFILE = (
    f"SELECT r.resource_id, r.platform, r.native_id, r.part_id, r.content_type, "
    f"({SOURCE_TITLE_SQL}) AS title, r.author, r.save_intent, r.created_at "
    f"FROM resources r WHERE r.resource_id=?"
)  # noqa: E501

_SQL_USER_STATE = "SELECT read_status, pinned, removed_at, title_override FROM resource_user_state WHERE resource_id=?"  # noqa: E501

_SQL_CAPTURES = "SELECT capture_id, captured_at, access_state, coverage_mode FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC"  # noqa: E501

_SQL_NOTES = "SELECT note_id, kind, body, author, status, capture_id, doc_id, created_at FROM user_notes WHERE resource_id=? ORDER BY created_at DESC, note_id DESC"  # noqa: E501

_SQL_ATTACHMENTS = "SELECT a.artifact_id, a.capture_id, a.kind, a.path, a.mime, a.bytes, a.sha256 FROM artifacts a JOIN captures c ON c.capture_id = a.capture_id WHERE c.resource_id=? ORDER BY c.captured_at DESC, c.capture_id DESC, a.created_at, a.artifact_id"  # noqa: E501


def get_resource_details(
    conn: sqlite3.Connection,
    resource_id: str,
    *,
    library_root: Path | None = None,
) -> ResourceDetails:
    """resource 全档案 + captures（selected 标注）+ 质量 + 笔记 + 附件描述。

    - captures 的 ``current`` 标注走 :func:`select_capture`（R02 语义：
      失败重抓不挤掉可读旧版本）；资源有 capture 而 ``library_root`` 未
      提供 → ValueError（selected 标注需要盘上探测，不猜）；
    - ``quality``：selected capture 的分层质量（无 capture_quality 行 →
      None=未评估，消费方显示 unknown——契约 §1.3）；
    - ``notes``：全部笔记+标签行（新→旧）；pending 的 agent 建议
      ``author``/``status`` 如实标注；**凭证类绝不出现**（user_notes 表
      无凭证面，本模块也不做任何凭证读取）；
    - ``attachments``：登记资产**仅描述**（kind/path/mime/bytes/sha256/
      描述 + artifact_id/capture_id 定位）；path 原样字符串直出，不解析
      不拼接不探测（恶意文件名零穿越面）。

    :raises LookupError: resource_id 不存在（消息只含 id 前缀）
    """
    _require_resource(conn, resource_id)
    row = conn.execute(_SQL_RESOURCE_PROFILE, (resource_id,)).fetchone()
    assert row is not None  # _require_resource 已校验
    state = conn.execute(_SQL_USER_STATE, (resource_id,)).fetchone()
    title_override = None if state is None else state["title_override"]

    capture_rows = conn.execute(_SQL_CAPTURES, (resource_id,)).fetchall()
    selected_id: str | None = None
    if capture_rows:
        if library_root is None:
            msg = "get_resource_details 需要 library_root（selected capture 标注需要盘上探测）"
            raise ValueError(msg)
        try:
            selected = select_capture(conn, resource_id, library_root=library_root)
        except UnknownCapture as exc:  # 防御：有 capture 行时选择器不应失败
            raise LookupError(f"资源 {_id_prefix(resource_id)} capture 选择失败") from exc
        selected_id = selected.capture_id
    captures = tuple(
        CaptureInfo(
            capture_id=cap["capture_id"],
            captured_at=cap["captured_at"],
            access_state=cap["access_state"],
            coverage_mode=cap["coverage_mode"],
            current=cap["capture_id"] == selected_id,
        )
        for cap in capture_rows
    )

    quality = get_quality(conn, selected_id) if selected_id is not None else None

    notes = tuple(
        NoteInfo(
            note_id=note["note_id"],
            kind=note["kind"],
            body=note["body"],
            author=note["author"] or "user",
            status=note["status"] or "active",
            capture_id=note["capture_id"],
            doc_id=note["doc_id"],
            created_at=note["created_at"],
        )
        for note in conn.execute(_SQL_NOTES, (resource_id,)).fetchall()
    )

    attachments = tuple(
        AttachmentInfo(
            artifact_id=art["artifact_id"],
            capture_id=art["capture_id"],
            kind=art["kind"],
            path=art["path"],
            mime=art["mime"],
            bytes=art["bytes"],
            sha256=art["sha256"],
            description=_ARTIFACT_KIND_LABELS.get(art["kind"], art["kind"]),
        )
        for art in conn.execute(_SQL_ATTACHMENTS, (resource_id,)).fetchall()
    )

    return ResourceDetails(
        resource=ResourceProfile(
            resource_id=row["resource_id"],
            platform=row["platform"],
            native_id=row["native_id"],
            part_id=row["part_id"],
            content_type=row["content_type"],
            title=title_override if title_override is not None else row["title"],
            source_title=row["title"],
            author=row["author"],
            # R03-T18：NULL 行按 content_type 推断（与 list_resources 同口径）
            save_intent=effective_save_intent(row["save_intent"], row["content_type"]),
            created_at=row["created_at"],
            title_override=title_override,
            read_status=(state["read_status"] if state is not None else "unread"),
            pinned=bool(state["pinned"]) if state is not None else False,
            removed_at=None if state is None else state["removed_at"],
        ),
        captures=captures,
        quality=quality,
        notes=notes,
        attachments=attachments,
    )


# ---------------------------------------------------------------------------
# read_outline
# ---------------------------------------------------------------------------


def read_outline(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str | None = None,
    *,
    library_root: Path | None = None,
) -> reader_nav.Outline:
    """capture 目录（契约 §4.2 read_capture_outline；目录不回正文）。

    capture_id 缺省走 :func:`select_capture`（需 ``library_root``）；
    直接返回 :class:`reader_nav.Outline`（sections 树 + flat_blocks_count，
    数据类不含块文本——序列化不会漏正文）。

    :raises LookupError: resource/capture 不存在或 capture 不属于该资源
    :raises ValueError: capture_id 缺省且未提供 library_root
    """
    cap = _resolve_capture(conn, resource_id, capture_id, library_root)
    return reader_nav.outline(conn, cap)


# ---------------------------------------------------------------------------
# read_documents
# ---------------------------------------------------------------------------


def read_documents(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str | None = None,
    *,
    cursor: str | None = None,
    limit: int = DEFAULT_READ_LIMIT,
    section: str | Sequence[str] | None = None,
    around_doc_id: str | None = None,
    before: int = 0,
    after: int = 0,
    library_root: Path | None = None,
) -> DocumentsPage:
    """正文块有界分页 / 邻接读取（契约 §4.2 read_capture_documents / §8）。

    :param cursor: 续页游标 = base64 JSON ``{v, scope_hash, start_doc_id}``
        （scope 绑定 resource+capture+section；坏值→BadCursorError、范围
        变化→ScopeMismatchError；解码为 reader_nav 的续读锚 start_doc_id）
    :param limit: 本页块数（1..50，默认 20；around 窗口模式不用 limit——
        窗口 ≤21 块天然在硬上限内，契约 §8 邻接预算独立于分页）
    :param section: 章节路径（JSON 数组串/单层名/序列；前缀匹配含子节——
        归一复用 reader_nav 私有归一器，三形态与引擎一致）
    :param around_doc_id: 邻接锚。配 before/after>0 = 邻接窗口模式：
        当前集合锚 → read_range 窗口（带 total/续读）；**历史集合锚 →
        adjacent 在其所属历史集合内导航**（块带 current=False+revision，
        契约 §4.4）。无 before/after 时等价于以该块为起点的锚定翻页
        （历史锚 → LookupError 指路邻接，不回退最新 capture）
    :param before: / :param after: 邻接块数（0..10/侧；around 必须配
        around_doc_id，且与 cursor/section 互斥）
    :raises LookupError: resource/capture/doc_id 不存在或跨资源引用
        （消息只含 id 前缀，脱敏）
    :raises ValueError: 入参越界 / 组合非法
    """
    reader_nav.validate_read_window(limit, before, after)
    around = before > 0 or after > 0
    if around and around_doc_id is None:
        msg = "before/after 邻接读取需要同时提供 around_doc_id 作锚"
        raise ValueError(msg)
    if around and cursor is not None:
        msg = "cursor 与 around 邻接读取不能同时提供（续页请只用 cursor）"
        raise ValueError(msg)
    if around and section is not None:
        msg = "section 过滤不能与 around 邻接读取同用（邻接窗口按锚所在集合展开）"
        raise ValueError(msg)
    if cursor is not None and around_doc_id is not None:
        msg = "cursor 与 around_doc_id 不能同时提供（两者都是读取起点）"
        raise ValueError(msg)

    cap = _resolve_capture(conn, resource_id, capture_id, library_root)
    section_path = _section_param_to_path(section) if section is not None else None
    scope_hash = _scope_hash(
        {
            "capture_id": cap,
            "resource_id": resource_id,
            "section": None if section_path is None else list(section_path),
        }
    )

    start_doc_id: str | None = None
    if cursor is not None:
        decoded = _decode_cursor(cursor)
        if decoded.get("scope_hash") != scope_hash:
            raise ScopeMismatchError
        raw_start = decoded.get("start_doc_id")
        if not isinstance(raw_start, str) or not raw_start:
            raise BadCursorError
        start_doc_id = raw_start

    if around:
        # 邻接窗口：先按主键解析锚（历史 doc_id 允许——契约 §4.4），
        # 再按 current 路由到 read_range 窗口或 adjacent 历史集合内导航
        anchor = around_doc_id
        assert anchor is not None  # 上方组合校验已保证（around 必配 around_doc_id）
        resolved = resolve_doc(conn, anchor)
        if resolved is None:
            msg = f"doc_id 不存在: {_id_prefix(anchor)}"
            raise LookupError(msg)
        if resolved.capture_id != cap:
            msg = (
                f"doc_id {_id_prefix(anchor)} 属于其他 capture"
                f"（{_id_prefix(resolved.capture_id)}，非 {cap} 的读取范围）"
            )
            raise LookupError(msg)
        if resolved.current:
            page = reader_nav.read_range(
                conn, cap, start_doc_id=anchor, limit=limit, before=before, after=after
            )
            return DocumentsPage(
                resource_id=resource_id,
                capture_id=cap,
                blocks=page.blocks,
                total=page.total,
                has_more=page.has_more,
                next_cursor=(
                    _encode_cursor(
                        {
                            "v": _CURSOR_VERSION,
                            "scope_hash": scope_hash,
                            "start_doc_id": page.next_start_doc_id,
                        }
                    )
                    if page.next_start_doc_id is not None
                    else None
                ),
                anchor_doc_id=anchor,
                current=True,
                revision=page.blocks[0].revision if page.blocks else None,
            )
        window = reader_nav.adjacent(conn, anchor, before=before, after=after)
        return DocumentsPage(
            resource_id=resource_id,
            capture_id=cap,
            blocks=window.blocks,
            total=None,
            has_more=None,
            next_cursor=None,
            anchor_doc_id=window.anchor_doc_id,
            anchor_index=window.anchor_index,
            current=window.current,
            revision=window.revision,
            version_note=window.version_note,
        )

    page = reader_nav.read_range(
        conn,
        cap,
        start_doc_id=start_doc_id if start_doc_id is not None else around_doc_id,
        section=section_path,
        limit=limit,
    )
    return DocumentsPage(
        resource_id=resource_id,
        capture_id=cap,
        blocks=page.blocks,
        total=page.total,
        has_more=page.has_more,
        next_cursor=(
            _encode_cursor(
                {
                    "v": _CURSOR_VERSION,
                    "scope_hash": scope_hash,
                    "start_doc_id": page.next_start_doc_id,
                }
            )
            if page.next_start_doc_id is not None
            else None
        ),
    )


# ---------------------------------------------------------------------------
# hit_kind：search_library hit 的 kind 补齐（契约 §4.1）
# ---------------------------------------------------------------------------

_SQL_DOC_KIND = "SELECT kind FROM documents WHERE doc_id=?"


def hit_kind(conn: sqlite3.Connection, hit: object) -> str:
    """检索命中 → 内容块 kind（契约 §4.1：hit 增加 kind；供主控在
    server.py 的 search_library 序列化处调用）。

    - 正文命中（``hit.doc_id`` 非空）：查 ``documents.kind``；旧行 NULL
      → ``'paragraph'``（契约 §2.1 legacy 口径）；
    - 资源级元数据族命中（``doc_id is None``：标题/作者/日期/笔记/标签/
      个人命名——origin='source'/'user_note'/'user_title' 的资源级通道）
      统一返回 ``'metadata'``（无块可指，如实标注而非编造）。

    形态契约（显式断言，审查低-2）：只接受**属性形态** hit（SearchHit/
    KeywordHit/HybridHit/SimpleNamespace 等 ``.doc_id`` 属性对象）；dict
    形态（``{"doc_id": ...}``）会被 getattr 静默归入 'metadata'——错分
    比报错更糟，故 Mapping 一律 ValueError（调用方先转换，脱敏固定文案）。

    :raises LookupError: doc_id 命中但行已被后续重写删除（消息脱敏；
        调用方可跳过该 hit 的 kind 字段或整页如实报错）
    :raises ValueError: hit 是 Mapping（dict 形态）——显式拒绝，不静默错分
    """
    if isinstance(hit, Mapping):
        msg = "hit_kind 只接受属性形态 hit（.doc_id）；dict 形态请由调用方先转换"
        raise ValueError(msg)
    doc_id = getattr(hit, "doc_id", None)
    if doc_id is None:
        return "metadata"
    row = conn.execute(_SQL_DOC_KIND, (doc_id,)).fetchone()
    if row is None:
        msg = f"hit 的 doc_id 已不存在（可能被重写删除）: {_id_prefix(doc_id)}"
        raise LookupError(msg)
    return row["kind"] or "paragraph"
