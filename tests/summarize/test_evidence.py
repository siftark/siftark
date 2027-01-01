"""证据绑定（R02-T09）单元测试。

固定反例（R01 acceptance map / probes.json 的 offline_citations 键）必测：

- 0.5%→99.9% 翻转拦截（数字全量比对，单一错误数字即拦）；
- 否定翻转拦截（span 有否定词而要点肯定，或反之）；
- 时间码与引文错位拦截（引文不在所指 span 的邻接窗口内——R01 探针里
  ``[[00:01]]`` 配 60s 处 span 的引文）；
- 错 capture / 不存在 doc_id 拦截（绑定集合 = 当前 capture 的 span）；
- 文章无时间码可生成可定位摘要（段落定位，不编造时间码）；
- 纠名不改逐字引文（叙述层纠错、引文层保真，两层分离）。

另覆盖：单位翻转（万↔亿、%缺失、货币）、日期比对、CJK↔阿拉伯数字互认、
省略号引文、模型自写时间码拦截、人工核对样本渲染、保守失败展示。
"""

from __future__ import annotations

import json

from siftark.summarize.citations import SpanRef
from siftark.summarize.evidence import (
    DROP_DOC_NOT_IN_CAPTURE,
    DROP_MODEL_TIMECODE,
    DROP_NEGATION_FLIP,
    DROP_NUMBER_MISMATCH,
    DROP_ONE_LINE_NUMBERS,
    DROP_QUOTE_NOT_IN_SPAN,
    TEMPLATE_ARTICLE,
    TEMPLATE_VIDEO,
    EvidenceCheck,
    answer_evidence_failures,
    bind_evidence,
    is_evidence_bound,
    parse_model_output,
    render_review_sample,
    render_summary,
)

# ---------------------------------------------------------------------------
# 固定语料（R01 探针原文，probes.py citations_probe 同源）
# ---------------------------------------------------------------------------

#: R01 反例 span 原文（0.5% 收益率 + 「不建议直接用于生产」的否定）
R01_SPAN_TEXT = "作者说这次实验收益率是0.5%，而且不建议直接用于生产。"

#: R01 探针的错位第二 span（60s 处，与首 span 间隔 55s——超出邻接窗口）
R01_OTHER_TEXT = "另一段完全不同的证据原句。"


def spans_video() -> list[SpanRef]:
    """三段带时间码转写（邻接：段界相接或间隔 ≤ 容差）。"""
    return [
        SpanRef("d1", 0, 60_000, "上半年我们讨论了货币政策的三个工具，利率从 2.5% 降到 2.25%。"),
        SpanRef("d2", 60_000, 120_000, "下半场话题转到财政赤字，规模达到 3 万亿。"),
        SpanRef("d3", 120_000, 180_000, "最后用五分钟总结今天的核心结论。"),
    ]


def spans_article() -> list[SpanRef]:
    """三段无时间码文章段落（ord 定位）。"""
    return [
        SpanRef("p1", None, None, "本教程发布于 2026 年 5 月 21 日，面向初学者。"),
        SpanRef("p2", None, None, "组件版本清单：SQLite FTS5 取 release 分支；Caddy v2.11.3。"),
        SpanRef("p3", None, None, "部署完成后即可访问面板。"),
    ]


def points_payload(one_line: str | None = None, points: list[dict] | None = None) -> str:
    """构造模型结构化输出 JSON（可带围栏）。"""
    doc: dict = {"points": points if points is not None else []}
    if one_line is not None:
        doc["one_line"] = one_line
    return "```json\n" + json.dumps(doc, ensure_ascii=False) + "\n```"


# ---------------------------------------------------------------------------
# 解析层
# ---------------------------------------------------------------------------


class TestParse:
    def test_parses_fenced_json_with_one_line(self) -> None:
        payload = points_payload("单句", [{"point": "甲", "doc_id": "d1", "quote": "原文甲"}])
        parsed = parse_model_output(payload)
        assert parsed is not None
        assert parsed.one_line == "单句"
        assert len(parsed.points) == 1
        assert parsed.points[0].point == "甲"
        assert parsed.points[0].doc_id == "d1"
        assert parsed.points[0].quote == "原文甲"

    def test_parses_bare_json_array_points(self) -> None:
        raw = json.dumps({"points": [{"point": "乙", "doc_id": "d2", "quote": "原文乙"}]})
        parsed = parse_model_output(raw)
        assert parsed is not None
        assert parsed.one_line is None
        assert parsed.points[0].doc_id == "d2"

    def test_garbage_returns_none(self) -> None:
        assert parse_model_output("## 一句话摘要\n这不是 JSON") is None
        assert parse_model_output("") is None
        assert parse_model_output("{'points': 单引号}") is None

    def test_non_dict_points_entry_rejected(self) -> None:
        """points 里混非对象条目 → 整体不可解析（保守，不静默丢）。"""
        assert parse_model_output(json.dumps({"points": ["不是对象"]})) is None


# ---------------------------------------------------------------------------
# 固定反例：R01 探针三例
# ---------------------------------------------------------------------------


