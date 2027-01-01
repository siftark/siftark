"""徽标映射单测：全部枚举值 + 未知值回退（P1-T11）。"""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from siftark.jobs import JobState
from siftark.reporting import BADGE_CSS_CLASSES, Badge, coverage_badge, state_badge

# ---------------------------------------------------------------------------
# coverage_badge：captures.coverage_mode 枚举逐项 + 未知回退
# ---------------------------------------------------------------------------

COVERAGE_CASES = [
    ("metadata_only", "仅元数据", "gray"),
    ("platform_subtitle", "平台字幕", "blue"),
    ("local_transcript", "本地转写", "green"),
    ("transcript_plus_frames", "语音+画面", "green"),
    ("partial_deep_read", "局部深读", "amber"),
    ("full_text", "全文已存", "green"),
]


@pytest.mark.parametrize(("mode", "label", "css"), COVERAGE_CASES)
def test_coverage_badge_known_modes(mode: str, label: str, css: str) -> None:
    badge = coverage_badge(mode)
    assert isinstance(badge, Badge)
    assert (badge.label, badge.css_class) == (label, css)


def test_coverage_badge_unknown_falls_back_to_gray() -> None:
    for mode in ("", "totally_new_mode", "FULL_TEXT", "未知"):
        badge = coverage_badge(mode)
        assert (badge.label, badge.css_class) == ("未知", "gray")


# ---------------------------------------------------------------------------
# state_badge：状态机全部状态逐项 + 任务卡特别文案 + 未知回退
# ---------------------------------------------------------------------------


def test_state_badge_special_wording() -> None:
    """任务卡逐字指定的特别文案。"""
    assert state_badge("needs_login").label == "需登录"
    assert state_badge("needs_client").label == "需客户端/渲染"
    assert state_badge("awaiting_deep_read").label == "待深读授权"
    assert state_badge("completed") == Badge("已完成", "green")


def test_state_badge_color_families() -> None:
    """红/橙系给失败旁路，蓝/灰给进行态与取消。"""
    red_or_amber = {"red", "amber"}
    for state in ("needs_login", "needs_client", "needs_file", "partial",
                  "retryable_failure", "unavailable"):
        assert state_badge(state).css_class in red_or_amber, state
    blue_or_gray = {"blue", "gray"}
    for state in ("queued", "probing", "metadata_saved", "content_saved",
                  "processing", "awaiting_deep_read", "cancelled"):
        assert state_badge(state).css_class in blue_or_gray, state


def test_state_badge_all_enum_values_mapped() -> None:
    """状态机全部 15 个状态都有映射，且 CSS 色类合法（与页面样式一一对应）。"""
    for state in JobState:
        badge = state_badge(state.value)
        assert badge.label != "未知", f"{state} 不应落入未知回退"
        assert badge.css_class in BADGE_CSS_CLASSES, state


def test_state_badge_unknown_falls_back_to_gray() -> None:
    for state in ("", "exploded", "Completed"):
        assert state_badge(state) == Badge("未知", "gray")


def test_badge_is_frozen() -> None:
    badge = Badge("已完成", "green")
    with pytest.raises(FrozenInstanceError):
        badge.label = "改不动"  # type: ignore[misc]
