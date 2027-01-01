"""响应解析与错误映射：三形态 time_alignment 实测判定、畸形 JSON、五类错误码。"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers import RecordingTransport, make_policy, transcription_json

from siftark.asr import AsrError, OmlxAsrProvider
from siftark.policy.gate import permission_scope


def _provider(tmp_path: Path, key_file: Path, handler) -> OmlxAsrProvider:
    # model 显式给出（不走懒解析）：本文件的验证意图是**响应解析/错误映射**，
    # 懒解析路径由 test_omlx_model_required.py 覆盖。
    return OmlxAsrProvider(
        make_policy(key_ref=str(key_file)),
        transport=RecordingTransport(handler),
        secrets_dir=str(key_file.parent),
        model="qwen3-asr",
    )


# ---------------------------------------------------------------------------
# 三形态 time_alignment（按响应实际字段判定，不猜）
# ---------------------------------------------------------------------------


def test_text_only_alignment_none(tmp_path: Path, key_file: Path, wav_path: Path, granted) -> None:
    provider = _provider(
        tmp_path, key_file, lambda request: transcription_json({"text": "只有纯文本"})
    )
    with permission_scope(granted):
        result = provider.transcribe(wav_path)
    assert result.time_alignment == "none"
    assert result.segments == ()
    assert result.raw_text == "只有纯文本"
    assert result.coverage_status == "complete"
    assert result.model_revision is None


def test_text_plus_segments_alignment_segment(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    payload = {
        "text": "整体文本",
        "segments": [
            {"start": 0.0, "end": 3.2, "text": "第一段"},
            {"start": 3.2, "end": 7.5, "text": "第二段"},
        ],
    }
    provider = _provider(tmp_path, key_file, lambda request: transcription_json(payload))
    with permission_scope(granted):
        result = provider.transcribe(wav_path)
    assert result.time_alignment == "segment"
    assert [s.text for s in result.segments] == ["第一段", "第二段"]
    assert result.segments[0].start_ms == 0
    assert result.segments[0].end_ms == 3200  # 秒 → 毫秒
    assert result.segments[1].end_ms == 7500


def test_words_present_alignment_word(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    payload = {
        "text": "词级",
        "segments": [{"start": 0.0, "end": 1.0, "text": "词级"}],
        "words": [
            {"word": "词", "start": 0.0, "end": 0.5},
            {"word": "级", "start": 0.5, "end": 1.0},
        ],
    }
    provider = _provider(tmp_path, key_file, lambda request: transcription_json(payload))
    with permission_scope(granted):
        result = provider.transcribe(wav_path)
    assert result.time_alignment == "word"


def test_segments_without_timestamps_do_not_fabricate(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    """段缺 start/end → None（绝不编造时间戳）；有文本仍是可用段。"""
    payload = {"text": "x", "segments": [{"text": "没有时间戳的段"}]}
    provider = _provider(tmp_path, key_file, lambda request: transcription_json(payload))
    with permission_scope(granted):
        result = provider.transcribe(wav_path)
    assert len(result.segments) == 1
    assert result.segments[0].start_ms is None
    assert result.segments[0].end_ms is None


def test_model_revision_only_when_reported(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    provider = _provider(
        tmp_path,
        key_file,
        lambda request: transcription_json({"text": "x", "model": "qwen3-asr-0.7"}),
    )
    with permission_scope(granted):
        result = provider.transcribe(wav_path)
    assert result.model_revision == "qwen3-asr-0.7"


def test_malformed_json_is_decode_error(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    provider = _provider(
        tmp_path, key_file, lambda request: httpx.Response(200, text="<html>not json</html>")
    )
    with permission_scope(granted), pytest.raises(AsrError) as excinfo:
        provider.transcribe(wav_path)
    assert excinfo.value.category == "decode_error"


# ---------------------------------------------------------------------------
# 错误码映射（401/403→key_invalid；413→upload_too_large；404→model_unavailable；
# 5xx→upstream_error；超时→timeout）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, "key_invalid"),
        (403, "key_invalid"),
        (413, "upload_too_large"),
        (404, "model_unavailable"),
        (500, "upstream_error"),
        (503, "upstream_error"),
        (400, "upstream_error"),
    ],
)
def test_error_status_mapping(
    tmp_path: Path, key_file: Path, wav_path: Path, granted, status: int, category: str
) -> None:
    secret_body = f"secret-{status}-{category}"
    provider = _provider(
        tmp_path,
        key_file,
        lambda request: httpx.Response(status, text=secret_body),
    )
    with permission_scope(granted), pytest.raises(AsrError) as excinfo:
        provider.transcribe(wav_path)
    err = excinfo.value
    assert err.category == category
    assert err.status == status
    assert secret_body not in str(err)  # 响应体原文绝不进异常


def test_timeout_maps_to_timeout_category(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    def hang(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out reading upstream")

    provider = _provider(tmp_path, key_file, hang)
    with permission_scope(granted), pytest.raises(AsrError) as excinfo:
        provider.transcribe(wav_path)
    assert excinfo.value.category == "timeout"


def test_connection_error_maps_to_upstream(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    provider = _provider(tmp_path, key_file, refuse)
    with permission_scope(granted), pytest.raises(AsrError) as excinfo:
        provider.transcribe(wav_path)
    assert excinfo.value.category == "upstream_error"


def test_known_model_sent_as_form_field(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    """model 必填（实测 422，docs/omlx-probe.md）：显式构造 → 直带；
    未定 → 懒解析 /v1/models 后必带。"""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3-asr"}]})
        return transcription_json({"text": "x"})

    provider = OmlxAsrProvider(
        make_policy(key_ref=str(key_file)),
        transport=RecordingTransport(handler),
        secrets_dir=str(key_file.parent),
        model="qwen3-asr",
    )
    with permission_scope(granted):
        provider.transcribe(wav_path)
    body = seen[0].content
    assert b'name="model"' in body
    assert b"qwen3-asr" in body

    seen.clear()
    lazy = OmlxAsrProvider(
        make_policy(key_ref=str(key_file)),
        transport=RecordingTransport(handler),
        secrets_dir=str(key_file.parent),
    )
    with permission_scope(granted):
        lazy.transcribe(wav_path, language="zh")
    assert seen[0].url.path == "/v1/models"  # 懒解析先取模型清单
    body2 = seen[1].content
    assert b'name="model"' in body2  # model 必填：懒解析结果写入请求
    assert b"qwen3-asr" in body2
    assert b'name="language"' in body2  # language 透传