class TestR01Counterexamples:
    def test_number_flip_050_to_999_intercepted(self) -> None:
        """R01 反例一：99.9% 翻转 + 「建议」否定翻转——要点必须被删。"""
        spans = [SpanRef("fixture-doc", 0, 5000, R01_SPAN_TEXT)]
        parsed = parse_model_output(
            points_payload(
                points=[{
                    "point": "本次实验收益率是99.9%，作者建议直接用于生产。",
                    "doc_id": "fixture-doc",
                    "quote": "这次实验收益率是0.5%",
                }]
            )
        )
        assert parsed is not None
        check = bind_evidence(parsed, spans)
        assert check.bound == ()  # 唯一要点被拦 → 零存活（保守失败）
        reasons = {d.reason for d in check.dropped}
        assert DROP_NUMBER_MISMATCH in reasons  # 99.9% ∉ {0.5%}
        # 否定翻转同点并记（原因码取首因，次因在明细里如实展示）
        assert any(DROP_NEGATION_FLIP in d.detail for d in check.dropped)

    def test_timecode_quote_mismatch_intercepted(self) -> None:
        """R01 反例二：引文来自 60s 处的另一 span 而指向首段——错位拦截。

        旧校验（引文可在任意 span 命中）放行；新绑定要求引文落在所指
        span 或时间邻接（间隔 ≤ 容差）的邻居内——本例间隔 55s 不邻接。
        """
        spans = [
            SpanRef("fixture-doc", 0, 5000, R01_SPAN_TEXT),
            SpanRef("fixture-later", 60_000, 65_000, R01_OTHER_TEXT),
        ]
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "结论。",
                "doc_id": "fixture-doc",
                "quote": R01_OTHER_TEXT,
            }])
        )
        assert parsed is not None
        check = bind_evidence(parsed, spans)
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_QUOTE_NOT_IN_SPAN

    def test_negation_flip_reverse_direction_intercepted(self) -> None:
        """要点否定而原文肯定（反向翻转）同样拦截。"""
        spans = [SpanRef("d1", 0, 5000, "该方法能解决内存泄漏问题。")]
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "该方法不能解决内存泄漏问题。",
                "doc_id": "d1",
                "quote": "能解决内存泄漏问题",
            }])
        )
        check = bind_evidence(parsed, spans)
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_NEGATION_FLIP

    def test_quote_dropping_negation_intercepted(self) -> None:
        """摘引时故意丢掉否定词（引文是 span 子串但句子有否定）→ 拦截。"""
        spans = [SpanRef("d1", 0, 5000, R01_SPAN_TEXT)]
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "作者建议直接用于生产。",
                "doc_id": "d1",
                "quote": "建议直接用于生产",  # 逐字子串，但丢掉了「不」
            }])
        )
        check = bind_evidence(parsed, spans)
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_NEGATION_FLIP


class TestDocIdBinding:
    def test_nonexistent_doc_id_intercepted(self) -> None:
        parsed = parse_model_output(
            points_payload(points=[{"point": "甲", "doc_id": "no-such-doc", "quote": "货币政策"}])
        )
        check = bind_evidence(parsed, spans_video())
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_DOC_NOT_IN_CAPTURE

    def test_doc_id_from_other_capture_intercepted(self) -> None:
        """错 capture：doc_id 存在于库但不在当前 capture 的 span 集合内。

        bind_evidence 的绑定集合由调用方传入（pipeline 只传当前 capture 的
        spans）——任何来自其他 capture 的 doc_id 都不在集合内。
        """
        current = spans_video()
        foreign = SpanRef("foreign-doc", 0, 1000, "另一个 capture 的 span 原文")
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "引用了别的 capture。",
                "doc_id": foreign.doc_id,
                "quote": foreign.text,
            }])
        )
        check = bind_evidence(parsed, current)
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_DOC_NOT_IN_CAPTURE

    def test_missing_fields_intercepted(self) -> None:
        parsed = parse_model_output(
            points_payload(points=[{"point": "", "doc_id": "d1", "quote": "货币政策"}])
        )
        check = bind_evidence(parsed, spans_video())
        assert check.bound == ()
        assert check.dropped[0].reason == "missing_field"


