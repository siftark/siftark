"""merge：全局时间轴偏移、边界重复句去重、失败段 missing_spans、保守 coverage。"""

from __future__ import annotations

from siftark.asr.merge import merge_transcripts
from siftark.asr.provider import TranscriptResult, TranscriptSegment


def _ok(
    segments: tuple[TranscriptSegment, ...],
    *,
    raw_text: str | None = None,
    time_alignment: str = "segment",
    coverage: str = "complete",
    revision: str | None = "qwen3-asr",
) -> TranscriptResult:
    return TranscriptResult(
        segments=segments,
        raw_text=raw_text,
        time_alignment=time_alignment,
        coverage_status=coverage,
        model_revision=revision,
        error_category=None,
    )


def _failed(category: str = "upstream_error") -> TranscriptResult:
    return TranscriptResult(
        segments=(),
        raw_text=None,
        time_alignment="none",
        coverage_status="unknown",
        model_revision=None,
        error_category=category,
    )


# ------------------------------------------------------------------ 时间轴


def test_merge_offsets_timestamps_by_segment_start() -> None:
    """段时间戳是段内相对的：合并 = 段起点 + 段内偏移（时间轴不漂移）。"""
    seg1 = _ok((TranscriptSegment(0, 5000, "第一段。"), TranscriptSegment(5000, 9000, "继续。")))
    seg2 = _ok((TranscriptSegment(1000, 4000, "第二段内容。"),))
    outcome = merge_transcripts([
        ((0.0, 900.0), seg1),
        ((898.0, 1798.0), seg2),
    ])
    starts = [s.start_ms for s in outcome.result.segments]
    ends = [s.end_ms for s in outcome.result.segments]
    assert starts == [0, 5000, 898_000 + 1000]
    assert ends == [5000, 9000, 898_000 + 4000]
    assert outcome.missing_spans == ()


def test_merge_keeps_none_timestamps() -> None:
    seg = _ok((TranscriptSegment(None, None, "无时间戳文本。"),), time_alignment="none")
    outcome = merge_transcripts([((120.5, 300.0), seg)])
    assert outcome.result.segments == (TranscriptSegment(None, None, "无时间戳文本。"),)
    assert outcome.result.time_alignment == "none"


# ------------------------------------------------------------------ 边界去重

_TAIL_SENT = "本节我们讨论缓存键的组成成分问题。"


def test_merge_dedups_boundary_duplicate() -> None:
    """重叠 2s：后段开头重复上段结尾句 → 丢弃后段的重复句。"""
    seg1 = _ok((
        TranscriptSegment(0, 2000, "前面的铺垫内容。"),
        TranscriptSegment(2000, 5000, _TAIL_SENT),
    ))
    seg2 = _ok((
        TranscriptSegment(0, 3000, _TAIL_SENT),  # 重叠区重复句
        TranscriptSegment(3000, 8000, "接下去的新内容。"),
    ))
    outcome = merge_transcripts([
        ((0.0, 900.0), seg1),
        ((898.0, 1798.0), seg2),
    ])
    texts = [s.text for s in outcome.result.segments]
    assert texts == ["前面的铺垫内容。", _TAIL_SENT, "接下去的新内容。"]
    # 后段保留句的时间戳仍按段起点偏移（3000 → 898000+3000）
    assert outcome.result.segments[2].start_ms == 898_000 + 3000
    assert _TAIL_SENT not in outcome.result.raw_text.split("\n")[1]


def test_merge_dedups_near_duplicate() -> None:
    """转写抖动（个别字差异）仍应命中 0.75 相似阈值。"""
    seg1 = _ok((TranscriptSegment(0, 4000, _TAIL_SENT),))
    jittered = "本节我们讨论缓存键的组成成分难题。"
    seg2 = _ok((TranscriptSegment(0, 3000, jittered), TranscriptSegment(3000, 9000, "新句。")))
    outcome = merge_transcripts([
        ((0.0, 900.0), seg1),
        ((898.0, 1798.0), seg2),
    ])
    assert [s.text for s in outcome.result.segments] == [_TAIL_SENT, "新句。"]


def test_merge_no_dedup_when_dissimilar() -> None:
    seg1 = _ok((TranscriptSegment(0, 4000, _TAIL_SENT),))
    seg2 = _ok((TranscriptSegment(0, 3000, "完全不同的另一句开头。"),))
    outcome = merge_transcripts([
        ((0.0, 900.0), seg1),
        ((898.0, 1798.0), seg2),
    ])
    assert [s.text for s in outcome.result.segments] == [_TAIL_SENT, "完全不同的另一句开头。"]


def test_merge_dedup_uses_raw_text_only_results() -> None:
    """无 segments 的纯文本结果也参与句子级去重。"""
    seg1 = _ok((), raw_text=_TAIL_SENT, time_alignment="none")
    seg2 = _ok((), raw_text=_TAIL_SENT + "后续新句。", time_alignment="none")
    outcome = merge_transcripts([
        ((0.0, 900.0), seg1),
        ((898.0, 1798.0), seg2),
    ])
    assert outcome.result.raw_text == _TAIL_SENT + "\n后续新句。"


