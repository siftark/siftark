"""R03 公共契约 DTO 与封闭集（T01 冻结，T02 落地）。

契约正文：``docs/superpowers/specs/2026-10-06-url-knowledge-agent-contracts.md``。
本包只放跨模块共享的枚举与数据类，不放 SQL、不放业务逻辑；封闭集在此
单点定义，任何模块不得私造枚举值。写入侧（迁移/服务）负责校验取值。
"""

from siftark.contracts.enums import (
    ApprovalActor,
    ApprovalStatus,
    BlockKind,
    ContentOrigin,
    DerivationKind,
    NoteAuthor,
    NoteStatus,
    QualityOutcome,
    QualityStageStatus,
    RelationType,
    RequestedBy,
    SaveIntent,
    effective_content_origin,
    effective_save_intent,
)
from siftark.contracts.records import (
    ApprovalRecord,
    ContentBlock,
    DerivationSetInfo,
    QualityReport,
    ResolvedDoc,
)

__all__ = [
    "ApprovalActor",
    "ApprovalRecord",
    "ApprovalStatus",
    "BlockKind",
    "ContentBlock",
    "ContentOrigin",
    "DerivationKind",
    "DerivationSetInfo",
    "NoteAuthor",
    "NoteStatus",
    "QualityOutcome",
    "QualityReport",
    "QualityStageStatus",
    "RelationType",
    "RequestedBy",
    "ResolvedDoc",
    "SaveIntent",
    "effective_content_origin",
    "effective_save_intent",
]