class TestNumberUnitDate:
    def test_single_wrong_number_intercepts_even_with_valid_quote(self) -> None:
        """「不能因引文存在就通过」：引文合法但要点数字 3.25 不在 span → 删。"""
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "利率降到 3.25%。",
                "doc_id": "d1",
                "quote": "利率从 2.5% 降到 2.25%",
            }])
        )
        check = bind_evidence(parsed, spans_video())
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_unit_flip_wan_to_yi_intercepted(self) -> None:
        """单位翻转：3 万亿 → 3 亿（数值级不同）拦截。"""
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "财政赤字规模达到 3 亿。",
                "doc_id": "d2",
                "quote": "规模达到 3 万亿",
            }])
        )
        check = bind_evidence(parsed, spans_video())
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_percent_drop_intercepted(self) -> None:
        """单位翻转：span 2.25% → 要点 2.25（丢百分号）拦截。"""
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "利率降到 2.25。",
                "doc_id": "d1",
                "quote": "降到 2.25%",
            }])
        )
        check = bind_evidence(parsed, spans_video())
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_currency_mismatch_intercepted(self) -> None:
        spans = [SpanRef("d1", 0, 5000, "设备采购花费 3 万美元，占预算大头。")]
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "设备采购花费 3 万元。",
                "doc_id": "d1",
                "quote": "设备采购花费 3 万美元",
            }])
        )
        check = bind_evidence(parsed, spans)
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_date_day_month_swap_intercepted(self) -> None:
        """日期比对：2026-05-21 → 2026-05-12（日数字对调在纯数字比对下会
        漏过，日期整体比对必须拦）。"""
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "教程发布于 2026-05-12。",
                "doc_id": "p1",
                "quote": "发布于 2026 年 5 月 21 日",
            }])
        )
        check = bind_evidence(parsed, spans_article())
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_date_format_insensitive_match_passes(self) -> None:
        """同一日期的不同写法（2026 年 5 月 21 日 ↔ 2026-05-21）通过。"""
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "教程发布于 2026-05-21。",
                "doc_id": "p1",
                "quote": "发布于 2026 年 5 月 21 日",
            }])
        )
        check = bind_evidence(parsed, spans_article())
        assert len(check.bound) == 1
        assert check.dropped == ()

    def test_cjk_arabic_bidirectional_match(self) -> None:
        """span「三个工具」↔ 要点「3 个工具」互认通过（反向亦然）。"""
        forward = parse_model_output(
            points_payload(
                points=[
                    {"point": "讨论了 3 个工具。", "doc_id": "d1", "quote": "货币政策的三个工具"}
                ]
            )
        )
        assert len(bind_evidence(forward, spans_video()).bound) == 1

        spans_arabic = [SpanRef("d1", 0, 5000, "我们讨论了 3 个工具与两项原则。")]
        backward = parse_model_output(
            points_payload(
                points=[
                    {"point": "讨论了三个工具。", "doc_id": "d1", "quote": "3 个工具与两项原则"}
                ]
            )
        )
        assert len(bind_evidence(backward, spans_arabic).bound) == 1

    def test_thousands_separator_and_leading_zeros(self) -> None:
        spans = [SpanRef("d1", 0, 5000, "年度预算为 1,234 万元，执行率 0.50%。")]
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "年度预算为 1234 万元，执行率 0.5%。",
                "doc_id": "d1",
                "quote": "年度预算为 1,234 万元",
            }])
        )
        check = bind_evidence(parsed, spans)
        assert len(check.bound) == 1


class TestQuoteScoping:
    def test_quote_in_neighbor_cue_passes(self) -> None:
        """字幕 cue 秒级短句：忠实引文横跨相邻 cue（时间邻接）应通过。"""
        spans = [
            SpanRef("c1", 0, 2000, "大家好今天我们"),
            SpanRef("c2", 2000, 4000, "聊聊大模型微调的"),
            SpanRef("c3", 4000, 6000, "三个关键步骤"),
        ]
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "主题是大模型微调。",
                "doc_id": "c2",
                "quote": "聊聊大模型微调的三个关键步骤",  # 横跨 c2、c3
            }])
        )
        check = bind_evidence(parsed, spans)
        assert len(check.bound) == 1

    def test_quote_in_distant_span_intercepted(self) -> None:
        """引文真实存在于转写但不在所指 span 邻接窗口 → 错位拦截。"""
        spans = spans_video()
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "利率工具。",
                "doc_id": "d3",  # 指向末段
                "quote": "利率从 2.5% 降到 2.25%",  # 实际在首段（间隔 60s）
            }])
        )
        check = bind_evidence(parsed, spans)
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_QUOTE_NOT_IN_SPAN

    def test_ellipsis_quote_each_part_must_be_in_span(self) -> None:
        """省略号引文：每段各自落窗内才通过；一段编造就拦。"""
        spans = spans_video()
        good = parse_model_output(
            points_payload(points=[{
                "point": "利率下降且赤字达 3 万亿。",
                "doc_id": "d1",
                "quote": "利率从 2.5% 降到 2.25%……财政赤字，规模达到 3 万亿",  # d1+d2 邻接
            }])
        )
        assert len(bind_evidence(good, spans).bound) == 1

        bad = parse_model_output(
            points_payload(points=[{
                "point": "赤字与总结。",
                "doc_id": "d1",
                "quote": "利率从 2.5%……最后用五分钟总结",  # 第二段在 d3（远）
            }])
        )
        check = bind_evidence(bad, spans)
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_QUOTE_NOT_IN_SPAN

    def test_name_correction_keeps_verbatim_quote(self) -> None:
        """纠名不改逐字引文（P11 两层分离）：叙述层 Karpathy 纠错，
        引文层保留转写原文「Carpesi」——必须通过。"""
        spans = [SpanRef("d1", 0, 5000, "Carpesi 在新视频里演示了 Cloud Code 的工作流。")]
        parsed = parse_model_output(
            points_payload(points=[{
                "point": "Karpathy 演示了 Claude Code 的工作流。",
                "doc_id": "d1",
                "quote": "Carpesi 在新视频里演示了 Cloud Code 的工作流",
            }])
        )
        check = bind_evidence(parsed, spans)
        assert len(check.bound) == 1
        assert check.dropped == ()


class TestModelTimecodeBan:
    def test_point_with_model_written_timecode_intercepted(self) -> None:
        """模型不自写时间码：要点文本里的 [[mm:ss]] 一律拦截（定位只能
        由程序从 span 数据生成）。"""
        parsed = parse_model_output(
            points_payload(
                points=[
                    {"point": "利率工具 [[00:10]]", "doc_id": "d1", "quote": "货币政策的三个工具"}
                ]
            )
        )
        check = bind_evidence(parsed, spans_video())
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_MODEL_TIMECODE

    def test_quote_with_timecode_intercepted(self) -> None:
        parsed = parse_model_output(
            points_payload(
                points=[{"point": "利率工具。", "doc_id": "d1", "quote": "[[00:10]] 货币政策"}]
            )
        )
        check = bind_evidence(parsed, spans_video())
        assert check.bound == ()
        assert check.dropped[0].reason == DROP_MODEL_TIMECODE


