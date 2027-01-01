"""冻结预算（契约 §8 渲染采集行）：超预算如实截断+missing，不静默成功。"""

from __future__ import annotations

from siftark.render import (
    RENDER_MAX_BYTES,
    RENDER_MAX_SCROLLS,
    RENDER_MAX_SECONDS,
    RENDER_MAX_VIEWS,
    STATUS_OK,
    STATUS_PARTIAL,
    STATUS_TIMEOUT,
    FakeRenderer,
    RenderBudget,
    RendererEnforcement,
    TableView,
    ViewSpec,
    render_page,
)

PUBLIC_URL = "https://tabs.example.com/"

SIMPLE_HTML = """<!DOCTYPE html>
<html><body><main>
<h1>懒加载清单</h1>
<div id="tab-a"><p>批次甲内容：缓存读口径说明。本段为可见正文，长度超过页面判定
的过短阈值，确保该视图被当作真正文而不是空壳或过短页；口径表见下。</p>
<table id="t-a"><tr><th>项</th><th>值</th></tr><tr><td>a1</td><td>1</td></tr></table></div>
<div id="tab-b" style="display:none"><p>批次乙内容：滚动窗口口径说明。本段同为可见正文，
长度同样超过过短阈值，配合口径表构成完整视图内容。</p>
<table id="t-b"><tr><th>项</th><th>值</th></tr><tr><td>b1</td><td>2</td></tr></table></div>
</main></body></html>
"""


def _two_view_renderer(**kwargs) -> FakeRenderer:
    specs = [
        ViewSpec(
            "a",
            trigger=None,
            table_positions={0},
            visible_tables=(TableView(id="t-a", rows=2),),
            text="批次甲文本 " * 400,
        ),
        ViewSpec(
            "b",
            trigger="批次乙",
            table_positions={1},
            visible_tables=(TableView(id="t-b", rows=2),),
            text="批次乙文本 " * 400,
        ),
    ]
    return FakeRenderer(base_html=SIMPLE_HTML, views=specs, total_tables=2, **kwargs)


class TestContractConstants:
    def test_frozen_budget_values(self):
        """契约 §8：≤60s、≤10 视图、≤30 滚动、≤8MiB。"""
        assert RENDER_MAX_SECONDS == 60.0
        assert RENDER_MAX_VIEWS == 10
        assert RENDER_MAX_SCROLLS == 30
        assert RENDER_MAX_BYTES == 8 * 1024 * 1024
        budget = RenderBudget()
        assert (budget.max_seconds, budget.max_views, budget.max_scrolls, budget.max_bytes) == (
            RENDER_MAX_SECONDS, RENDER_MAX_VIEWS, RENDER_MAX_SCROLLS, RENDER_MAX_BYTES,
        )

    def test_happy_path_within_budget_ok(self, public_guard):
        result = render_page(PUBLIC_URL, renderer=_two_view_renderer(), guard=public_guard)
        assert result.status == STATUS_OK
        assert not result.budget_exceeded


class TestScrollBudget:
    def test_scroll_over_budget_refused_and_recorded(self, public_guard):
        """30 次滚动上限：超限拒绝、budget:scrolls 如实记录。"""
        renderer = _two_view_renderer(scrolls_per_view=20)  # 2 视图×20=40 > 30
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.status == STATUS_PARTIAL
        assert "scrolls" in result.budget_exceeded
        assert result.budget_used.scrolls == RENDER_MAX_SCROLLS
        blocked = [b for b in result.blocked if b.kind == "scroll"]
        assert len(blocked) == 40 - RENDER_MAX_SCROLLS
        # 内容仍取得（截断的是滚动不是内容）
        assert len(result.obtained_views) == 2


class TestByteBudget:
    def test_dom_over_byte_budget_marks_view_missing(self, goat, public_guard):
        """dom 放不下 → 视图 missing（budget:bytes），不装完整。"""
        budget = RenderBudget(max_bytes=200_000)  # initial 视图 DOM 约 300KB
        result = render_page(goat.url, renderer=goat.renderer(), guard=public_guard, budget=budget)
        assert result.status == STATUS_PARTIAL
        assert "bytes" in result.budget_exceeded
        initial = result.view("initial")
        assert initial is not None and not initial.obtained
        assert initial.missing_reason == "budget:bytes"
        assert initial.dom is None
        # 放得下的视图照常取得
        assert result.view("opencode").obtained
        assert result.budget_used.bytes <= 200_000

    def test_text_over_budget_truncated_honestly(self, public_guard):
        """text 超剩余预算 → 按字节截断并标 truncated（零丢失不成立时如实标注）。"""
        budget = RenderBudget(max_bytes=3_000)  # 单视图 text≈6KB：必超
        result = render_page(PUBLIC_URL, renderer=_two_view_renderer(), guard=public_guard,
                             budget=budget)
        assert result.status == STATUS_PARTIAL
        assert "bytes" in result.budget_exceeded
        truncated_views = [v for v in result.views if v.truncated]
        assert truncated_views, "超字节预算的文本视图必须标 truncated"
        for view in truncated_views:
            assert view.obtained and view.text is not None
        assert result.budget_used.bytes <= 3_000


class TestTimeBudget:
    def test_deadline_before_any_view_times_out(self, public_guard, fake_clock):
        class _Stall:
            name = "stall"

            def enforcement(self):
                return RendererEnforcement.full()

            def render(self, url, session):
                fake_clock.advance(61.0)  # 越过 60s 预算
                session.navigate(url)  # 应触发 deadline

        result = render_page(
            PUBLIC_URL, renderer=_Stall(), guard=public_guard, clock=fake_clock
        )
        assert result.status == STATUS_TIMEOUT
        assert "time" in result.budget_exceeded
        assert not result.has_content
        assert result.failure_reason == "time budget exhausted"

    def test_deadline_after_views_lands_partial(self, public_guard, fake_clock):
        base = _two_view_renderer()

        class _SlowThenScroll:
            name = base.name

            def enforcement(self):
                return base.enforcement()

            def render(self, url, session):
                base.render(url, session)
                fake_clock.advance(61.0)
                session.scroll()  # 任意受闸操作触发 deadline

        result = render_page(
            PUBLIC_URL, renderer=_SlowThenScroll(), guard=public_guard, clock=fake_clock
        )
        assert result.status == STATUS_PARTIAL
        assert "time" in result.budget_exceeded
        assert len(result.obtained_views) == 2  # 已取得内容保留
        assert "aborted:timeout" in result.limitations
