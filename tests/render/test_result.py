"""RenderResult / DTO 不变量：封闭集校验、零下载承诺、冻结数据类。"""

from __future__ import annotations

import pytest

from siftark.render import (
    BLOCKED_KINDS,
    RENDER_STATUSES,
    STATUS_OK,
    STATUS_PARTIAL,
    BlockedRequest,
    BudgetUsed,
    RenderedView,
    RendererEnforcement,
    RenderResult,
    TableView,
)


def _result(**overrides) -> RenderResult:
    kwargs = dict(
        status=STATUS_OK,
        url="https://x.example/",
        renderer="test",
        enforcement=RendererEnforcement.full(),
        views=(RenderedView(view_id="v", discovered_via="default", obtained=True),),
    )
    kwargs.update(overrides)
    return RenderResult(**kwargs)


class TestStatusClosedSet:
    def test_unknown_status_rejected(self):
        with pytest.raises(ValueError, match="unknown render status"):
            _result(status="great")

    def test_render_statuses_members(self):
        assert {
            "ok", "partial", "needs_client", "needs_login",
            "timeout", "policy_refused", "render_failed",
        } == RENDER_STATUSES


class TestZeroDownloadInvariant:
    def test_nonzero_downloads_rejected(self):
        with pytest.raises(ValueError, match="下载必须为 0"):
            _result(downloads=1)


class TestViewAccessors:
    def test_obtained_and_missing_views(self):
        views = (
            RenderedView(view_id="a", discovered_via="default", obtained=True),
            RenderedView(view_id="b", discovered_via="tab_button:x", obtained=False,
                         missing_reason="budget:views"),
        )
        result = _result(status=STATUS_PARTIAL, views=views)
        assert [v.view_id for v in result.obtained_views] == ["a"]
        assert [v.view_id for v in result.missing_views] == ["b"]
        assert result.view("b") is views[1]
        assert result.view("zzz") is None
        assert result.has_content

    def test_result_is_frozen(self):
        result = _result()
        with pytest.raises(AttributeError):
            result.status = "partial"  # type: ignore[misc]


class TestEnforcement:
    def test_full_has_no_gaps(self):
        assert RendererEnforcement.full().gaps() == ()

    def test_gaps_reported_for_cli_shape(self):
        cli = RendererEnforcement(True, False, False, False, True)
        assert cli.gaps() == ("redirect", "subresource", "popup")


class TestSmallDtos:
    def test_blocked_kind_closed_set(self):
        assert frozenset(
            {"navigation", "redirect", "subresource", "popup", "download",
             "scroll", "view", "action"}
        ) == BLOCKED_KINDS
        BlockedRequest(kind="navigation", category="internal_target", url="http://127.0.0.1/")

    def test_budget_used_defaults(self):
        used = BudgetUsed()
        assert (used.seconds, used.views, used.scrolls, used.bytes) == (0.0, 0, 0, 0)

    def test_table_view_fields(self):
        tv = TableView(id="cat-tbl", rows=63)
        assert (tv.id, tv.rows) == ("cat-tbl", 63)