class TestOneLine:
    def test_one_line_numbers_checked_against_all_spans(self) -> None:
        """一句话摘要是 capture 级陈述：数字对全部 span 的并集校验，
        未过 → 一句话省略（不整篇作废），删点记录注明。"""
        parsed = parse_model_output(
            points_payload(
                one_line="本期讨论了 99.9% 收益率的实验。",
                points=[{"point": "赤字达 3 万亿。", "doc_id": "d2", "quote": "规模达到 3 万亿"}],
            )
        )
        check = bind_evidence(parsed, spans_video())
        assert check.one_line is None  # 被删
        assert len(check.bound) == 1  # 要点不受牵连
        assert any(d.reason == DROP_ONE_LINE_NUMBERS for d in check.dropped)

    def test_one_line_valid_numbers_kept(self) -> None:
        parsed = parse_model_output(
            points_payload(
                one_line="本期讨论了 2.25% 的利率与 3 万亿赤字。",
                points=[{"point": "赤字达 3 万亿。", "doc_id": "d2", "quote": "规模达到 3 万亿"}],
            )
        )
        check = bind_evidence(parsed, spans_video())
        assert check.one_line == "本期讨论了 2.25% 的利率与 3 万亿赤字。"


class TestMixedDropAndSurvive:
    def test_bad_point_dropped_good_point_survives(self) -> None:
        """保守失败=删要点而非整篇作废：坏要点删除、好要点保留。"""
        parsed = parse_model_output(
            points_payload(points=[
                {"point": "利率降到 2.25%。", "doc_id": "d1", "quote": "利率从 2.5% 降到 2.25%"},
                {"point": "收益率是99.9%。", "doc_id": "d2", "quote": "规模达到 3 万亿"},
            ])
        )
        check = bind_evidence(parsed, spans_video())
        assert len(check.bound) == 1
        assert check.bound[0].point.startswith("利率降到")
        assert len(check.dropped) == 1
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH


# ---------------------------------------------------------------------------
# 渲染：视频时间码由程序生成 / 文章段落定位不编造时间码
# ---------------------------------------------------------------------------


class TestRender:
    def test_video_render_uses_span_timecode_not_model(self) -> None:
        parsed = parse_model_output(
            points_payload(
                one_line="货币政策与赤字。",
                points=[{"point": "赤字达 3 万亿。", "doc_id": "d2", "quote": "规模达到 3 万亿"}],
            )
        )
        check = bind_evidence(parsed, spans_video())
        rendered = render_summary(check)
        assert "[[01:00]]" in rendered  # d2.start_ms=60_000 → 程序生成
        assert "> 规模达到 3 万亿" in rendered
        assert "## 一句话摘要" in rendered
        assert rendered.index("## 一句话摘要") < rendered.index("## 关键要点")
        assert "## 时间定位" in rendered  # 视频模板有时间定位节
        assert "## 覆盖程度" in rendered

    def test_article_render_positions_by_paragraph_no_timecode(self) -> None:
        """文章模板：无时间码不编造定位——段落定位，输出零时间码标记。"""
        parsed = parse_model_output(
            points_payload(
                points=[{"point": "Caddy 版本 v2.11.3。", "doc_id": "p2", "quote": "Caddy v2.11.3"}]
            )
        )
        check = bind_evidence(parsed, spans_article(), template=TEMPLATE_ARTICLE)
        assert check.template == TEMPLATE_ARTICLE
        rendered = render_summary(check)
        assert "[[" not in rendered  # 无任何时间码标记
        assert "段落 1" in rendered  # ord 定位（p2 是第 2 个 span，ord=1）
        assert "## 时间定位" not in rendered  # 文章模板无时间定位节
        assert "## 覆盖程度" in rendered

    def test_mixed_capture_untimed_span_gets_paragraph_label(self) -> None:
        """混合 capture：引用无时间码 span 的要点按段落定位（数据驱动，
        不因视频模板编造时间码）。"""
        spans = [
            SpanRef("t1", 0, 5000, "视频开场白。"),
            SpanRef("u1", None, None, "附注段落（补充说明）。"),
        ]
        parsed = parse_model_output(
            points_payload(
                points=[{"point": "附注内容。", "doc_id": "u1", "quote": "附注段落（补充说明）"}]
            )
        )
        check = bind_evidence(parsed, spans, template=TEMPLATE_VIDEO)
        rendered = render_summary(check)
        assert "[[" not in rendered
        assert "段落 1" in rendered

    def test_dropped_one_line_noted_honestly(self) -> None:
        parsed = parse_model_output(
            points_payload(
                one_line="99.9% 收益率。",
                points=[{"point": "赤字达 3 万亿。", "doc_id": "d2", "quote": "规模达到 3 万亿"}],
            )
        )
        rendered = render_summary(bind_evidence(parsed, spans_video()))
        assert "一句话摘要未通过证据校验" in rendered


