"""服务编排层（任务卡 P1-T9）：CLI 与 MCP server 共用的业务核心。

- :func:`init_library`：库根骨架初始化（幂等，不触碰既有内容）
- :class:`ClipService`：§6 五工具契约的服务侧实现
    （capture_url / get_status / approve / search / read_span）
- :func:`text_report`：任务状态文本汇总（CLI report 子命令）

D7 纪律：服务工具默认只返回状态 / 资源 ID / 指定 span，不主动回吐整篇正文。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from siftark.jobs.guidance import next_action_text
    from siftark.search.keyword import MAX_HITS_PER_RESOURCE, MAX_TOTAL_HITS, SNIPPET_MAX_CHARS
    from siftark.service.backup import (
        BackupResult,
        BackupWindowTimeout,
        RestoreCheck,
        WriteCoordinator,
        create_backup,
        restore_backup,
        restore_check,
        snapshot_library,
    )
    from siftark.service.config import (
        CLIP_LIBRARY_ROOT_ENV,
        DEFAULT_LIBRARY_ROOT,
        SIFTARK_LIBRARY_ROOT_ENV,
        LibraryConfig,
        default_config,
    )
    from siftark.service.library import DIR_SKELETON, InitReport, init_library
    from siftark.service.orchestrator import APPROVE_SCOPES, ClipService, summarize_next_action
    from siftark.service.report import text_report
    from siftark.service.results import (
        ApproveResult,
        CaptureUrlResult,
        ImportFileError,
        SearchHit,
        SearchOutcome,
        SpanResult,
        StatusResult,
        SummarizeResult,
        UnknownJob,
        UnknownResource,
    )

_EXPORTS: dict[str, str] = {
    "next_action_text": "siftark.jobs.guidance",
    "MAX_HITS_PER_RESOURCE": "siftark.search.keyword",
    "MAX_TOTAL_HITS": "siftark.search.keyword",
    "SNIPPET_MAX_CHARS": "siftark.search.keyword",
    "BackupResult": "siftark.service.backup",
    "BackupWindowTimeout": "siftark.service.backup",
    "RestoreCheck": "siftark.service.backup",
    "WriteCoordinator": "siftark.service.backup",
    "create_backup": "siftark.service.backup",
    "restore_backup": "siftark.service.backup",
    "restore_check": "siftark.service.backup",
    "snapshot_library": "siftark.service.backup",
    "CLIP_LIBRARY_ROOT_ENV": "siftark.service.config",
    "DEFAULT_LIBRARY_ROOT": "siftark.service.config",
    "SIFTARK_LIBRARY_ROOT_ENV": "siftark.service.config",
    "LibraryConfig": "siftark.service.config",
    "default_config": "siftark.service.config",
    "DIR_SKELETON": "siftark.service.library",
    "InitReport": "siftark.service.library",
    "init_library": "siftark.service.library",
    "APPROVE_SCOPES": "siftark.service.orchestrator",
    "ClipService": "siftark.service.orchestrator",
    "summarize_next_action": "siftark.service.orchestrator",
    "text_report": "siftark.service.report",
    "ApproveResult": "siftark.service.results",
    "CaptureUrlResult": "siftark.service.results",
    "ImportFileError": "siftark.service.results",
    "SearchHit": "siftark.service.results",
    "SearchOutcome": "siftark.service.results",
    "SpanResult": "siftark.service.results",
    "StatusResult": "siftark.service.results",
    "SummarizeResult": "siftark.service.results",
    "UnknownJob": "siftark.service.results",
    "UnknownResource": "siftark.service.results",
}

__all__ = [
    "APPROVE_SCOPES",
    "CLIP_LIBRARY_ROOT_ENV",
    "DEFAULT_LIBRARY_ROOT",
    "DIR_SKELETON",
    "SIFTARK_LIBRARY_ROOT_ENV",
    "BackupResult",
    "BackupWindowTimeout",
    "ImportFileError",
    "InitReport",
    "LibraryConfig",
    "MAX_HITS_PER_RESOURCE",
    "MAX_TOTAL_HITS",
    "RestoreCheck",
    "SNIPPET_MAX_CHARS",
    "WriteCoordinator",
    "ApproveResult",
    "CaptureUrlResult",
    "ClipService",
    "SearchHit",
    "SearchOutcome",
    "SpanResult",
    "StatusResult",
    "SummarizeResult",
    "UnknownJob",
    "UnknownResource",
    "create_backup",
    "default_config",
    "init_library",
    "next_action_text",
    "restore_backup",
    "restore_check",
    "snapshot_library",
    "summarize_next_action",
    "text_report",
]


def __getattr__(name: str):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(module_name), name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
