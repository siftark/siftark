"""受限渲染采集（R03-T05）：HTTP 不足的 JS 页面取得有边界的渲染正文。

公开入口：

- :func:`render_page`（通用：渲染器 + 网络守卫 → :class:`RenderResult`）；
- :func:`render_default` / :func:`default_renderer`（真实路径：本机 CLI
  Chrome 探测；不可用 → needs_client 零假正文旁路）；
- :class:`Renderer`（协议）+ :class:`RenderSession`（预算/闸门/记账核心，
  一切渲染器的副作用都经会话受闸操作发生）；
- :class:`FakeRenderer`（fixture 模拟路径：GOAT「基础 DOM + 各视图可见
  元数据」驱动全链，零网络零浏览器）。

冻结预算（契约 §8 渲染采集行）：≤60s、≤10 视图、≤30 滚动、≤8MiB、
文件下载 0——超预算如实截断+missing，绝不静默成功。

管线接线（pipeline/orchestrator）归主控：本包只产出内存载荷
（RenderResult：视图 DOM 可直接交 extract.extract_blocks），不落库、
不写盘、不改 pipeline。
"""

from __future__ import annotations

from siftark.render.protocol import Renderer
from siftark.render.remote import (
    BROWSER_KIND_CHROME_CLI,
    BrowserProbe,
    ChromeCliRenderer,
    default_renderer,
    probe_local_browser,
    render_default,
)
from siftark.render.result import (
    BLOCKED_KINDS,
    BYPASS_STATUSES,
    RENDER_MAX_BYTES,
    RENDER_MAX_SCROLLS,
    RENDER_MAX_SECONDS,
    RENDER_MAX_VIEWS,
    RENDER_STATUSES,
    STATUS_NEEDS_CLIENT,
    STATUS_NEEDS_LOGIN,
    STATUS_OK,
    STATUS_PARTIAL,
    STATUS_POLICY_REFUSED,
    STATUS_RENDER_FAILED,
    STATUS_TIMEOUT,
    BlockedRequest,
    BudgetUsed,
    InteractiveNote,
    RenderBudget,
    RenderedView,
    RendererEnforcement,
    RenderResult,
    TableView,
)
from siftark.render.session import (
    AUTH_ENTRY_HINT,
    MANUAL_IMPORT_HINT,
    RenderAborted,
    RenderSession,
    render_page,
)
from siftark.render.simulate import FakeRenderer, ViewSpec, prune_to_view, visible_form_state

__all__ = [
    "AUTH_ENTRY_HINT",
    "BLOCKED_KINDS",
    "BROWSER_KIND_CHROME_CLI",
    "BYPASS_STATUSES",
    "BrowserProbe",
    "BlockedRequest",
    "BudgetUsed",
    "ChromeCliRenderer",
    "FakeRenderer",
    "InteractiveNote",
    "MANUAL_IMPORT_HINT",
    "RENDER_MAX_BYTES",
    "RENDER_MAX_SCROLLS",
    "RENDER_MAX_SECONDS",
    "RENDER_MAX_VIEWS",
    "RENDER_STATUSES",
    "STATUS_NEEDS_CLIENT",
    "STATUS_NEEDS_LOGIN",
    "STATUS_OK",
    "STATUS_PARTIAL",
    "STATUS_POLICY_REFUSED",
    "STATUS_RENDER_FAILED",
    "STATUS_TIMEOUT",
    "RenderAborted",
    "RenderBudget",
    "RenderedView",
    "RenderResult",
    "RenderSession",
    "Renderer",
    "RendererEnforcement",
    "TableView",
    "ViewSpec",
    "default_renderer",
    "prune_to_view",
    "probe_local_browser",
    "render_default",
    "render_page",
    "visible_form_state",
]