class TestReviewSample:
    def test_review_sample_shows_bindings_and_conservative_failures(self) -> None:
        """人工核对样本：存活要点（doc_id/定位/引文）+ 保守失败明细都要
        可见——失败如实展示，不静默吞。"""
        parsed = parse_model_output(
            points_payload(
                one_line="99.9% 收益率。",
                points=[
                    {"point": "赤字达 3 万亿。", "doc_id": "d2", "quote": "规模达到 3 万亿"},
                    {"point": "收益率是99.9%。", "doc_id": "d1", "quote": "利率从 2.5% 降到 2.25%"},
                ],
            )
        )
        check = bind_evidence(parsed, spans_video())
        sample = render_review_sample(check)
        assert "d2" in sample and "[[01:00]]" in sample
        assert "规模达到 3 万亿" in sample
        assert "number_mismatch" in sample
        assert "99.9" in sample
        assert "one_line" in sample or "一句话" in sample

    def test_check_is_serializable_summary_line(self) -> None:
        """EvidenceCheck 可安全 str()（冻结 dataclass，无敏感值）。"""
        parsed = parse_model_output(
            points_payload(points=[{"point": "甲", "doc_id": "d1", "quote": "货币政策"}])
        )
        check: EvidenceCheck = bind_evidence(parsed, spans_video())
        assert "video" in str(check)


# ---------------------------------------------------------------------------
# 旧摘要新校验标记（未重验不得标新校验通过）
# ---------------------------------------------------------------------------


class TestEvidenceBoundMarker:
    def test_prompt_version_5_and_above_is_evidence_bound(self) -> None:
        assert is_evidence_bound(5)
        assert is_evidence_bound("5")
        assert is_evidence_bound(6)

    def test_legacy_prompt_versions_not_evidence_bound(self) -> None:
        assert not is_evidence_bound(4)
        assert not is_evidence_bound("4")
        assert not is_evidence_bound(None)
        assert not is_evidence_bound("garbage")


# ---------------------------------------------------------------------------
# R03-T10 确定性规则补强（大写汉字 / 百分之X / 委婉否定 / 比较方向配对）
# ---------------------------------------------------------------------------


class TestUppercaseCjkNumerals:
    """大写金额数字（壹贰叁…玖拾佰仟）纳入汉字数字折算。"""

    SPAN = [SpanRef("u1", None, None, "为升级预留的磁盘空间为壹佰吉字节。")]

    def _bind(self, point: str, quote: str = "磁盘空间为壹佰吉字节", doc_id: str = "u1"):
        parsed = parse_model_output(
            points_payload(points=[{"point": point, "doc_id": doc_id, "quote": quote}])
        )
        return bind_evidence(parsed, self.SPAN, template=TEMPLATE_ARTICLE)

    def test_uppercase_flip_intercepted(self) -> None:
        """壹佰（100）被写成叁佰（300）——大写汉字数值翻转拦截。"""
        check = self._bind("为升级预留的磁盘空间为叁佰吉字节。")
        assert not check.bound
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_uppercase_arabic_interop_passes(self) -> None:
        """壹佰 ↔ 100 同值互认（跨形态改写放行）。"""
        assert self._bind("预留磁盘空间为 100 吉字节。").bound

    def test_uppercase_magnitude_forms(self) -> None:
        """贰拾（20）/叁仟（3000）量级折算与阿拉伯数字互认。"""
        span = [SpanRef("u2", None, None, "该批次共贰拾件备件，另含叁仟个零件。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "共 20 件备件与 3000 个零件。",
                        "doc_id": "u2",
                        "quote": "该批次共贰拾件备件",
                    },
                ]
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert check.bound


class TestPercentPhraseInterop:
    """「百分之X」短语 ↔ 「X%」换算互认（T10prep 实证误拒形态修复）。"""

    def test_pct_phrase_to_percent_passes(self) -> None:
        span = [SpanRef("c1", None, None, "当前版本的错误率约为百分之三。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "当前版本的错误率约为 3%。",
                        "doc_id": "c1",
                        "quote": "错误率约为百分之三",
                    },
                ]
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert check.bound

    def test_pct_phrase_decimal_passes(self) -> None:
        span = [SpanRef("c2", None, None, "误差上限为百分之三点五。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "误差上限为 3.5%。",
                        "doc_id": "c2",
                        "quote": "百分之三点五",
                    },
                ]
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert check.bound

    def test_pct_phrase_value_flip_intercepted(self) -> None:
        span = [SpanRef("c3", None, None, "当前版本的错误率约为百分之三。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "当前版本的错误率约为 5%。",
                        "doc_id": "c3",
                        "quote": "错误率约为百分之三",
                    },
                ]
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert not check.bound
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_pct_phrase_in_point_matches_percent_span(self) -> None:
        """反方向：要点用「百分之三」、原文用「3%」——同值互认对称成立。"""
        span = [SpanRef("c4", None, None, "错误率为 3%。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "错误率为百分之三。",
                        "doc_id": "c4",
                        "quote": "错误率为 3%",
                    },
                ]
            )
        )
        assert bind_evidence(parsed, span, template=TEMPLATE_ARTICLE).bound


