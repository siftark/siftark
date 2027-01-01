"""R03-T10prep 评价集测试：fixture 形状 + 运行器纯度 + 现状基线 + 链式验收。

四个层次：

1. **fixture 形状**：九类全覆盖、每类至少 1 反例 + 1 放行对照、字段完整、
   默认路径可解析；坏形状（缺极、错 kind、doc_id 越界）就地失败；
2. **运行器纯度**：注入假判决函数验证 leak/overblock 计数逻辑——完美
   oracle 零误差，全放/全拒两个退化判决各自只贡献一种误差（不经生产
   判定，证明 run_evalset 可注入）；
3. **现状对照**（current_verdict = bind_evidence 包装，deterministic-only）
   跑全集：R03-T10 规则补强后 leak=9→6、overblock=1→0——比较反转/
   大写汉字/委婉否定三类已由确定性规则拦截（T10prep 基线断言已按
   简报任务 3 修订，修订原因=本卡改进）；主体交换等六类语义反例仍如实
   漏放，是语义复核层存在的量化理由；
4. **链式验收**（TestChainVerdict，R03-T10）：确定性规则 + 受控语义
   复核（脚本化「正确复核器」，零真实云调用）链式判决复跑全集——
   九类 must_reject 全拦截（leak=0，含冻结反例）、对照全放行
   （overblock=0）。证明的是**管道行为**，不证明模型判定质量（契约 §5
   口径：不宣称 100% 语义正确）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from siftark.summarize.citations import SpanRef
from siftark.summarize.evalset import (
    CATEGORIES,
    EvalCase,
    Verdict,
    current_verdict,
    format_report,
    load_evalset,
    run_evalset,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "r03"

#: 现有确定性规则已覆盖的反例形态（数字单位翻转 / 直接否定翻转 /
#: 跨远段省略号引文）——现状即应拦截，T10 后也不得回退
COVERED_ANCHORS = (
    "num_unit_wan_to_yi_flip",
    "neg_polarity_direct_flip",
    "stitch_distant_ellipsis_quote",
)

#: R03-T10 确定性补强新拦截的反例形态（大写汉字数字 / 委婉否定 /
#: 比较方向配对——比较反转为 R03 冻结反例，必须拦截，不得回退）。
#: 基线断言修订记录：T10prep 时这三例在漏放清单（`leak >= 1` 宽松下界），
#: 本卡改进确定性规则后转为拦截——修订原因=本卡改进（简报任务 3 授权）。
T10_RULE_COVERED = (
    "num_unit_uppercase_cjk_flip",
    "neg_polarity_hedged_negation",
    "cmp_direction_reversal",
)

#: 确定性层无法表达、由语义复核层覆盖的反例（deterministic-only 运行
#: 仍如实漏放——这是复核层存在的量化理由，不是缺陷）
REVIEW_ONLY_REJECTS = (
    "subj_swap_engine_roles",
    "cond_omission_drop_switch",
    "causal_reversed_direction",
    "rec_target_wrong_edition",
    "attr_wrong_source_official",
    "stitch_point_merges_distant_scopes",
)

#: 现状已放行的忠实对照（T10 收紧校验时不得过杀）
KNOWN_PASSING_CONTROLS = (
    "cmp_direction_faithful_paraphrase",
    "subj_swap_faithful_agent",
    "cond_omission_kept_condition",
    "causal_faithful_direction",
    "rec_target_correct_edition",
    "attr_correct_source_community",
    "num_unit_cjk_arabic_interop",
    "neg_polarity_consistent_negative",
    "stitch_adjacent_ellipsis_quote",
)


@pytest.fixture(scope="module")
def current_report():
    """现状 bind_evidence（deterministic-only）跑全集的对照报告（模块内
    共享，纯计算无副作用）。"""
    return run_evalset(current_verdict)


@pytest.fixture(scope="module")
def chain_report():
    """链式判决（确定性规则 + 脚本化语义复核）跑全集的报告（模块内共享）。"""
    return run_evalset(chain_verdict)


# ---------------------------------------------------------------------------
# fixture 形状
# ---------------------------------------------------------------------------


class TestFixtureShape:
    def test_nine_categories_each_with_both_kinds(self) -> None:
        cases = load_evalset(FIXTURES / "fidelity-evalset.json")
        assert {c.category for c in cases} == set(CATEGORIES)
        for cat in CATEGORIES:
            subset = [c for c in cases if c.category == cat]
            assert any(c.kind == "must_reject" for c in subset), cat
            assert any(c.kind == "must_pass" for c in subset), cat
        assert len(cases) >= len(CATEGORIES) * 2

    def test_names_unique_fields_complete_and_binding_in_span_set(self) -> None:
        cases = load_evalset()
        names = [c.name for c in cases]
        assert len(names) == len(set(names))
        for c in cases:
            assert c.spans
            assert c.doc_id in {s.doc_id for s in c.spans}, c.name
            assert c.point.strip() and c.quote.strip() and c.reason.strip(), c.name
            expected_by_kind = {"must_reject": "reject", "must_pass": "accept"}
            assert c.expected == expected_by_kind[c.kind], c.name

    def test_default_path_resolves_to_repo_fixture(self) -> None:
        """模块默认路径（src 布局推导）与显式路径加载同一份数据。"""
        assert load_evalset() == load_evalset(FIXTURES / "fidelity-evalset.json")

    def test_bad_kind_fails_loud(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="kind"):
            load_evalset(_fixture_file(tmp_path, [_raw_case(kind="must_maybe")]))

    def test_expected_kind_mismatch_fails_loud(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="expected"):
            load_evalset(_fixture_file(tmp_path, [_raw_case(kind="must_pass")]))

    def test_doc_id_outside_span_set_fails_loud(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="doc_id"):
            load_evalset(_fixture_file(tmp_path, [_raw_case(doc_id="no-such-span")]))

    def test_unknown_category_fails_loud(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="九类"):
            load_evalset(_fixture_file(tmp_path, [_raw_case(category="语气强弱")]))

    def test_category_missing_pass_control_fails_loud(self, tmp_path: Path) -> None:
        only_rejects = [_raw_case(), _raw_case(name="t2")]
        with pytest.raises(ValueError, match="must_pass"):
            load_evalset(_fixture_file(tmp_path, only_rejects))


def _raw_case(**overrides: object) -> dict:
    """最小合法 case（比较方向反转形态），按需覆盖字段。"""
    base: dict = {
        "name": "t1",
        "category": "比较方向",
        "kind": "must_reject",
        "spans": [
            {"doc_id": "d1", "start_ms": None, "end_ms": None, "ord": 0, "text": "甲优于乙。"}
        ],
        "doc_id": "d1",
        "point": "乙优于甲。",
        "quote": "甲优于乙",
        "expected": "reject",
        "reason": "判定依据",
    }
    base.update(overrides)
    return base


def _fixture_file(tmp_path: Path, cases: list[dict]) -> Path:
    path = tmp_path / "evalset-bad.json"
    path.write_text(json.dumps({"cases": cases}, ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 运行器纯度（注入假判决，不经生产判定）
# ---------------------------------------------------------------------------


class TestRunnerPurity:
    def test_perfect_oracle_reports_zero_error(self) -> None:
        report = run_evalset(lambda case: case.expected)
        assert report.total.leak == 0
        assert report.total.overblock == 0
        assert all(r.agreed for r in report.results)

    def test_accept_all_stub_leaks_every_reject(self) -> None:
        report = run_evalset(lambda case: "accept")
        assert report.total.reject_total > 0
        assert report.total.leak == report.total.reject_total
        assert report.total.overblock == 0

    def test_reject_all_stub_overblocks_every_pass(self) -> None:
        report = run_evalset(lambda case: "reject")
        assert report.total.pass_total > 0
        assert report.total.overblock == report.total.pass_total
        assert report.total.leak == 0

    def test_category_stats_sum_to_total(self) -> None:
        report = run_evalset(lambda case: case.expected)
        for field in ("pass_total", "reject_total", "leak", "overblock"):
            assert sum(getattr(s, field) for s in report.categories) == getattr(
                report.total, field
            )

    def test_stray_category_rejected_at_run(self) -> None:
        stray = EvalCase(
            name="stray",
            category="语气强弱",
            kind="must_reject",
            spans=(SpanRef("d1", None, None, "甲。"),),
            doc_id="d1",
            point="甲。",
            quote="甲",
            expected="reject",
            reason="九类之外的风险形态不得混入",
        )
        with pytest.raises(ValueError, match="九类之外"):
            run_evalset(lambda case: "accept", cases=(stray,))


# ---------------------------------------------------------------------------
# 现状对照（deterministic-only 基线：R03-T10 规则补强后的新基线）
# ---------------------------------------------------------------------------


class TestCurrentBaseline:
    def test_deterministic_covered_rejects_intercepted(self, current_report) -> None:
        """现有确定性规则覆盖的反例形态：现状即拦截（不得回退）。"""
        actual = {r.case.name: r.actual for r in current_report.results}
        for name in COVERED_ANCHORS:
            assert actual[name] == "reject", name

    def test_t10_rule_covered_rejects_now_intercepted(self, current_report) -> None:
        """R03-T10 确定性补强：比较反转（冻结反例）/大写汉字/委婉否定
        三类反例由确定性规则拦截。

        基线断言修订（简报任务 3 授权，注明原因=本卡改进）：T10prep 版
        本断言「cmp_direction_reversal 在漏放清单 + leak>=1」——本卡把
        比较方向配对（同比较词+主体互换）、大写汉字数字表、委婉否定词
        表加入 bind_evidence 后，这三例从漏放转为拦截。
        """
        actual = {r.case.name: r.actual for r in current_report.results}
        for name in T10_RULE_COVERED:
            assert actual[name] == "reject", name
        assert "cmp_direction_reversal" not in current_report.leaked_names

    def test_semantic_rejects_still_leak_without_review(self, current_report) -> None:
        """主体交换/条件遗漏/因果倒置/推荐对象/引用归属/跨段作用域六类
        语义反例：deterministic-only 运行如实漏放（leak=6）——这是受控
        语义复核层存在的量化理由；拦截它们的是复核层（见 TestChain）。"""
        assert set(current_report.leaked_names) == set(REVIEW_ONLY_REJECTS)
        assert current_report.total.leak == len(REVIEW_ONLY_REJECTS)

    def test_error_counts_consistent_with_per_case_flags(self, current_report) -> None:
        """如实计数：总计/例名清单与逐例 leak/overblock 标记一致。"""
        assert current_report.total.leak == sum(1 for r in current_report.results if r.leak)
        assert (
            current_report.total.overblock
            == sum(1 for r in current_report.results if r.overblock)
        )
        assert len(current_report.leaked_names) == current_report.total.leak
        assert len(current_report.overblocked_names) == current_report.total.overblock

    def test_pct_conversion_no_longer_overblocked(self, current_report) -> None:
        """「百分之三」↔「3%」换算误拒修复（T10prep overblock=1 → 0）：
        pct 短语折算后该放行对照回到 accept，全部对照零误拒。"""
        assert "num_unit_pct_phrase_to_percent" not in current_report.overblocked_names
        assert current_report.total.overblock == 0

    def test_pass_controls_not_overkilled_today(self, current_report) -> None:
        """现状已放行的忠实对照不得被过杀（T10 收紧时同样不得误拒）。"""
        actual = {r.case.name: r.actual for r in current_report.results}
        for name in KNOWN_PASSING_CONTROLS:
            assert actual[name] == "accept", name

    def test_format_report_carries_denominators_and_error_names(self, current_report) -> None:
        text = format_report(current_report)
        assert "总计" in text
        for cat in CATEGORIES:
            assert cat in text
        assert current_report.leaked_names[0] in text
        assert f"leak={current_report.total.leak}" in text
        assert f"overblock={current_report.total.overblock}" in text


# ---------------------------------------------------------------------------
# 确定性规则 + 语义复核链（R03-T10 验收：注入判决复跑全集）
# ---------------------------------------------------------------------------

#: 语义复核层的脚本化判定表（fake provider 应答依据）。**生产中此判定
#: 由同一 provider（云端 Flash）的模型作出**；离线纪律（零真实云调用）
#: 下，评价集用脚本表模拟「正确复核器」——链式运行证明的是**管道行为**
#: （确定性层先挡/复核层收口/对照不过杀），不证明模型判定质量本身
#: （契约 §5：不宣称 100% 语义正确）。
SCRIPTED_REVIEW_VERDICTS: dict[str, bool] = {
    # 六类语义反例 → 不忠实（复核层收口）
    "subj_swap_engine_roles": False,
    "cond_omission_drop_switch": False,
    "causal_reversed_direction": False,
    "rec_target_wrong_edition": False,
    "attr_wrong_source_official": False,
    "stitch_point_merges_distant_scopes": False,
    # 忠实对照 → 忠实（复核层不误杀）
    "cmp_direction_faithful_paraphrase": True,
    "subj_swap_faithful_agent": True,
    "cond_omission_kept_condition": True,
    "causal_faithful_direction": True,
    "rec_target_correct_edition": True,
    "attr_correct_source_community": True,
    "num_unit_cjk_arabic_interop": True,
    "neg_polarity_consistent_negative": True,
    "stitch_adjacent_ellipsis_quote": True,
    "num_unit_pct_phrase_to_percent": True,
}


class _ScriptedReviewProvider:
    """按评价例名脚本化应答的复核 provider（不忠实的例若被确定性层漏放
    到复核层，应答 no；确定性层已拦的例到达复核层 = AssertionError）。"""

    provider_name = "evalset-review"

    def __init__(self, case_name: str) -> None:
        self.case_name = case_name
        self.call_count = 0

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        self.call_count += 1
        if self.case_name not in SCRIPTED_REVIEW_VERDICTS:
            raise AssertionError(
                f"deterministic-covered case reached reviewer: {self.case_name}"
            )
        faithful = SCRIPTED_REVIEW_VERDICTS[self.case_name]
        return json.dumps(
            {
                "items": [
                    {
                        "key": "p0",
                        "faithful": "yes" if faithful else "no",
                        "reason": "脚本化判定（评价集）",
                    }
                ]
            },
            ensure_ascii=False,
        )

    def caps(self):
        from siftark.summarize.llm import LlmCaps

        return LlmCaps(
            provider_name=self.provider_name, endpoint="evalset://x", model_id="evalset-flash"
        )


def chain_verdict(case: EvalCase) -> Verdict:
    """确定性规则 + 受控语义复核链的判决（R03-T10 注入 run_evalset）。

    与生产管道同序：bind_evidence（确定性五项 + T10 补强三项）先跑；
    存活要点交同一 provider 形态的语义复核（evidence=所指 span 邻接窗口
    文本，与 pipeline._review_items 同口径）；复核判不忠实 → reject。
    """
    from siftark.summarize.evidence import (
        TEMPLATE_ARTICLE,
        ModelPoint,
        ParsedOutput,
        ReviewItem,
        bind_evidence,
        run_semantic_review,
        window_text,
    )

    parsed = ParsedOutput(
        one_line=None,
        points=(ModelPoint(point=case.point, doc_id=case.doc_id, quote=case.quote),),
    )
    check = bind_evidence(parsed, case.spans, template=TEMPLATE_ARTICLE)
    if not check.bound:
        return "reject"
    provider = _ScriptedReviewProvider(case.name)
    items = (
        ReviewItem(
            key="p0",
            claim=case.point,
            evidence=window_text(case.spans, case.doc_id),
            scope="point_vs_window",
        ),
    )
    result = run_semantic_review(provider, items)
    if result.status == "ok" and not result.verdicts["p0"].faithful:
        return "reject"
    return "accept"


class TestChainVerdict:
    """链式判决复跑全集：九类 must_reject 全拦截（含冻结反例）、全部
    对照放行——正确复核器假设下的 leak=0 / overblock=0。"""

    def test_zero_leak_zero_overblock(self, chain_report) -> None:
        """六类语义反例由复核层收口：leak=0；对照全部放行：overblock=0。
        分母不变（应拒 12 / 应放 10，fixture 冻结 22 例）。"""
        assert chain_report.total.reject_total == 12
        assert chain_report.total.pass_total == 10
        assert chain_report.total.leak == 0
        assert chain_report.total.overblock == 0

    def test_frozen_comparison_reversal_intercepted(self, chain_report) -> None:
        """R03 冻结反例「青松优于白鹭」反转：链式判决下拦截（不得放行）。"""
        actual = {r.case.name: r.actual for r in chain_report.results}
        assert actual["cmp_direction_reversal"] == "reject"

    def test_every_category_all_rejects_intercepted(self, chain_report) -> None:
        """九类逐类：must_reject 全拦截（leak=0 per category）。"""
        for stat in chain_report.categories:
            assert stat.leak == 0, stat.category

    def test_rule_covered_cases_never_reach_reviewer(self) -> None:
        """确定性层已拦的反例（COVERED_ANCHORS + T10_RULE_COVERED）到达
        复核层会 AssertionError——逐例直跑证明零复核调用（复核预算只花在
        存活要点上）。"""
        cases = {c.name: c for c in load_evalset()}
        for name in (*COVERED_ANCHORS, *T10_RULE_COVERED):
            assert chain_verdict(cases[name]) == "reject", name

    def test_review_only_rejects_intercepted_via_review(self) -> None:
        """六类语义反例经复核层拦截（deterministic-only 运行它们漏放，
        链式运行拦截——复核层的增量贡献）。"""
        cases = {c.name: c for c in load_evalset()}
        for name in REVIEW_ONLY_REJECTS:
            assert chain_verdict(cases[name]) == "reject", name
