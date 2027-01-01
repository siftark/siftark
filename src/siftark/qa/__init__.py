"""引用式问答（任务卡 P3-5）：检索 → 证据收集 → 回答生成 → 轻量引用校验。

- :class:`EvidenceSpan` / :class:`AskOutcome`：证据与结果结构
- :func:`ask_library`：管道主入口（零联网；llm 为 None 时返回结构化证据包）
"""

from siftark.qa.answer import (
    ASK_PROMPT_VERSION,
    ASK_SYSTEM_PROMPT,
    MAX_SPAN_CHARS,
    MAX_SPANS_PER_RESOURCE,
    AskOutcome,
    EvidenceSpan,
    ask_library,
    ask_user_prompt,
    position_label,
)

__all__ = [
    "ASK_PROMPT_VERSION",
    "ASK_SYSTEM_PROMPT",
    "MAX_SPAN_CHARS",
    "MAX_SPANS_PER_RESOURCE",
    "AskOutcome",
    "EvidenceSpan",
    "ask_library",
    "ask_user_prompt",
    "position_label",
]