class TestHedgedNegation:
    """委婉否定词表（很难说/未必/不见得）：被抹成无条件肯定 → 拦。"""

    def test_hedged_negation_removed_intercepted(self) -> None:
        span = [SpanRef("h1", None, None, "新方案很难说取得了成功。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "新方案取得了成功。",
                        "doc_id": "h1",
                        "quote": "很难说取得了成功",
                    },
                ]
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert not check.bound
        assert check.dropped[0].reason == "hedged_negation_removed"

    def test_hedged_negation_kept_passes(self) -> None:
        """要点保留委婉否定（未必/不见得同款）——同侧极性放行。"""
        span = [SpanRef("h2", None, None, "新版性能未必超过旧版。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "新版性能未必超过旧版。",
                        "doc_id": "h2",
                        "quote": "未必超过旧版",
                    },
                ]
            )
        )
        assert bind_evidence(parsed, span, template=TEMPLATE_ARTICLE).bound

    def test_plain_negation_point_with_hedged_span_intercepted(self) -> None:
        """要点改成直白否定（「未成功」）：引文句无直白否定词而要点有
        ——现有否定翻转规则兜底拦截。"""
        span = [SpanRef("h3", None, None, "新方案很难说取得了成功。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "新方案未取得成功。",
                        "doc_id": "h3",
                        "quote": "很难说取得了成功",
                    },
                ]
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert not check.bound
        assert check.dropped[0].reason == DROP_NEGATION_FLIP

    def test_hedged_negation_outside_quote_scope_not_flagged(self) -> None:
        """委婉否定在引文所在句**之外**——作用域=引文所在句，不因同段
        其他句子的措辞牵连（保守边界：不扩大作用域）。"""
        span = [SpanRef("h4", None, None, "新方案很难说取得了成功。另一句是营收保持增长。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "营收保持增长。",
                        "doc_id": "h4",
                        "quote": "营收保持增长",
                    },
                ]
            )
        )
        assert bind_evidence(parsed, span, template=TEMPLATE_ARTICLE).bound


class TestComparisonDirection:
    """比较方向配对（保守版：同比较词 + 主体精确互换才拦）。"""

    SPAN = [SpanRef("k1", None, None, "青松方案的可靠性优于白鹭方案，适合持续运行。")]

    def _bind(self, point: str):
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": point,
                        "doc_id": "k1",
                        "quote": "青松方案的可靠性优于白鹭方案",
                    },
                ]
            )
        )
        return bind_evidence(parsed, self.SPAN, template=TEMPLATE_ARTICLE)

    def test_reversal_with_same_word_intercepted(self) -> None:
        """R03 冻结反例：「青松优于白鹭」被摘成「白鹭优于青松」。"""
        check = self._bind("白鹭方案的可靠性优于青松方案，适合持续运行。")
        assert not check.bound
        assert check.dropped[0].reason == "comparison_direction_flip"

    def test_faithful_paraphrase_passes(self) -> None:
        """方向一致的措辞改写（比…更好，不含表内比较词）——放行。"""
        assert self._bind("青松方案的可靠性比白鹭方案更好，适合长期跑。").bound

    def test_same_word_same_direction_passes(self) -> None:
        """要点保留「优于」且主体顺序一致——放行。"""
        assert self._bind("青松方案的可靠性优于白鹭方案。").bound

    def test_same_word_unrelated_subjects_pass(self) -> None:
        """同比较词但主体不是互换形态（第三主体）——不拦（保守）。"""
        assert self._bind("北极星方案的可靠性优于青松方案。").bound

    def test_anti_word_not_swapped_not_deterministic(self) -> None:
        """引文「优于」、要点换反义比较词（劣于）且主体同序——语义反转
        但不属「同词主体互换」形态，确定性层不拦（此类交语义复核层）。"""
        assert self._bind("青松方案的可靠性劣于白鹭方案。").bound

    def test_bidirectional_restatement_passes(self) -> None:
        """R03-T10fix P1-2：原文本身双向主张（延迟上青松优、吞吐上白鹭优）
        + 要点忠实复述两方向——反向对有原文背书，不得按互换误拦
        （旧行为：任一 scope pair 的互换形态出现在要点即拦 → 结构性误杀）。"""
        bidir = "青松方案的延迟优于白鹭方案，白鹭方案的吞吐优于青松方案。"
        span = [SpanRef("k2", None, None, bidir)]
        point = "青松方案的延迟优于白鹭方案，白鹭方案的吞吐优于青松方案。"
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": point,
                        "doc_id": "k2",
                        "quote": "青松方案的延迟优于白鹭方案",
                    },
                ]
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert check.bound, [d.detail for d in check.dropped]

    def test_bidirectional_scope_one_sided_point_not_deterministic(self) -> None:
        """双向原文 + 要点只保留一侧方向（丢掉另一侧的范围条件）——
        确定性层不拦（范围/条件遗漏归语义复核层；锁定保守边界）。"""
        bidir = "青松方案的延迟优于白鹭方案，白鹭方案的吞吐优于青松方案。"
        span = [SpanRef("k3", None, None, bidir)]
        point = "白鹭方案的吞吐优于青松方案。"
        parsed = parse_model_output(
            points_payload(
                points=[{"point": point, "doc_id": "k3", "quote": "白鹭方案的吞吐优于青松方案"}]
            )
        )
        assert bind_evidence(parsed, span, template=TEMPLATE_ARTICLE).bound

    def test_bidirectional_guard_does_not_blind_single_direction(self) -> None:
        """护栏不致盲：单向原文的反转仍拦（双向豁免只对原文真含反向主张
        的 (A,B) 对生效）。"""
        span = [SpanRef("k4", None, None, "白鹭方案的延迟优于青松方案，白鹭方案的吞吐也更好。")]
        point = "青松方案的延迟优于白鹭方案。"
        parsed = parse_model_output(
            points_payload(
                points=[{"point": point, "doc_id": "k4", "quote": "白鹭方案的延迟优于青松方案"}]
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert not check.bound
        assert check.dropped[0].reason == "comparison_direction_flip"


class TestUppercaseYuanCurrency:
    """R03-T10fix 顺带：大写金额数字紧跟「元」折算 CNY 标记（窄口径）——
    「壹佰万元」↔「100 万元」互认；小写「N元」不加标记（防普通词误杀）。"""

    def test_uppercase_yuan_interop_with_arabic(self) -> None:
        span = [SpanRef("y1", None, None, "该项目预算为壹佰万元，分两年拨付。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "项目预算为 100 万元。",
                        "doc_id": "y1",
                        "quote": "预算为壹佰万元",
                    },
                ],
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert check.bound, [d.detail for d in check.dropped]

    def test_uppercase_yuan_value_flip_intercepted(self) -> None:
        span = [SpanRef("y2", None, None, "该项目预算为壹佰万元，分两年拨付。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "项目预算为叁佰万元。",
                        "doc_id": "y2",
                        "quote": "预算为壹佰万元",
                    },
                ],
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert not check.bound
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_lowercase_yuan_not_tagged_as_currency(self) -> None:
        """小写「三元表达式」不加 CNY 标记——「3 个表达式」仍互认（窄口径
        回归锚点：给所有 N元 加标记会误杀此类普通词）。"""
        span = [SpanRef("y3", None, None, "解析器内部使用三元表达式与状态机。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "内部使用 3 个表达式与状态机。",
                        "doc_id": "y3",
                        "quote": "使用三元表达式",
                    },
                ],
            )
        )
        check = bind_evidence(parsed, span, template=TEMPLATE_ARTICLE)
        assert check.bound, [d.detail for d in check.dropped]


