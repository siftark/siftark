"""任务队列 + 状态机（任务卡 P1-T5）：SQLite 支撑的幂等提交、断点恢复、取消。

消费方：P1-T7/P2 抓取适配器经 JobQueue 推进状态；P1-T9 CLI/MCP 的
capture_url / get_capture_status / approve_deep_read 以此为底层。
状态机白名单与脱敏错误类别见 states；ULID 生成见 ulid。
"""

from siftark.jobs.queue import (
    JobNotFound,
    JobQueue,
    JobRow,
    SubmitResult,
)
from siftark.jobs.states import (
    ALLOWED_TRANSITIONS,
    ERROR_CATEGORIES,
    FAILURE_STATES,
    TERMINAL_STATES,
    IllegalTransition,
    JobState,
    coerce_state,
    transition,
    validate_error_category,
)
from siftark.jobs.ulid import new_ulid

__all__ = [
    "ALLOWED_TRANSITIONS",
    "ERROR_CATEGORIES",
    "FAILURE_STATES",
    "TERMINAL_STATES",
    "IllegalTransition",
    "JobNotFound",
    "JobQueue",
    "JobRow",
    "JobState",
    "SubmitResult",
    "coerce_state",
    "new_ulid",
    "transition",
    "validate_error_category",
]