# ------------------------------------------------------------------ 失败段


def test_merge_failed_segment_reports_missing_span_without_filling() -> None:
    """中段失败：进 missing_spans；邻段文本原样保留，绝不用邻段内容补洞。"""
    seg1 = _ok((TranscriptSegment(0, 4000, "上周末的会议给出了三项明确结论。"),))
    seg3 = _ok((TranscriptSegment(0, 4000, "接下来我们把话题转向住房市场。"),))
    outcome = merge_transcripts([
        ((0.0, 900.0), seg1),
        ((898.0, 1798.0), _failed("upstream_error")),
        ((1796.0, 2600.0), seg3),
    ])
    assert outcome.missing_spans == ((898.0, 1798.0),)
    assert [s.text for s in outcome.result.segments] == [
        "上周末的会议给出了三项明确结论。",
        "接下来我们把话题转向住房市场。",
    ]
    assert outcome.result.raw_text == (
        "上周末的会议给出了三项明确结论。\n接下来我们把话题转向住房市场。"
    )
    assert outcome.result.error_category == "upstream_error"
    assert outcome.result.coverage_status == "partial"


def test_merge_short_formulaic_similarity_not_deduped() -> None:
    """短句公式化相似（「第一段」vs「第二段」，ratio 0.83 但只匹配 5 字）
    不触发去重——绝对匹配字符数下限防短句假阳性。"""
    seg1 = _ok((TranscriptSegment(0, 4000, "第一段内容。"),))
    seg2 = _ok((TranscriptSegment(0, 3000, "第二段内容。"),))
    outcome = merge_transcripts([
        ((0.0, 900.0), seg1),
        ((898.0, 1798.0), seg2),
    ])
    assert [s.text for s in outcome.result.segments] == ["第一段内容。", "第二段内容。"]


def test_merge_all_failed_is_unknown_not_raised() -> None:
    outcome = merge_transcripts([
        ((0.0, 900.0), _failed("timeout")),
        ((898.0, 1798.0), _failed("upstream_error")),
    ])
    assert outcome.missing_spans == ((0.0, 900.0), (898.0, 1798.0))
    assert outcome.result.coverage_status == "unknown"
    assert outcome.result.time_alignment == "none"
    assert outcome.result.raw_text is None
    assert outcome.result.segments == ()
    assert outcome.result.error_category == "timeout"  # 首个失败类别作代表


def test_merge_failed_segment_text_is_never_used_even_if_present() -> None:
    """失败结果即使带文本也不用（以 error_category 为准，防止半成品混入）。"""
    weird = TranscriptResult(
        segments=(TranscriptSegment(0, 100, "半成品"),),
        raw_text="半成品",
        time_alignment="segment",
        coverage_status="partial",
        model_revision=None,
        error_category="decode_error",
    )
    outcome = merge_transcripts([((0.0, 900.0), weird)])
    assert outcome.missing_spans == ((0.0, 900.0),)
    assert outcome.result.segments == ()
    assert outcome.result.raw_text is None


# ------------------------------------------------------- 保守 coverage/alignment


def test_merge_coverage_conservative() -> None:
    seg_ok = _ok(())
    seg_partial = _ok((), coverage="partial")
    seg_unknown = _ok((), coverage="unknown")
    assert merge_transcripts([((0, 1), seg_ok)]).result.coverage_status == "complete"
    assert (
        merge_transcripts([((0, 1), seg_ok), ((1, 2), seg_partial)]).result.coverage_status
        == "partial"
    )
    # unknown 最保守：partial + unknown → unknown
    assert (
        merge_transcripts([((0, 1), seg_partial), ((1, 2), seg_unknown)]).result.coverage_status
        == "unknown"
    )


def test_merge_time_alignment_conservative() -> None:
    word = _ok((), time_alignment="word")
    seg_align = _ok((), time_alignment="segment")
    none_align = _ok((), time_alignment="none")
    assert merge_transcripts([((0, 1), word), ((1, 2), word)]).result.time_alignment == "word"
    assert (
        merge_transcripts([((0, 1), word), ((1, 2), seg_align)]).result.time_alignment
        == "segment"
    )
    assert (
        merge_transcripts([((0, 1), word), ((1, 2), none_align)]).result.time_alignment == "none"
    )


def test_merge_model_revision() -> None:
    a = _ok((), revision="qwen3-asr")
    same = _ok((), revision="qwen3-asr")
    other = _ok((), revision="whisper-v3")
    assert (
        merge_transcripts([((0, 1), a), ((1, 2), same)]).result.model_revision == "qwen3-asr"
    )
    # 多个不同版本：拼接如实呈现，不冒充单一版本
    assert (
        merge_transcripts([((0, 1), a), ((1, 2), other)]).result.model_revision
        == "qwen3-asr|whisper-v3"
    )
    assert (
        merge_transcripts([((0, 1), _ok((), revision=None))]).result.model_revision is None
    )


def test_merge_empty_input() -> None:
    outcome = merge_transcripts(())
    assert outcome.result.segments == ()
    assert outcome.result.raw_text is None
    assert outcome.result.coverage_status == "unknown"
    assert outcome.missing_spans == ()
