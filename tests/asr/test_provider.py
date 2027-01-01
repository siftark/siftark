"""provider 抽象层：AsrError 类别封闭 + 脱敏纪律、数据类冻结。"""

from __future__ import annotations

import dataclasses

import pytest

from siftark.asr.provider import (
    ASR_ERROR_CATEGORIES,
    AsrError,
    ProviderCaps,
    TranscriptResult,
    TranscriptSegment,
)

EXPECTED_CATEGORIES = {
    "endpoint_forbidden",
    "key_missing",
    "key_invalid",
    "upload_too_large",
    "model_unavailable",
    "timeout",
    "decode_error",
    "upstream_error",
}


def test_category_set_matches_task_card() -> None:
    assert ASR_ERROR_CATEGORIES == EXPECTED_CATEGORIES


def test_unknown_category_rejected() -> None:
    with pytest.raises(ValueError, match="unknown asr error category"):
        AsrError("definitely_not_a_category")


def test_error_message_contains_category_status_not_detail_secret() -> None:
    err = AsrError("key_invalid", status=401)
    assert err.category == "key_invalid"
    assert err.status == 401
    message = str(err)
    assert "key_invalid" in message
    assert "401" in message
    # 脱敏基线：消息里没有任何「正文」位
    assert "body" not in message


def test_error_message_with_sanitized_detail() -> None:
    err = AsrError("decode_error", detail="response JSON is not an object")
    assert "decode_error" in str(err)
    assert "response JSON is not an object" in str(err)


def test_transcript_segment_frozen_and_tolerates_missing_timestamps() -> None:
    seg = TranscriptSegment(start_ms=None, end_ms=None, text="无时间戳的段")
    assert seg.start_ms is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        seg.text = "改不动"  # type: ignore[misc]


def test_transcript_result_frozen() -> None:
    result = TranscriptResult(
        segments=(),
        raw_text=None,
        time_alignment="none",
        coverage_status="unknown",
        model_revision=None,
        error_category=None,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.coverage_status = "complete"  # type: ignore[misc]


def test_provider_caps_defaults_use_none_for_unprobed() -> None:
    caps = ProviderCaps(
        provider_name="omlx",
        endpoint="http://127.0.0.1:8000/v1/audio/transcriptions",
        model_id=None,
        max_upload_bytes=None,
        segment_timestamps=None,
        word_timestamps=None,
        http_error_codes_observed=(),
        notes=(),
    )
    assert caps.model_id is None  # None = 未实测，不是「没有」
    assert caps.notes == ()
