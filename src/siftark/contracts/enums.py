"""封闭集枚举（契约 §2；写入侧用 ``value_of`` 校验，拒绝封闭集外值）。"""

from __future__ import annotations

from enum import StrEnum


class _ClosedEnum(StrEnum):
    """封闭集基类：提供严格取值校验（未知值 ValueError，不静默收编）。"""

    @classmethod
    def value_of(cls, raw: str) -> _ClosedEnum:
        try:
            return cls(raw)
        except ValueError as exc:
            allowed = "|".join(m.value for m in cls)
            raise ValueError(f"{raw!r} 不在封闭集 {cls.__name__}（{allowed}）") from exc


class BlockKind(_ClosedEnum):
    """documents.kind（契约 §2.1）；旧行 NULL 统一按 paragraph 处理。"""

    HEADING = "heading"
    PARAGRAPH = "paragraph"
    LIST_ITEM = "list_item"
    TABLE_ROW = "table_row"
    CODE_BLOCK = "code_block"
    QUOTE = "quote"
    TIMELINE_EVENT = "timeline_event"


class ContentOrigin(_ClosedEnum):
    """documents.origin（契约 §2.2）；旧行 NULL 统一按 source 处理。"""

    SOURCE = "source"
    AI_SUBTITLE = "ai_subtitle"
    MANUAL_SUBTITLE = "manual_subtitle"
    ASR = "asr"
    OCR = "ocr"
    USER_NOTE = "user_note"
    USER_TITLE = "user_title"
    AGENT_SUGGESTION = "agent_suggestion"


def effective_content_origin(stored: str | None) -> str:
    """读取 documents.origin：NULL 和空值沿用 source，非空历史值原样保留。"""
    return stored or ContentOrigin.SOURCE.value


NON_SOURCE_ORIGINS = frozenset(
    (
        ContentOrigin.USER_NOTE.value,
        ContentOrigin.USER_TITLE.value,
        ContentOrigin.AGENT_SUGGESTION.value,
    )
)


class DerivationKind(_ClosedEnum):
    """derived_sets.kind（契约 §1.2）。"""

    EXTRACTION = "extraction"
    INDEX = "index"
    SUMMARY = "summary"


class SaveIntent(_ClosedEnum):
    """resources.save_intent（契约 §2.3）。"""

    SITE_ENTRY = "site_entry"
    PAGE = "page"
    REPORT = "report"
    FILE_REGISTER = "file_register"


def effective_save_intent(stored: str | None, content_type: str | None) -> str:
    """存量 NULL 行的读取侧推断（契约 §2.3 默认推断；只读不回写）。

    显式存储值原样返回（用户选择为准）；NULL 按 content_type 推断：
    ``site``→site_entry、``file``→file_register、其余→page。
    ``report`` 无法从类型推断——只可能是用户显式选择，存量行不可能
    推断出该值。v5 迁移不回填（T02 纪律），本函数是全部读路径的
    统一出口（webui/MCP/read_api）。
    """
    if stored is not None:
        return stored
    if content_type == "site":
        return SaveIntent.SITE_ENTRY.value
    if content_type == "file":
        return SaveIntent.FILE_REGISTER.value
    return SaveIntent.PAGE.value


class NoteAuthor(_ClosedEnum):
    """user_notes.author（契约 §1.4）。"""

    USER = "user"
    AGENT = "agent"


class NoteStatus(_ClosedEnum):
    """user_notes.status（契约 §1.4）；agent 建议确认流。"""

    ACTIVE = "active"
    PENDING = "pending"
    REJECTED = "rejected"


class RelationType(_ClosedEnum):
    """relations.type 用户确认值（契约 §1.4）；既有 part_of/embeds 为历史值，
    不在本封闭集（读侧两者并容，写侧新值仅限本集）。"""

    RELATED = "related"
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    SUPPLEMENTS = "supplements"


class QualityOutcome(_ClosedEnum):
    """capture_quality.fetch/extract 取值（契约 §1.3）。"""

    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"
    UNKNOWN = "unknown"


class QualityStageStatus(_ClosedEnum):
    """capture_quality.index_status/summary_status 取值（契约 §1.3）。"""

    PENDING = "pending"
    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"
    UNKNOWN = "unknown"


class ApprovalStatus(_ClosedEnum):
    """approval_requests.status（契约 §1.5）。"""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    REVOKED = "revoked"


class RequestedBy(_ClosedEnum):
    """approval_requests.requested_by（契约 §1.5）。"""

    MCP = "mcp"
    CLI = "cli"
    UI = "ui"


#: 历史兼容别名：审批「请求发起方」在契约正文中称 requested_by=ApprovalActor
ApprovalActor = RequestedBy
