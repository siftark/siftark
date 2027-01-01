"""引文校验单元测试（P2-S1 核心）：时间码 / 引文块 / 归一化 / 数字抽查。

Q05 语义：摘要包含原文没有的引文 → 校验失败（ok=False），不作为完成版本。
"""

from __future__ import annotations

from siftark.summarize.citations import (
    MIN_QUOTE_SUBSTR_CHARS,
    NUMBER_WARNING_THRESHOLD,
    SpanRef,
    check_citations,
    extract_quote_blocks,
    extract_timecodes,
    format_citation_timecode,
)

SPANS = [
    SpanRef("d1", 0, 60_000, "上半年我们讨论了货币政策的三个工具，利率从 2.5% 降到 2.25%。"),
    SpanRef("d2", 60_000, 120_000, "下半场话题转到财政赤字，规模达到 3 万亿。"),
    SpanRef("d3", 120_000, 180_000, "最后用五分钟总结今天的核心结论。"),
]


class TestParsers:
    def test_rendered_timecodes_round_trip_at_the_hour(self) -> None:
        for ms, expected in ((999, "00:00"), (3_599_999, "59:59"), (3_600_001, "1:00:00")):
            assert format_citation_timecode(ms) == expected
            marker = f"[[{expected}]]"
            assert extract_timecodes(marker) == [(marker, (ms // 1000) * 1000)]

    def test_extract_timecodes(self) -> None:
        assert extract_timecodes("要点 [[00:30]] 与 [[12:34]]") == [
            ("[[00:30]]", 30_000),
            ("[[12:34]]", 754_000),
        ]

    def test_extract_timecodes_with_hours(self) -> None:
        assert extract_timecodes("[[1:02:03]]") == [("[[1:02:03]]", 3_723_000)]

    def test_malformed_timecode_not_recognized(self) -> None:
        assert extract_timecodes("[[1:2:3]] [00:30") == []

    def test_extract_quote_blocks_merges_consecutive_lines(self) -> None:
        text = "前言\n> 第一行引文\n> 第二行引文\n中间\n> 另一块"
        assert extract_quote_blocks(text) == ["第一行引文 第二行引文", "另一块"]

    def test_quote_block_strips_inline_timecode_marks(self) -> None:
        # 模型常把时间码缀在引文尾：剥掉后引文才与 span 文本同口径
        assert extract_quote_blocks("> 原句内容 [[00:10]]") == ["原句内容"]


class TestAllValid:
    def test_every_citation_maps_then_ok(self) -> None:
        summary = (
            "## 一句话摘要\n讨论货币政策。\n\n"
            "> 利率从 2.5% 降到 2.25% [[00:10]]\n\n"
            "- 赤字规模 [[01:30]]\n- 总结 [[02:00]]"
        )
        check = check_citations(summary, SPANS)
        assert check.ok
        assert check.citations_total == 4
        assert check.citations_valid == 4
        assert check.failures == ()
        assert check.number_warnings == ()

    def test_boundary_timecode_maps_at_span_edges(self) -> None:
        # [[01:00]] = 60000ms：span1 结束 = span2 开始（边界包含）
        assert check_citations("要点 [[01:00]]", SPANS).ok

    def test_tolerance_within_three_seconds(self) -> None:
        # 61000ms 距 span1 结束（60000）1 秒 → 容差命中
        assert check_citations("要点 [[01:01]]", SPANS).ok
        # 123500ms 距 span3 开始（120000）3.5 秒 → 容差外... 但 span3 包含
        # 123500（120000 ≤ t ≤ 180000）→ 严格包含命中
        assert check_citations("要点 [[02:03]]", SPANS).ok


class TestTimecodeFailures:
    def test_timecode_beyond_all_spans_voids(self) -> None:
        check = check_citations("外部专家观点 [[88:00]]", SPANS)
        assert not check.ok
        assert check.citations_total == 1
        assert check.citations_valid == 0
        assert len(check.failures) == 1
        assert "[[88:00]]" in check.failures[0]

    def test_timecode_just_outside_tolerance_voids(self) -> None:
        # 带缝 spans（60s–70s 空档）：65000ms 距两侧边界各 5 秒 → 容差外
        gapped = [
            SpanRef("g1", 0, 60_000, "第一段。"),
            SpanRef("g2", 70_000, 120_000, "第二段。"),
        ]
        check = check_citations("要点 [[01:05]]", gapped)
        assert not check.ok

    def test_spans_without_timestamps_cannot_map_timecodes(self) -> None:
        article = [SpanRef("a1", None, None, "一段没有时间戳的文章段落。")]
        check = check_citations("要点 [[00:10]]", article)
        assert not check.ok
        assert "timecode" in check.failures[0]

    def test_one_bad_timecode_voids_whole_summary(self) -> None:
        summary = "> 利率从 2.5% 降到 2.25%\n- 合法要点 [[00:20]]\n- 非法 [[77:00]]"
        check = check_citations(summary, SPANS)
        assert not check.ok
        assert check.citations_valid == 2
        assert check.citations_total == 3


class TestQuoteFailures:
    def test_fabricated_quote_voids_q05(self) -> None:
        check = check_citations("> 这段话在任何转写段里都不存在 [[00:10]]", SPANS)
        assert not check.ok
        assert check.citations_valid == 1  # 时间码本身合法
        assert check.citations_total == 2
        assert "quote" in check.failures[0]

    def test_quote_similar_below_threshold_voids(self) -> None:
        # 与 span 原句差异明显（相似度 < 0.9）→ 视为编造
        quote = "> 上半年我们讨论了财政政策的九个工具，税率从 7.5% 升到 8.25%"
        assert not check_citations(quote, SPANS).ok


class TestShortQuoteGate:
    """I2：短引文最小长度门槛（子串直通关闭 + 单字引文直接无效）。"""

    def test_threshold_constant(self) -> None:
        assert MIN_QUOTE_SUBSTR_CHARS == 6  # 对齐 merge.MIN_DEDUP_MATCH_CHARS

    def test_single_char_quote_invalid_voids(self) -> None:
        # 「> 好」：归一化后 1 字——映射到任何 span 都无意义 → 直接无效
        check = check_citations("> 好 [[00:10]]", SPANS)
        assert not check.ok
        assert check.citations_total == 2
        assert check.citations_valid == 1  # 只有时间码合法
        assert "quote" in check.failures[0]

    def test_short_quote_in_span_still_not_shortcut(self) -> None:
        # 2–5 字短引文即便真是 span 子串也不走子串直通（短串无甄别力，
        # fail-closed）：滑窗对 w<6 的窗口带 padding 余量，达不到 0.9 阈值
        # → 无效 → 作废。摘想要过校验，引文须 ≥6 个归一化字符。
        check = check_citations("> 货币政策 [[00:10]]", SPANS)
        assert not check.ok
        assert check.citations_valid == 1

    def test_six_char_genuine_quote_passes(self) -> None:
        # 6 字（归一化）真引文：子串直通恢复，正常通过
        summary = "> 货币政策的三个 [[00:10]]"
        check = check_citations(summary, SPANS)
        assert check.ok
        assert check.citations_total == 2
        assert check.citations_valid == 2


class TestAdjacentSpanJoin:
    """跨 span 连续引文匹配（P01 复验补强：字幕 cue 是秒级短句）。

    按序拼接全文的**连续**子串（span1 尾接 span2 头…任意长，原文逐字）
    → 命中；跳字省略 / 跳序 → 仍作废（子串命中天然连续，省略式引文须用
    ``…`` 显式分段，段内各自映射）。fail-closed 方向不变。
    """

    def test_contiguous_join_of_two_spans_passes(self) -> None:
        quote = "> 利率从 2.5% 降到 2.25%。下半场话题转到财政赤字"
        assert check_citations(quote, SPANS).ok

    def test_contiguous_join_of_all_spans_passes(self) -> None:
        # 横跨全部 span 的连续长引文（LLM 实测形态：一次引 6-9 个 cue）
        quote = (
            "> 上半年我们讨论了货币政策的三个工具，利率从 2.5% 降到 2.25%。"
            "下半场话题转到财政赤字，规模达到 3 万亿。最后用五分钟总结今天的核心结论。"
        )
        assert check_citations(quote, SPANS).ok

    def test_join_with_mid_elision_but_no_ellipsis_voids(self) -> None:
        # 段内跳字省略（span1 头 + span2 头，中间内容被省）且未用 … 分段
        # → 不是任何连续原文 → 作废
        quote = "> 上半年我们讨论了货币政策的三个工具 下半场话题转到财政赤字"
        assert not check_citations(quote, SPANS).ok

    def test_mid_elision_with_ellipsis_marks_passes(self) -> None:
        # 同上省略，但用 … 显式分段：每段各自是单 span 子串 → 通过
        quote = "> 上半年我们讨论了货币政策的三个工具…下半场话题转到财政赤字"
        assert check_citations(quote, SPANS).ok

    def test_reversed_order_join_voids(self) -> None:
        # 跳序拼接：d2 尾 + d1 头在原文里不连续 → 作废
        quote = "> 规模达到 3 万亿。利率从 2.5% 降到 2.25%"
        assert not check_citations(quote, SPANS).ok


class TestNormalization:
    def test_whitespace_and_punctuation_differences_still_hit(self) -> None:
        # 与 span 原句同字，仅空白与标点不同（转写标点不可靠的口径）
        summary = "> 利率 从  2.5%、降到 2.25%！"
        assert check_citations(summary, SPANS).ok

    def test_quote_head_missing_still_hits_by_similarity(self) -> None:
        # 摘要省略了原句开头（相似度兜底路径）：与 span 原句差异仅缺头部
        summary = "> 三个工具，利率从 2.5% 降到 2.25%。"
        assert check_citations(summary, SPANS).ok

    def test_full_width_vs_half_width_digits(self) -> None:
        # 全角数字归一化后与半角 span 命中（isalnum 保留 + lower 不改数字；
        # 全角 ２.５ 的码位是 alnum，与半角 2.5 不同字符——不命中属如实失败，
        # 这里断言的是半角改排空白仍命中）
        summary = "> 利率从 2.5% 降到 2.25% 。"
        assert check_citations(summary, SPANS).ok

    def test_contiguous_cross_span_quote_now_maps(self) -> None:
        # 设计变更（P01 复验补强）：span1 尾 + span2 头的**连续**拼接原文
        # 由相邻段拼接窗口命中——字幕 cue 秒级短句下，忠实引文天然横跨
        # 相邻 cue。跳序/省略式跨段仍 fail-closed（见 TestAdjacentSpanJoin）。
        summary = "> 货币政策的三个工具，利率从 2.5% 降到 2.25%。下半场话题转到财政赤字"
        check = check_citations(summary, SPANS)
        assert check.ok


class TestNumberSpotCheck:
    def test_numbers_all_in_spans_no_warning(self) -> None:
        assert check_citations("利率 2.5% 与 2.25% [[00:10]]", SPANS).number_warnings == ()

    def test_three_unique_numbers_still_no_warning(self) -> None:
        # 阈值语义：独有数字 > 3 才警示（3 个不警示）
        summary = "增长 7%，失业 42%，出口 11 亿 [[00:10]]"
        assert check_citations(summary, SPANS).number_warnings == ()

    def test_four_unique_numbers_warn_but_not_void(self) -> None:
        summary = "增长 7%，失业 42%，出口 11 亿，2026 年 [[00:10]]"
        check = check_citations(summary, SPANS)
        assert check.ok  # 警示不作废
        assert set(check.number_warnings) == {"7", "42", "11", "2026"}

    def test_percent_and_leading_zero_normalized(self) -> None:
        # span 有 2.5 → summary 写 2.5% / 02.50 都不算独有
        assert check_citations("利率 2.5%、02.50、2.500 [[00:10]]", SPANS).number_warnings == ()

    def test_timecode_numbers_not_counted(self) -> None:
        # 时间码 mm:ss 数字是定位元数据：剥掉后 summary 无内容数字 → 无警示
        summary = "要点 [[11:11]] 与 [[22:22]] 与 [[33:33]] 与 [[44:44]]"
        assert check_citations(summary, SPANS).number_warnings == ()

    def test_threshold_constant(self) -> None:
        assert NUMBER_WARNING_THRESHOLD == 3
