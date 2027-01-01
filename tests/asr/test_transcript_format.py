"""统一转写中间格式（P2-A3）：§6.3 schema 构建/校验/人读层，全离线。"""

from __future__ import annotations

import pytest

from siftark.asr.merge import MergeOutcome
from siftark.asr.provider import TranscriptResult, TranscriptSegment
from siftark.asr.transcript_format import (
    TRANSCRIPT_SCHEMA_VERSION,
    TranscriptSchemaError,
    build_readable_markdown,
    build_transcript_raw,
    validate_transcript_raw,
)

AUDIO_SHA = "a" * 64


def _outcome(
    segments: tuple[TranscriptSegment, ...] = (
        TranscriptSegment(0, 3200, "实际识别文本"),
        TranscriptSegment(3200, 9000, "第二段内容。"),
    ),
    *,
    time_alignment: str = "segment",
    coverage: str = "complete",
) -> MergeOutcome:
    return MergeOutcome(
        result=TranscriptResult(
            segments=segments,
            raw_text=None,
            time_alignment=time_alignment,
            coverage_status=coverage,
            model_revision="Qwen3-ASR-1.7B",
            error_category=None,
        ),
        missing_spans=(),
    )


# ------------------------------------------------------------------ 构建


def test_build_transcript_raw_full_section_63_fields() -> None:
    doc = build_transcript_raw(
        _outcome(),
        audio_sha256=AUDIO_SHA,
        engine="omlx",
        model_revision="Qwen3-ASR-1.7B",
        language="zh",
    )
    # §6.3 字段逐个核对；无 confidence（schema 没有的字段不造）
    assert doc == {
        "schema_version": TRANSCRIPT_SCHEMA_VERSION,
        "source_audio_sha256": AUDIO_SHA,
        "engine": "omlx",
        "model_revision": "Qwen3-ASR-1.7B",
        "language": "zh",
        "segments": [
            {"id": "seg-0001", "start_ms": 0, "end_ms": 3200, "text": "实际识别文本"},
            {"id": "seg-0002", "start_ms": 3200, "end_ms": 9000, "text": "第二段内容。"},
        ],
        "time_alignment": "segment",
        "speaker_diarization": "unsupported",  # 探测实测：无说话人分离
        "coverage_status": "complete",
    }
    validate_transcript_raw(doc)


def test_build_transcript_raw_model_revision_none_allowed() -> None:
    outcome = MergeOutcome(
        result=TranscriptResult((), None, "none", "unknown", None, None),
        missing_spans=(),
    )
    doc = build_transcript_raw(
        outcome, audio_sha256=AUDIO_SHA, model_revision=None, language="zh"
    )
    assert doc["model_revision"] is None  # 模型没上报就如实为 None
    assert doc["segments"] == []
    assert doc["time_alignment"] == "none"
    assert doc["coverage_status"] == "unknown"
    validate_transcript_raw(doc)


def test_build_transcript_raw_skips_untimestamped_segments_defensively() -> None:
    """缺时间戳的段（A2 merge 后不应有）防御性跳过——计数由段数差值还原。"""
    outcome = _outcome(
        segments=(
            TranscriptSegment(0, 3200, "带时间戳"),
            TranscriptSegment(None, None, "纯文本退化路径的句子"),
            TranscriptSegment(None, 5000, "半缺时间戳"),
        )
    )
    doc = build_transcript_raw(
        outcome, audio_sha256=AUDIO_SHA, model_revision="m", language="zh"
    )
    assert [seg["text"] for seg in doc["segments"]] == ["带时间戳"]
    skipped = len(outcome.result.segments) - len(doc["segments"])
    assert skipped == 2
    validate_transcript_raw(doc)


# ------------------------------------------------------------------ 校验


def test_validate_accepts_good_object() -> None:
    doc = build_transcript_raw(
        _outcome(), audio_sha256=AUDIO_SHA, model_revision="m", language="zh"
    )
    assert validate_transcript_raw(doc) is None


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda d: d.pop("language"), id="missing-field"),
        pytest.param(lambda d: d.update(time_alignment="phrase"), id="bad-alignment-enum"),
        pytest.param(
            lambda d: d.update(speaker_diarization="maybe"), id="bad-diarization-enum"
        ),
        pytest.param(lambda d: d.update(coverage_status="done"), id="bad-coverage-enum"),
        pytest.param(
            lambda d: d["segments"][0].pop("start_ms"), id="segment-missing-start_ms"
        ),
        pytest.param(lambda d: d["segments"][0].pop("text"), id="segment-missing-text"),
        pytest.param(
            lambda d: d["segments"][0].update(start_ms=None), id="segment-null-timestamp"
        ),
        pytest.param(
            lambda d: d["segments"][0].update(confidence=0.9), id="confidence-not-in-schema"
        ),
        pytest.param(lambda d: d.update(extra_field=1), id="unknown-top-field"),
        pytest.param(lambda d: d.update(schema_version=2), id="wrong-schema-version"),
        pytest.param(
            lambda d: d.update(source_audio_sha256="not-hex"), id="bad-sha256"
        ),
    ],
)
def test_validate_rejects_bad_objects(mutate) -> None:
    doc = build_transcript_raw(
        _outcome(), audio_sha256=AUDIO_SHA, model_revision="m", language="zh"
    )
    mutate(doc)
    with pytest.raises(TranscriptSchemaError) as excinfo:
        validate_transcript_raw(doc)
    # 脱敏：消息只有字段路径与 validator 类别，不含字段值
    assert "schema validation failed" in str(excinfo.value)


# ------------------------------------------------------------------ 人读层


def test_readable_markdown_header_and_lines() -> None:
    doc = build_transcript_raw(
        _outcome(), audio_sha256=AUDIO_SHA, model_revision="Qwen3-ASR-1.7B", language="zh"
    )
    md = build_readable_markdown(doc, subtitle_kind_note="本地转写（授权深读）；无缺失区间")
    lines = md.splitlines()
    assert lines[0] == "# 转写（可读版）"
    assert "- 引擎: omlx" in lines
    assert "- 模型: Qwen3-ASR-1.7B" in lines
    assert "- 语言: zh" in lines
    assert "- 时间戳精度: 片段级（segment）" in lines
    assert "- 说话人分离: 不支持（unsupported）" in lines
    assert "- 覆盖状态: 完整（complete）" in lines
    assert "- 注记: 本地转写（授权深读）；无缺失区间" in lines
    assert "[00:00] 实际识别文本" in lines  # 0 ms → 00:00
    assert "[00:03] 第二段内容。" in lines  # 3200 ms → 00:03
    assert md.endswith("\n")


def test_readable_markdown_minutes_not_capped_and_empty_note_absent() -> None:
    """≥1 小时用分钟直读（61:05）；无注记参数时不产出注记行。"""
    doc = build_transcript_raw(
        _outcome(segments=(TranscriptSegment(3_665_000, 3_700_000, "一小时后"),)),
        audio_sha256=AUDIO_SHA,
        model_revision="m",
        language="zh",
    )
    md = build_readable_markdown(doc)
    assert "[61:05] 一小时后" in md
    assert "注记" not in md


def test_readable_markdown_empty_segments_placeholder() -> None:
    doc = build_transcript_raw(
        _outcome(segments=()), audio_sha256=AUDIO_SHA, model_revision="m", language="zh"
    )
    md = build_readable_markdown(doc)
    assert "无带时间戳的转写段" in md
