"""计算器/交互程序归档（任务卡：不声称离线重现）。

脚本驱动的计算器只记录：说明、渲染时可见输入/结果、原页链接；
数据口径/表格仍走视图 DOM → extract_blocks（入文本）。
"""

from __future__ import annotations

from pathlib import Path

from siftark.extract import extract_blocks
from siftark.render import FakeRenderer, ViewSpec, render_page, visible_form_state

CALCULATOR = Path(__file__).parent / "fixtures" / "calculator.html"
PUBLIC_URL = "https://goat.226556.xyz/calc"

DESCRIPTION = "脚本驱动的交互计算器：仅归档渲染时可见输入与结果，程序行为不离线重现"


def _calculator_renderer() -> FakeRenderer:
    html = CALCULATOR.read_text(encoding="utf-8")
    spec = ViewSpec("calc", trigger=None, table_positions={0})
    return FakeRenderer(
        base_html=html,
        views=[spec],
        total_tables=1,
        interactive_specs={"calc": (DESCRIPTION, (), ())},  # 输入/结果在测试中由 DOM 派生
    )


class TestInteractiveProgram:
    def test_note_records_visible_state_not_offline_reproduction(self, public_guard):
        html = CALCULATOR.read_text(encoding="utf-8")
        renderer = _calculator_renderer()
        # 可见输入由 DOM 派生（visible_form_state），可见结果取渲染时 result 文本
        renderer.interactive_specs["calc"] = (
            DESCRIPTION,
            visible_form_state(html),
            ("按当前输入，月成本 = 1.20 美元（缓存读按折扣系数计入）。",),
        )
        result = render_page(PUBLIC_URL, renderer=renderer, guard=public_guard)
        assert result.interactive_notes, "交互程序视图必须产出归档说明"
        note = result.interactive_notes[0]
        assert note.view_id == "calc"
        assert note.source_url == PUBLIC_URL  # 原页链接
        assert note.claim == "archived_visible_state_only_not_offline_reproduction"
        assert note.description == DESCRIPTION
        assert dict(note.visible_inputs) == {
            "unit_price": "0.003",
            "volume": "800",
            "cache_discount": "0.5",
        }
        assert note.visible_results

    def test_rate_table_still_enters_blocks(self, public_guard):
        """数据口径/表格入文本：口径表照常进块（不因交互形态排除）。"""
        result = render_page(PUBLIC_URL, renderer=_calculator_renderer(), guard=public_guard)
        view = result.view("calc")
        assert view is not None and view.obtained
        blocks = extract_blocks(view.dom)
        joined = "\n".join(b.text for b in blocks)
        assert "缓存读" in joined
        assert any(b.kind == "table_row" and "headers" in b.meta for b in blocks)

    def test_visible_form_state_skips_hidden_and_buttons(self):
        html = (
            '<form><input type="hidden" name="csrf" value="t">'
            '<input type="text" name="q" value="1">'
            '<button type="button">重新计算</button></form>'
        )
        state = dict(visible_form_state(html))
        assert state == {"q": "1"}
