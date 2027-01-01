"""渲染后端协议（R03-T05）：一切渲染器经 RenderSession 施闸后产出内容。

协议刻意最小化——渲染器能力差异很大（fixture 模拟 / CLI headless
Chrome / 未来 CDP 拦截型），共同点只有两点：

1. ``enforcement()``：如实声明自己能对哪些浏览器行为可靠施闸
   （导航/重定向/子资源/弹窗/下载）；
2. ``render(url, session)``：**只能**经 ``session`` 的受闸操作产生任何
   副作用（导航、子资源、弹窗、下载、滚动、视图产出），会话负责
   NetworkGuard 边界（铁律 5）、预算（契约 §8）与诚实记账；
   渲染器不直接开网络连接、不落盘文件、不读用户浏览器配置。

失败纪律（铁律 6）：渲染器拿不到内容时经 ``session.fail(...)``
如实旁路（needs_client/needs_login/timeout/render_failed），绝不
编造 DOM/文本。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from siftark.render.result import RendererEnforcement
from siftark.render.session import RenderSession

__all__ = ["Renderer"]


@runtime_checkable
class Renderer(Protocol):
    """受限渲染采集后端的统一协议。"""

    #: 渲染器名（结果回告用；如 "fixture-sim" / "chrome-cli"）
    name: str

    def enforcement(self) -> RendererEnforcement:
        """声明闸门执行层级（如实；缺口会进结果 limitations）。"""
        ...

    def render(self, url: str, session: RenderSession) -> None:
        """对 url 执行受限渲染：一切副作用经 session 受闸操作完成。

        中途可 ``raise RenderAborted(...)``（或 ``session.fail(...)``）
        如实终止；正常返回即交由会话汇总结果。
        """
        ...
