"""状态报告层（任务卡 P1-T11）：徽标映射 + 无框架单 HTML 状态报告页。

- :func:`coverage_badge` / :func:`state_badge`：枚举值 → 中文徽标
  （文案与 CSS 色类，未知值回退「未知」不 raise）；
- :func:`html_report`：查询 catalog 生成 ``exports/status.html``
  （纯 CSS 单文件、全量 html.escape、原子写、无 JS 无外链，离线可打开）。

CLI 侧 ``clipctl report`` 默认生成 HTML（``--text`` 保留文本版）；
service 侧经 :meth:`siftark.service.ClipService.html_report` 薄接线。
"""

from siftark.reporting.badges import BADGE_CSS_CLASSES, Badge, coverage_badge, state_badge
from siftark.reporting.html import STATUS_FILENAME, html_report

__all__ = [
    "BADGE_CSS_CLASSES",
    "Badge",
    "STATUS_FILENAME",
    "coverage_badge",
    "html_report",
    "state_badge",
]
