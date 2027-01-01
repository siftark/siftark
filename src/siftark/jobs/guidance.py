"""User-facing next actions for persisted capture job states."""

from siftark.jobs.states import RUNNING_STATES, JobState, is_duplicate_marker

DUPLICATE_NOTE = "重复提交标记（真实进度见同资源活跃 job）"


def next_action_text(
    state: JobState | str,
    last_error_category: str | None = None,
    *,
    platform_hint: str | None = None,
) -> str:
    """状态 → 「下一步需要用户做什么」中文文案（CLI 与 MCP 共用）。

    :param state: 任务状态（JobState 或其字符串值）
    :param last_error_category: 脱敏错误类别（来自 jobs.last_error）
    :param platform_hint: needs_client 时的平台说明（Phase 1 适配器未就绪场景）
    """
    s = state if isinstance(state, JobState) else JobState(state)
    category = last_error_category if last_error_category != "duplicate" else None
    if s in RUNNING_STATES:
        return "处理中"
    if s is JobState.COMPLETED:
        return "已入库，可 search/read"
    if s is JobState.NEEDS_LOGIN:
        return "需要登录态：该内容在登录墙后，等待用户用 ego-browser 路线或提供授权"
    if s is JobState.NEEDS_CLIENT:
        text = "需要客户端/渲染环境（或该平台适配器未就绪）"
        if platform_hint:
            text += f"：{platform_hint}适配器 Phase 2 交付，资源已登记"
        return text
    if s is JobState.NEEDS_FILE:
        return "需要用户提供文件（文件导入路线）"
    if s is JobState.AWAITING_DEEP_READ:
        return "无字幕视频等待深读授权（approve_deep_read）"
    if s is JobState.RETRYABLE_FAILURE:
        return f"自动重试已排队或需人工检查：{category or '未知类别'}"
    if s is JobState.PARTIAL:
        return f"部分取得：{category or '未知类别'}"
    if s is JobState.UNAVAILABLE:
        if category == "ytdlp_missing":
            return "未找到 yt-dlp 工具：请安装 yt-dlp（如 brew install yt-dlp）或检查运行环境后重试"
        return f"当前不可取得：{category or '未知类别'}"
    if s is JobState.CANCELLED:
        return "已取消"
    msg = f"unknown job state {state!r}"
    raise ValueError(msg)


def report_job_guidance(state: str, last_error: str | None) -> tuple[str | None, str]:
    """返回报告使用的错误类别和行动提示，识别重复回执和未知的历史状态。"""
    if is_duplicate_marker(state, last_error):
        return None, DUPLICATE_NOTE
    category = last_error if last_error and last_error != "duplicate" else None
    try:
        return category, next_action_text(state, category)
    except ValueError:
        return category, "未知状态（jobs.state 数据异常，请检查）"
