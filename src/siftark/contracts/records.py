"""跨模块数据类与历史记录字段的读取契约（§1/§4）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

BROWSER_PAGE = "browser_visible_text"
BROWSER_POST = "browser_visible_post"
BROWSER_SELECTION = "browser_selection"
X_TEXT_ONLY = "x_embed_text_only"
X_TEXT_NOTICE = "只收录 X 公开展示的文字。引用帖、评论和媒体请打开原帖查看。"


def capture_missing_labels(raw: str | None) -> list[str]:
    """读取展示用 captures.missing，保留历史数组中各元素的文本表示。"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def document_metadata(raw: str | None) -> dict:
    """读取 documents.meta，缺值、损坏或非对象的旧记录返回空字典。"""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@dataclass(frozen=True)
class ContentBlock:
    """结构化正文块（契约 §1.1/§2.1/§2.2）——提取（T04）→ 索引/摘要（T07/T10）
    → 阅读（T11）的统一载荷；落库时映射到 documents 行（含 kind/origin/
    section/anchor/meta），未落库前在内存传递。

    text 永远是完整可读文本（表格行=该行文本；代码含换行）；meta 键随
    kind：table_row→headers、code_block→language、时间码块→
    timecode_precision/truncated_chars。budgets 见契约 §8。
    """

    text: str
    kind: str  # BlockKind 值（封闭集，见 enums）
    origin: str = "source"  # ContentOrigin 值
    section: tuple[str, ...] = ()  # 章节路径（外→内）
    anchor: str | None = None
    ord: int = 0  # capture 内逻辑顺序（0 基，空块不占位——R02 语义）
    start_ms: int | None = None
    end_ms: int | None = None
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedDoc:
    """历史 doc_id 解析结果（契约 §4.4）。

    ``current``：该 doc 所属派生集合是否仍是当前集合（NULL 视作 capture
    首次写入集合）。历史引用可读但须注明版本，禁止回退到最新 capture。
    """

    doc_id: str
    capture_id: str
    resource_id: str
    text: str
    ord: int | None
    kind: str | None
    origin: str | None
    section: str | None
    anchor: str | None
    meta: str | None
    start_ms: int | None
    end_ms: int | None
    current: bool
    derivation_id: str | None
    revision: int | None


@dataclass(frozen=True)
class DerivationSetInfo:
    """derived_sets 一行的只读形态。"""

    derivation_id: str
    capture_id: str
    kind: str
    revision: int
    is_current: bool
    basis: str | None
    created_at: str


@dataclass(frozen=True)
class QualityReport:
    """capture_quality 一行的只读形态（契约 §1.3；JSON 字段原样字符串）。"""

    capture_id: str
    fetch: str
    extract: str
    index_status: str
    summary_status: str
    sections_found: str | None
    missing_detail: str
    method: str | None
    checked_at: str
    confidence: str


@dataclass(frozen=True)
class ApprovalRecord:
    """approval_requests 一行的只读形态（scopes 为 JSON 原文）。"""

    request_id: str
    resource_id: str
    scopes: str
    requested_by: str
    status: str
    created_at: str
    decided_at: str | None
    decided_by: str | None
    note: str | None
    capture_id: str | None = None
