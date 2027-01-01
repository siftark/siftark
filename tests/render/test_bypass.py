"""V08 旁路纪律：needs_client / needs_login / 渲染器异常——零假正文。

复用 tests/adapters/fixtures 的 shell.html / login_wall.html 形态
（JS 空壳 / 登录墙），渲染后仍不是正文 → 如实旁路，绝不伪造内容。
"""

from __future__ import annotations

from pathlib import Path

from siftark.render import (
    AUTH_ENTRY_HINT,
    STATUS_NEEDS_CLIENT,
    STATUS_NEEDS_LOGIN,
    STATUS_PARTIAL,
    STATUS_RENDER_FAILED,
    FakeRenderer,
    RenderResult,
    ViewSpec,
    render_page,
)

ADAPTER_FIXTURES = Path(__file__).parent.parent / "adapters" / "fixtures"
LOCAL_FIXTURES = Path(__file__).parent / "fixtures"
PUBLIC_URL = "https://app.example.com/report"


def _single_view_renderer(html: str, *, tables: int = 0, **kwargs) -> FakeRenderer:
    return FakeRenderer(
        base_html=html,
        views=[ViewSpec("initial", trigger=None, table_positions=set(range(tables)))],
        total_tables=tables,
        **kwargs,
    )


class TestNeedsClient:
    def test_js_shell_after_render_is_needs_client(self, public_guard):
        """JS 空壳渲染后仍是空壳 → needs_client；DOM/文本零进结果。"""
        shell = (ADAPTER_FIXTURES / "shell.html").read_text(encoding="utf-8")
        result = render_page(PUBLIC_URL, renderer=_single_view_renderer(shell), guard=public_guard)
        assert result.status == STATUS_NEEDS_CLIENT
        assert not result.has_content
        view = result.view("initial")
        assert view is not None and not view.obtained
        assert view.dom is None and view.text is None  # 零假正文
        assert view.missing_reason == "rendered_empty_shell"
        assert view.page_verdict == "empty_shell"
        assert result.failure_reason == "page_verdict:empty_shell"

    def test_no_local_browser_needs_client_zero_content(self, public_guard):
        """默认渲染入口：本机无可用浏览器 → needs_client 旁路（零内容）。"""
        from siftark.render import render_default

        result = render_default(PUBLIC_URL, guard=public_guard, chrome_bin="/nonexistent/chrome")
        assert result.status == STATUS_NEEDS_CLIENT
        assert not result.has_content
        assert result.downloads == 0
        assert result.view("initial").missing_reason == "no_local_browser"
        assert result.view("initial").next_action


class TestNeedsLogin:
    def test_login_wall_after_render_is_needs_login(self, public_guard):
        """登录墙（复用 login_wall.html 形态）→ needs_login + 授权入口指引。"""
        wall = (ADAPTER_FIXTURES / "login_wall.html").read_text(encoding="utf-8")
        result = render_page(PUBLIC_URL, renderer=_single_view_renderer(wall), guard=public_guard)
        assert result.status == STATUS_NEEDS_LOGIN
        assert not result.has_content
        view = result.view("initial")
        assert view.missing_reason == "login_wall"
        assert view.dom is None
        assert AUTH_ENTRY_HINT in (view.next_action or "")
        assert result.failure_reason == "page_verdict:login_wall"

    def test_login_view_among_content_lands_partial(self, public_guard):
        """登录墙只在部分视图：其余内容保留，状态 partial + missing 如实。

        异质视图态（内容 tab + 登录墙 tab）用 ViewSpec.dom 覆盖直接给出
        各视图 DOM（共享 DOM 剪枝要求每视图含表，见 simulate 模块边界）。
        """
        content = (
            "<html><body><main><h1>公开资料页</h1>"
            "<p>这里是公开内容：缓存读口径的完整说明文字，包括计费单位、折扣系数与"
            "滚动窗口的定义，正文长度超过页面判定的过短阈值，构成真正文。</p>"
            '<table><tr><th>计费项</th><th>值</th></tr><tr><td>缓存读</td><td>$0.003/M</td></tr></table>'
            "</main></body></html>"
        )
        wall = (ADAPTER_FIXTURES / "login_wall.html").read_text(encoding="utf-8")
        specs = [
            ViewSpec("public", trigger=None, table_positions={0}),
            ViewSpec("members", trigger="会员专区", table_positions=set(), dom=wall),
        ]
        renderer = FakeRenderer(base_html=content, views=specs, total_tables=1)
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status == STATUS_PARTIAL
        assert result.view("public").obtained
        members = result.view("members")
        assert not members.obtained and members.dom is None
        assert members.missing_reason == "login_wall"
        assert AUTH_ENTRY_HINT in (members.next_action or "")


class TestRendererCrash:
    def test_crash_before_any_view_render_failed(self, public_guard):
        class _Boom:
            name = "boom"

            def enforcement(self):
                from siftark.render import RendererEnforcement

                return RendererEnforcement.full()

            def render(self, url, session):
                session.navigate(url)
                raise RuntimeError("渲染器内部错误")

        result = render_page(PUBLIC_URL, renderer=_Boom(), guard=public_guard)
        assert result.status == STATUS_RENDER_FAILED
        assert not result.has_content
        assert result.failure_reason == "renderer_exception"

    def test_crash_after_view_keeps_content_partial(self, public_guard):
        calculator = (LOCAL_FIXTURES / "calculator.html").read_text(encoding="utf-8")
        renderer = _single_view_renderer(calculator, tables=1, crash_after_first_view=True)
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status == STATUS_PARTIAL
        assert len(result.obtained_views) == 1
        assert "aborted:render_failed" in result.limitations

    def test_idle_renderer_render_failed(self, public_guard):
        """渲染器空转（无视图无旁路）→ render_failed，不装成功。"""
        from siftark.render import RendererEnforcement

        class _Idle:
            name = "idle"

            def enforcement(self):
                return RendererEnforcement.full()

            def render(self, url, session):
                session.navigate(url)

        result = render_page(PUBLIC_URL, renderer=_Idle(), guard=public_guard)
        assert result.status == STATUS_RENDER_FAILED
        assert result.failure_reason == "no_views_emitted"


class TestBypassFactory:
    def test_bypass_result_zero_content(self):
        result = RenderResult.bypass(
            STATUS_NEEDS_CLIENT, "https://x.example/", "none", reason="no_local_browser"
        )
        assert result.status == STATUS_NEEDS_CLIENT
        assert not result.has_content
        assert result.downloads == 0
        assert result.failure_reason == "no_local_browser"

    def test_bypass_rejects_ok_status(self):
        import pytest

        with pytest.raises(ValueError):
            RenderResult.bypass("ok", "https://x.example/", "none", reason="x")