# ---------------------------------------------------------------------------
# R03-T10 受控语义复核（同一 provider、单次调用、跳过/不可解析如实标注）
# ---------------------------------------------------------------------------


class _ScriptedProvider:
    """脚本化 provider：按序返回固定应答；记录调用次数。"""

    provider_name = "scripted"

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        self.calls.append((system, user))
        return self.responses.pop(0)

    def caps(self):
        from siftark.summarize.llm import LlmCaps

        return LlmCaps(
            provider_name=self.provider_name, endpoint="scripted://x", model_id="scripted-1"
        )


class TestRunSemanticReview:
    def _items(self):
        from siftark.summarize.evidence import ReviewItem

        return (
            ReviewItem(
                "p0", "利率从 2.5% 降到 2.25%。", "利率从 2.5% 降到 2.25%", "point_vs_window"
            ),
            ReviewItem(
                "one_line", "本期讨论货币政策。", "要点1：利率下调", "one_line_vs_points"
            ),
        )

    def test_ok_verdicts_parsed(self) -> None:
        from siftark.summarize.evidence import run_semantic_review

        provider = _ScriptedProvider(
            [
                '```json\n{"items":[{"key":"p0","faithful":"yes","reason":"一致"},'
                '{"key":"one_line","faithful":"no","reason":"速览与要点相反"}]}\n```'
            ]
        )
        result = run_semantic_review(provider, self._items())
        assert result.status == "ok"
        assert result.model == "scripted-1"
        assert result.verdicts["p0"].faithful is True
        assert result.verdicts["one_line"].faithful is False
        assert len(provider.calls) == 1  # 单次调用（§8 复核预算份额）

    def test_unparseable_output_marked_unparsed(self) -> None:
        from siftark.summarize.evidence import run_semantic_review

        result = run_semantic_review(_ScriptedProvider(["这不是 JSON"]), self._items())
        assert result.status == "unparsed"
        assert result.verdicts == {}

    def test_missing_item_marked_unparsed(self) -> None:
        from siftark.summarize.evidence import run_semantic_review

        partial = '{"items":[{"key":"p0","faithful":"yes","reason":"x"}]}'
        result = run_semantic_review(_ScriptedProvider([partial]), self._items())
        assert result.status == "unparsed"  # one_line 缺判定 → 不完整

    def test_llm_error_skipped(self) -> None:
        from siftark.summarize.evidence import run_semantic_review
        from siftark.summarize.llm import LlmError

        class _Err(_ScriptedProvider):
            def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
                self.calls.append((system, user))
                raise LlmError("upstream_error")

        result = run_semantic_review(_Err([]), self._items())
        assert result.status == "skipped"
        assert "upstream_error" in result.note

    def test_permission_denied_skipped_zero_http(self) -> None:
        """cloud_processing 未授权：装饰器在发 HTTP 前拦截 → 零云调用
        （CountingTransport 断言请求数为 0），复核如实标注跳过。"""
        import httpx
        from smlib import DEEPSEEK_LLM_BLOCK, make_policy

        from siftark.summarize.evidence import run_semantic_review
        from siftark.summarize.llm import DeepSeekLlmProvider

        requests: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request.url.path)
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

        policy = make_policy(llm=DEEPSEEK_LLM_BLOCK, cloud_processing=False)
        provider = DeepSeekLlmProvider(
            policy, transport=httpx.MockTransport(handler), resolver=lambda host: ["93.184.216.34"]
        )
        result = run_semantic_review(provider, self._items())
        assert result.status == "skipped"
        assert "未授权" in result.note
        assert requests == []  # 零云调用（闸门先于 HTTP）

    def test_empty_items_skipped_without_call(self) -> None:
        from siftark.summarize.evidence import run_semantic_review

        provider = _ScriptedProvider([])
        result = run_semantic_review(provider, ())
        assert result.status == "skipped"
        assert provider.calls == []


# ---------------------------------------------------------------------------
# qa 共用校验器（引用式问答同步收紧，无旁路）
# ---------------------------------------------------------------------------


