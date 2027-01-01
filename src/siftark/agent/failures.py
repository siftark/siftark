"""Fixed public reasons and next steps; never render an exception's body."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Failure:
    category: str
    label: str
    detail: str
    next_action: str = "可以重试上一个问题，或继续提问。"
    target: str = ""
    retryable: bool = True


_FAILURES = {
    item.category: item for item in (
        Failure("agent_failed", "这次回答未完成，问题已保留。",
                "处理发生了未能识别的错误。可以重试，前面的对话与问题已保留。"),
        Failure("output_truncated", "AI 未完整返回结果，回答已停止。",
                "这次生成或原文核对没有完成。问题已保留；可在 AI 设置中提高对应输出额度。",
                target="settings"),
        Failure("decode_error", "AI 返回的内容无法读取，回答已停止。",
                "没有保存不完整的答案。问题已保留，可以重试。"),
        Failure("evidence_unverified", "回答中有内容无法由原文支持，已停止发布。",
                "原文仍可阅读。可以重试，或针对其中一个具体方法继续提问。",
                target="source"),
        Failure("timeout", "等待 AI 回复超时，回答已停止。",
                "问题已保留。可稍后重试，或在 AI 设置中检查连接与单次等待时间。",
                target="settings"),
        Failure("upstream_error", "AI 服务暂时没有正常回复。",
                "问题已保留，请稍后重试。"),
        Failure("model_unavailable", "当前 AI 模型暂时不可用。",
                "请稍后重试；若持续失败，请检查 AI 设置中的模型与连接。",
                target="settings"),
        Failure("model_refused", "AI 服务没有接受这次提问。",
                "问题已保留。可以换一种表述后继续提问。",
                "调整问题后继续提问。", retryable=False),
        Failure("context_limit", "这段对话过长，需要新建对话。",
                "前面的对话已保留，新对话会继续使用当前资料范围。",
                "点击新建对话，再发送这个问题。", "new_chat", False),
        Failure("input_limit", "本次输入超过设置容量，回答已停止。",
                "问题已保留。请在 AI 设置中检查上下文窗口与最大输入，或选择更小的资料范围。",
                "调整输入额度或资料范围后继续提问。", "settings", False),
        Failure("input_budget", "当前资料超过一轮可阅读的范围。",
                "请选择一份收藏或更小的专题，再继续提问。",
                "选择资料后新建对话。", "resources", False),
        Failure("budget_exceeded", "这轮处理已达到上限，回答已停止。",
                "问题已保留。可以只问一个要点，或在 AI 设置中调整本轮处理上限。",
                target="settings"),
        Failure("tool_budget", "这轮资料查找已达到上限，回答已停止。",
                "问题已保留。请在 AI 设置中检查工具步骤上限，也可以选择一份收藏再问具体问题。",
                target="settings"),
        Failure("scope_unavailable", "当前范围没有可用资料。",
                "请重新选择收藏或专题；尚未获取的正文可以先在整理进度中处理。",
                "重新选择资料后提问。", "resources", False),
        Failure("unsupported_input", "当前内容暂时无法用于这次回答。",
                "可以新建对话后重新提问，或选择另一份已有正文的收藏。",
                "新建对话后继续。", "new_chat", False),
        Failure("key_missing", "还没有配置 AI 连接。",
                "请在 AI 设置中配置连接，再回来发送这个问题。",
                "打开 AI 设置完成连接。", "settings", False),
        Failure("key_invalid", "AI 连接的凭证没有通过验证。",
                "请在 AI 设置中更新凭证，再回来发送这个问题。",
                "打开 AI 设置检查连接。", "settings", False),
        Failure("cloud_not_allowed", "AI 处理已关闭。",
                "请在 AI 设置中允许处理收藏文本，再继续提问。",
                "打开 AI 设置允许处理文本。", "settings", False),
        Failure("model_forbidden", "当前模型不符合 AI 设置要求。",
                "请检查模型 ID、工具支持和思考档位，再继续提问。",
                "打开 AI 设置检查模型。", "settings", False),
        Failure("endpoint_forbidden", "当前 AI 连接地址不可用。",
                "请在 AI 设置中检查服务地址，再继续提问。",
                "打开 AI 设置检查连接地址。", "settings", False),
        Failure("cancelled", "已停止这次回答。", "前面的对话与问题已保留。",
                "重新提问"),
        Failure("interrupted", "上次回答因软件退出而中断。",
                "问题已保留，需要你主动重试才会继续。", "重新提问"),
    )
}
_ALIASES = {
    "cloud_not_approved": "cloud_not_allowed",
    "cloud_processing_denied": "cloud_not_allowed",
    "policy_refused": "cloud_not_allowed",
    "provider_not_configured": "key_missing",
}


def failure(category: object) -> Failure:
    if not isinstance(category, str):
        return _FAILURES["agent_failed"]
    return _FAILURES.get(_ALIASES.get(category, category), _FAILURES["agent_failed"])


def summary_failure_guide(category: object) -> str | None:
    """A summary has no chat history or question to retry."""
    reason = failure(category)
    if reason.category in {"context_limit", "input_limit", "input_budget"}:
        return (
            "正文与提示内容超出本次输入额度。请在 AI 设置中检查上下文窗口与最大输入，"
            "或选择较小的资料范围后重新整理。"
        )
    guides = {
        "output_truncated": "AI 总结或原文核对没有完成。可在 AI 设置中提高对应输出额度，"
                            "再重新整理。",
        "budget_exceeded": "本轮整理达到处理上限。可在 AI 设置中检查请求次数与累计用量额度，"
                           "或选择较小的资料范围后重新整理。",
        "tool_budget": "本轮资料读取步骤达到上限。可在 AI 设置中调整工具步骤上限，"
                       "或选择较小的资料范围后重新整理。",
        "evidence_unverified": "总结中有内容无法由原文支持，未发布新摘要。"
                               "可先阅读原文，或重新整理。",
    }
    if reason.category in guides:
        return guides[reason.category]
    if reason.category == "agent_failed":
        return None
    action = (reason.next_action if reason.target == "settings" else "可稍后重新整理。")
    return reason.label.replace("回答", "整理") + action
