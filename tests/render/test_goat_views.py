"""V06 GOAT 三视图全链（FakeRenderer 模拟路径；零真实浏览器）。

断言只对冻结文件（manifest 声明）：行数 volatile 只断言 >0 与 id 存在；
词级视图断言按 view_term_counts 对冻结 bodyText 计数。
"""

from __future__ import annotations

from siftark.extract import extract_blocks
from siftark.render import STATUS_OK, render_page

#: 视图专属术语（manifest.stable_assertions.V06）
TERMS = {
    "initial": ["缓存读", "滚动窗口"],
    "opencode": ["Go Plus"],
    "compare": ["同价不同账"],
}


def _blocks_text(result, view_id: str) -> str:
    view = result.view(view_id)
    assert view is not None and view.obtained and view.dom is not None
    blocks = extract_blocks(view.dom)
    assert blocks, f"{view_id} 视图块为空"
    return "\n".join(b.text for b in blocks)


class TestGoatThreeViews:
    def test_three_views_discovered_and_obtained(self, goat, public_guard):
        result = render_page(goat.url, renderer=goat.renderer(), guard=public_guard)
        assert result.status == STATUS_OK
        assert [v.view_id for v in result.views] == goat.content_views
        assert all(v.obtained for v in result.views)
        assert result.views[0].discovered_via == "default"
        assert result.views[1].discovered_via == f"tab_button:{goat.buttons[1]}"
        assert result.views[2].discovered_via == f"tab_button:{goat.buttons[2]}"
        assert result.downloads == 0
        assert not result.blocked
        assert not result.budget_exceeded

    def test_visible_tables_match_manifest_ids_and_positive_rows(self, goat, public_guard):
        """各视图 visible 表矩阵：id 存在、行数>0（行数值 volatile 不作常量）。"""
        result = render_page(goat.url, renderer=goat.renderer(), guard=public_guard)
        expected = goat.manifest["view_visible_tables"]
        for view_id, tables in expected.items():
            got = result.view(view_id).visible_tables
            assert [t.id for t in got] == [t["id"] for t in tables], view_id
            assert all(t.rows > 0 for t in got), view_id

    def test_all_nine_tables_across_views(self, goat, public_guard):
        """总计 9 表全取得（对照 manifest view_visible_tables 并集）。"""
        result = render_page(goat.url, renderer=goat.renderer(), guard=public_guard)
        union = [t for v in result.obtained_views for t in v.visible_tables]
        expected_union = [
            t for tables in goat.manifest["view_visible_tables"].values() for t in tables
        ]
        assert len(union) == len(expected_union) == 9

    def test_view_terms_enter_blocks_with_exclusivity(self, goat, public_guard):
        """目标表术语进入取得的块；同价不同账仅 compare（视图不串页）。"""
        result = render_page(goat.url, renderer=goat.renderer(), guard=public_guard)
        texts = {vid: _blocks_text(result, vid) for vid in goat.content_views}
        for view_id, terms in TERMS.items():
            for term in terms:
                assert term in texts[view_id], f"{term} 应出现在 {view_id} 的块"
        # 视图专属术语不串页：同价不同账只在 compare 的块里
        for view_id in ("initial", "opencode"):
            assert "同价不同账" not in texts[view_id]
        # 默认 tab 单视图拿不到全部 9 表（对照反模式：只归档默认 tab ≠ 全文）
        initial_tables = result.view("initial").visible_tables
        assert len(initial_tables) == 2

    def test_term_counts_against_frozen_bodytext(self, goat, public_guard):
        """词级视图断言：只对冻结 JSON 的 bodyText 计数（manifest 口径）。"""
        result = render_page(goat.url, renderer=goat.renderer(), guard=public_guard)
        for view_id, expected in goat.manifest["view_term_counts"].items():
            view = result.view(view_id)
            assert view.text is not None
            for term, count in expected.items():
                assert view.text.count(term) == count, (view_id, term)

    def test_extract_blocks_consumes_view_dom(self, goat, public_guard):
        """视图 DOM 可直接被 extract_blocks 消费（表格行带 headers 元数据）。"""
        result = render_page(goat.url, renderer=goat.renderer(), guard=public_guard)
        for view in result.obtained_views:
            blocks = extract_blocks(view.dom)
            kinds = {b.kind for b in blocks}
            assert "table_row" in kinds, view.view_id
            assert all(b.origin == "source" for b in blocks)
        # initial 套餐表（7 行）带表头
        blocks = extract_blocks(result.view("initial").dom)
        first_table_row = next(b for b in blocks if b.kind == "table_row")
        assert "headers" in first_table_row.meta


class TestMissingViewsHonesty:
    def test_activation_refused_view_listed_missing(self, goat, public_guard):
        """触发器是登录动作 → 会话拒激活，视图如实 missing（action_not_permitted）。"""
        renderer = goat.renderer()
        renderer.views[2].trigger = "登录后查看完整对比"
        result = render_page(goat.url, renderer=renderer, guard=public_guard)
        assert result.status == "partial"
        missing = result.missing_views
        assert [v.view_id for v in missing] == ["compare"]
        assert missing[0].missing_reason == "action_not_permitted"
        assert missing[0].dom is None  # 零假正文
        assert missing[0].next_action

    def test_view_budget_marks_third_view_missing(self, goat, public_guard):
        """≤2 视图预算：第三视图降级 missing（budget:views），不静默成功。"""
        from siftark.render import RenderBudget

        result = render_page(
            goat.url,
            renderer=goat.renderer(),
            guard=public_guard,
            budget=RenderBudget(max_views=2),
        )
        assert result.status == "partial"
        assert "views" in result.budget_exceeded
        assert [v.view_id for v in result.obtained_views] == ["initial", "opencode"]
        compare = result.view("compare")
        assert compare is not None and not compare.obtained
        assert compare.missing_reason == "budget:views"
        assert compare.dom is None
        assert any(b.kind == "view" and b.category == "budget" for b in result.blocked)