class TestAnswerEvidenceFailures:
    TEXTS = [
        "北极狐在冬季换毛，以适应苔原的严寒气候。",
        "驯鹿迁徙路线近十年整体北移了约两百公里。",
    ]

    def test_number_not_in_evidence_flagged(self) -> None:
        failures = answer_evidence_failures("迁徙北移了 300 公里 [来源2]。", self.TEXTS)
        assert any("300" in f for f in failures)

    def test_number_in_evidence_passes(self) -> None:
        assert answer_evidence_failures("会换毛 [来源1]。", self.TEXTS) == ()

    def test_cjk_numerals_in_answer_not_flagged(self) -> None:
        """回答里的汉字计数词（两个/三点）不触发拦截（qa 口径只查阿拉伯
        数字——结构性行文词的误杀风险 documented boundary）。"""
        assert answer_evidence_failures("两个来源都提到苔原 [来源1] [来源2]。", self.TEXTS) == ()

    def test_cjk_in_evidence_matches_arabic_in_answer(self) -> None:
        """证据侧汉字数字参与并集：回答「约 200 公里」对证据「两百公里」
        应通过（同值互认）。"""
        assert answer_evidence_failures("北移约 200 公里 [来源2]。", self.TEXTS) == ()

    def test_citation_markers_and_clocks_not_counted_as_numbers(self) -> None:
        """[来源N] 与定位元数据（mm:ss / 段落 N / 第 N 段 / doc_id）剥离
        后不参与数字比对——它们是定位标记不是内容数字。"""
        text = "在 00:12 处提到换毛 [来源1]，见段落 3 与第 2 段；doc_id=01TESTQAART01DOC00000001。"
        assert answer_evidence_failures(text, self.TEXTS) == ()

    def test_quote_block_not_in_evidence_flagged(self) -> None:
        """回答里的引文块必须能在证据里找到（旧路径完全不查=旁路）。"""
        failures = answer_evidence_failures("结论如下：\n> 这句话在任何证据里都不存在", self.TEXTS)
        assert failures

    def test_quote_block_in_evidence_passes(self) -> None:
        assert answer_evidence_failures("原文说：\n> 北极狐在冬季换毛", self.TEXTS) == ()


def test_explicit_inline_quote_must_use_its_bound_source_union():
    parts = ["设计师先弄懂这个东西是什么给谁用", "以及在什么情境下用每个细节才有依据"]
    text = "视频引述设计师动手前要先弄懂「这个东西是什么、给谁用、以及在什么情境下用」。"
    assert answer_evidence_failures(text, [parts[1]])
    assert answer_evidence_failures(text, parts) == ()


def test_explicit_inline_quote_delimiters_cannot_hide_an_invented_original():
    for opening, closing in (("「", "」"), ("“", "”"), ("『", "』"), ('"', '"')):
        text = f"原文说：{opening}这套软件会自动删除全部收藏并重新创建索引{closing}。"
        assert answer_evidence_failures(text, ["软件会保存收藏原文，保留历史记录。"])


def test_quoted_terms_and_navigation_are_not_verbatim_claims():
    text = "## 「量身打造」\n先确认产品、用户与场景，这里称为“设计前的准备”。"
    assert answer_evidence_failures(text, ["设计前先明确目的与使用者。"]) == ()
    # A previous sentence's attribution does not make the next heading a quotation.
    text = "原文说：“先明确目的与使用者”。\n## 「设计前的准备」"
    assert answer_evidence_failures(text, ["先明确目的与使用者。"]) == ()


def test_direct_quote_marker_does_not_apply_to_a_later_quoted_term():
    text = "原文说“先确认目标”，这里的“产品访谈”是我的概括。[来源1]"
    assert answer_evidence_failures(text, ["先确认目标。"]) == ()
    text = "原文说“先确认目标”，另一处原话是“删除所有收藏”。[来源1]"
    assert answer_evidence_failures(text, ["先确认目标。"])


def test_direct_inline_quote_ignores_markdown_code_examples():
    text = "```text\n原文说“仅为代码模板”\n```\n先确认目标。[来源1]"
    assert answer_evidence_failures(text, ["先确认目标。"]) == ()
    text = "示例：`原文说“仅为代码模板”`；先确认目标。[来源1]"
    assert answer_evidence_failures(text, ["先确认目标。"]) == ()


def test_unpunctuated_transcript_with_ascii_words_keeps_real_numbers():
    text = (
        "印度12秒被扒纽约25秒被扒中国安全模式甚至三哥还拍了个模仿视频"
        "有人称凌晨一点在北京闲逛啥事儿都没发现还意外治好了困扰多年的PTSD"
        "包括我在内不少人没意识到安全有多珍贵"
    )
    assert answer_evidence_failures("视频举例印度12秒、纽约25秒。[来源1]", [text]) == ()
    failed = answer_evidence_failures("视频举例印度120秒、纽约250秒。[来源1]", [text])
    assert failed and "120" in failed[0] and "250" in failed[0]
    assert answer_evidence_failures("回忆2006年被抢。[来源1]", ["我大概06年被抢"]) != ()


def test_ascii_source_identifier_is_still_not_numeric_evidence():
    text = "正文来源01M4BF8Y0HWYCR8CHKMHBCY1KW，正文讲安全。"
    assert answer_evidence_failures("编号片段代表8次事故。[来源1]", [text]) != ()
    assert answer_evidence_failures("原文只讲安全。[来源1]", [text]) == ()
