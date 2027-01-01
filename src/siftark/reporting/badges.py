"""状态/覆盖度徽标映射（任务卡 P1-T11）：DB 枚举值 → 中文文案 + CSS 色类。

色类只有五种（与 html.py 内嵌样式一一对应）：
``gray``（灰）/ ``blue``（蓝，进行中）/ ``green``（绿，完成或较高覆盖度）/
``amber``（橙，可修复旁路 / 局部覆盖）/ ``red``（红，失败或需要用户介入）。

未知值一律回退「未知 gray」，**不 raise**——报告页是只读视图，脏数据
（理论不可能出现：jobs.state 走状态机、coverage 走白名单）不应让整个
报告生成失败；如实显示「未知」比崩溃诚实（铁律 6）。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["BADGE_CSS_CLASSES", "Badge", "coverage_badge", "state_badge"]

#: 徽标全部合法 CSS 色类（html.py 的 <style> 必须覆盖这里的每一种）
BADGE_CSS_CLASSES: frozenset[str] = frozenset({"gray", "blue", "green", "amber", "red"})


@dataclass(frozen=True)
class Badge:
    """一枚徽标：中文文案 + CSS 色类（渲染方负责 html 转义）。"""

    label: str
    css_class: str


#: captures.coverage_mode → 徽标（覆盖度；执行计划 §3.4 manifest coverage.mode
#: 枚举 + P1-T7 的 full_text）。未知 mode → 未知 gray。
_COVERAGE_BADGES: dict[str, Badge] = {
    "metadata_only": Badge("仅元数据", "gray"),
    "platform_subtitle": Badge("平台字幕", "blue"),
    "local_transcript": Badge("本地转写", "green"),
    "transcript_plus_frames": Badge("语音+画面", "green"),
    "partial_deep_read": Badge("局部深读", "amber"),
    "full_text": Badge("全文已存", "green"),
    "image_content": Badge("图片已保存", "green"),
}

_UNKNOWN_COVERAGE = Badge("未知", "gray")


def coverage_badge(mode: str) -> Badge:
    """覆盖度枚举值 → 徽标；未知值回退「未知 gray」（不 raise）。"""
    return _COVERAGE_BADGES.get(mode, _UNKNOWN_COVERAGE)


#: jobs.state → 徽标（文案口径与 service.orchestrator.next_action_text 对齐：
#: needs_login「需登录」、needs_client「需客户端/渲染」、awaiting_deep_read
#: 「待深读授权」为 P1-T11 任务卡逐字指定）。未知 state → 未知 gray。
_STATE_BADGES: dict[str, Badge] = {
    # 进行态（蓝/灰）
    "queued": Badge("排队中", "gray"),
    "probing": Badge("探测中", "blue"),
    "metadata_saved": Badge("元数据已存", "blue"),
    "content_saved": Badge("内容已存", "blue"),
    "awaiting_deep_read": Badge("待深读授权", "blue"),
    "processing": Badge("处理中", "blue"),
    # 终态 completed / cancelled
    "completed": Badge("已完成", "green"),
    "cancelled": Badge("已取消", "gray"),
    # 失败旁路态（红/橙）
    "needs_login": Badge("需登录", "red"),
    "needs_client": Badge("需客户端/渲染", "amber"),
    "needs_file": Badge("需文件导入", "amber"),
    "partial": Badge("部分取得", "amber"),
    "retryable_failure": Badge("可重试失败", "red"),
    "unavailable": Badge("当前不可取得", "red"),
}

_UNKNOWN_STATE = Badge("未知", "gray")


def state_badge(state: str) -> Badge:
    """任务状态值 → 徽标；未知值回退「未知 gray」（不 raise）。"""
    return _STATE_BADGES.get(state, _UNKNOWN_STATE)
