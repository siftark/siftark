"""任务状态机（执行计划 §3.5，逐字采用）与脱敏错误类别表。

状态机主线：
``queued → probing → metadata_saved → content_saved →
(awaiting_deep_read | processing) → completed``

旁路：``needs_login`` / ``needs_client`` / ``needs_file`` / ``partial`` /
``retryable_failure`` / ``unavailable`` / ``cancelled``。

``ALLOWED_TRANSITIONS`` 是唯一权威白名单：JobQueue.transition()/recover()/
retry()/cancel() 都经 :func:`transition` 校验，非法转移 raise
:class:`IllegalTransition`，绝不静默吞掉或猜测意图。

恢复专用回退边：``probing → queued``、``processing → content_saved`` 不在
正常执行路径上，仅供 recover() 断点回退使用（中断重启后从最近已完成阶段
恢复，对应 §3.5「中断重启后从最近已完成阶段恢复」）。
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType


class JobState(StrEnum):
    """§3.5 状态机的全部状态名（StrEnum：值与 jobs.state 列直接互通）。"""

    QUEUED = "queued"
    PROBING = "probing"
    METADATA_SAVED = "metadata_saved"
    CONTENT_SAVED = "content_saved"
    AWAITING_DEEP_READ = "awaiting_deep_read"
    PROCESSING = "processing"
    COMPLETED = "completed"
    NEEDS_LOGIN = "needs_login"
    NEEDS_CLIENT = "needs_client"
    NEEDS_FILE = "needs_file"
    PARTIAL = "partial"
    RETRYABLE_FAILURE = "retryable_failure"
    UNAVAILABLE = "unavailable"
    CANCELLED = "cancelled"


class IllegalTransition(Exception):
    """非法状态转移：目标不在 ALLOWED_TRANSITIONS[current] 白名单内。"""


def _frozenset_str(*states: JobState) -> frozenset[JobState]:
    return frozenset(states)


# 旁路出口集合（needs_* / partial / retryable_failure 可修复后重入队列）
_REENTER_QUEUE: frozenset[JobState] = _frozenset_str(
    JobState.QUEUED, JobState.CANCELLED, JobState.UNAVAILABLE
)

_TABLE: dict[JobState, frozenset[JobState]] = {
    JobState.QUEUED: _frozenset_str(
        JobState.PROBING,
        JobState.NEEDS_LOGIN,
        JobState.NEEDS_CLIENT,
        JobState.NEEDS_FILE,
        JobState.UNAVAILABLE,
        JobState.RETRYABLE_FAILURE,
        JobState.CANCELLED,
    ),
    JobState.PROBING: _frozenset_str(
        JobState.METADATA_SAVED,
        JobState.NEEDS_LOGIN,
        JobState.NEEDS_CLIENT,
        JobState.NEEDS_FILE,
        JobState.UNAVAILABLE,
        JobState.RETRYABLE_FAILURE,
        JobState.CANCELLED,
        # 恢复专用回退边：中断重启后重探测
        JobState.QUEUED,
    ),
    JobState.METADATA_SAVED: _frozenset_str(
        JobState.CONTENT_SAVED,
        # 无字幕视频且未授权：直落 awaiting_deep_read（铁律 1）
        JobState.AWAITING_DEEP_READ,
        # 纯元数据收藏（文件资源只登记等）以 partial 收尾，不冒充 completed
        JobState.PARTIAL,
        # 已授权深读：直接进处理（内容已在 metadata 阶段落盘的路线）
        JobState.PROCESSING,
        JobState.UNAVAILABLE,
        JobState.RETRYABLE_FAILURE,
        JobState.CANCELLED,
    ),
    JobState.CONTENT_SAVED: _frozenset_str(
        JobState.PROCESSING,
        JobState.AWAITING_DEEP_READ,
        JobState.PARTIAL,
        JobState.UNAVAILABLE,
        JobState.RETRYABLE_FAILURE,
        JobState.CANCELLED,
        JobState.COMPLETED,
    ),
    JobState.PROCESSING: _frozenset_str(
        JobState.COMPLETED,
        JobState.PARTIAL,
        JobState.RETRYABLE_FAILURE,
        JobState.UNAVAILABLE,
        JobState.CANCELLED,
        # 恢复专用回退边：派生步骤重跑（重下载由 capture 幂等挡）
        JobState.CONTENT_SAVED,
    ),
    JobState.AWAITING_DEEP_READ: _frozenset_str(
        # 用户明示授权（approve_deep_read）后进 processing
        JobState.PROCESSING,
        JobState.CANCELLED,
        JobState.UNAVAILABLE,
    ),
    JobState.NEEDS_LOGIN: _REENTER_QUEUE,
    JobState.NEEDS_CLIENT: _REENTER_QUEUE,
    JobState.NEEDS_FILE: _REENTER_QUEUE,
    JobState.PARTIAL: _REENTER_QUEUE,
    JobState.RETRYABLE_FAILURE: _REENTER_QUEUE,
    # 终态不可转出。cancelled 特例：重提由 submit 幂等逻辑建新 job，
    # 不复活旧 job，因此不走转移。
    JobState.COMPLETED: frozenset(),
    JobState.UNAVAILABLE: frozenset(),
    JobState.CANCELLED: frozenset(),
}

#: 合法转移白名单（唯一权威）。恢复专用回退边见模块 docstring。
ALLOWED_TRANSITIONS: Mapping[JobState, frozenset[JobState]] = MappingProxyType(_TABLE)

#: 仅限本地 index 任务的补偿回退（输入变化或正常停机时不消耗 retries）
INDEX_COMPENSATING_TRANSITIONS: Mapping[JobState, frozenset[JobState]] = MappingProxyType(
    {JobState.PROCESSING: frozenset({JobState.QUEUED})}
)

#: 终态（不可转出）
TERMINAL_STATES: frozenset[JobState] = _frozenset_str(
    JobState.COMPLETED, JobState.UNAVAILABLE, JobState.CANCELLED
)

#: 失败旁路态：转入时 error_category 必填（脱敏类别，见 ERROR_CATEGORIES）
FAILURE_STATES: frozenset[JobState] = _frozenset_str(
    JobState.NEEDS_LOGIN,
    JobState.NEEDS_CLIENT,
    JobState.NEEDS_FILE,
    JobState.PARTIAL,
    JobState.RETRYABLE_FAILURE,
    JobState.UNAVAILABLE,
)

#: 已知脱敏错误类别（§3.5「last_error 只写脱敏后的错误类别」）。
#: 'duplicate' 借道该列标记幂等重复提交（DDL 冻结不加列）；
#: 'policy_refused' 为 NetworkGuard 政策拒绝专用类别（P1-T7 修复期扩充，
#: 见 .superpowers/sdd/task-P1-T7-report.md）；
#: 'asr_failed' 与 'needs_file' 为 P2-A3 扩充（见
#: .superpowers/sdd/task-P2-A3-report.md）：前者是深读转写全失败类别；
#: 后者是 NEEDS_FILE 状态的镜像类别——deep_read 首次实际落 needs_file
#: 旁路态，FAILURE_STATES 强制 last_error 必填而封闭集缺该镜像。
#: 'vision_failed' 为 R02-S02 扩充（asr_failed 先例）：授权视觉抽帧的
#: OCR 全失败类别（provider 调用全部落空，区别于工具链 internal_error）。
ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "auth_expired",
        "rate_limited",
        "cdn_refused",
        "needs_login",
        "needs_client",
        "needs_file",
        "network_error",
        "decode_error",
        "duplicate",
        "captcha_detected",
        "template_changed",
        "upstream_gone",
        "schema_mismatch",
        "policy_refused",
        "asr_failed",
        "vision_failed",
        "ytdlp_missing",
        "internal_error",
        # R11: persist fixed summary causes instead of erasing them on restart.
        "budget_exceeded", "tool_budget", "evidence_unverified", "output_truncated",
        "input_limit", "input_budget", "context_limit", "timeout", "upstream_error",
        "key_missing", "key_invalid", "cloud_not_allowed", "model_unavailable",
        "model_forbidden", "model_refused", "citation_failed",
    }
)


RUNNING_STATES: frozenset[JobState] = frozenset(
    {
        JobState.QUEUED,
        JobState.PROBING,
        JobState.METADATA_SAVED,
        JobState.CONTENT_SAVED,
        JobState.PROCESSING,
    }
)

def is_duplicate_marker(state: JobState | str, last_error: str | None) -> bool:
    """Whether a stored job is a completed receipt for a repeated submission."""
    return state == JobState.COMPLETED and last_error == "duplicate"


def coerce_state(value: JobState | str) -> JobState:
    """把 str（jobs.state 列值）或 JobState 统一成 JobState；未知值 raise。"""
    if isinstance(value, JobState):
        return value
    try:
        return JobState(value)
    except ValueError as exc:
        raise ValueError(f"unknown job state {value!r}") from exc


def validate_error_category(category: str) -> str:
    """校验错误类别在 ERROR_CATEGORIES 内；未知类别 raise（宁拒不猜）。

    拒绝信息不回显原文（只给长度与前几个字符的指纹），防止上游把原始
    响应体塞进异常消息造成二次泄漏。
    """
    if category not in ERROR_CATEGORIES:
        fingerprint = category[:12].replace("\n", " ")
        msg = (
            f"unknown error category (len={len(category)}, prefix={fingerprint!r}); "
            "last_error 只允许 ERROR_CATEGORIES 内的脱敏类别"
        )
        raise ValueError(msg)
    return category


def transition(current: JobState | str, to_state: JobState | str) -> JobState:
    """校验 current → to_state 合法；合法返回 to_state，非法 raise IllegalTransition。"""
    src = coerce_state(current)
    dst = coerce_state(to_state)
    if dst not in ALLOWED_TRANSITIONS[src]:
        raise IllegalTransition(f"illegal transition: {src.value} -> {dst.value}")
    return dst
