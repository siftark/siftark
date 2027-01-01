"""探测编排：models 实测、静音 WAV 转写实测、错误码观测、全失败不炸。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
from helpers import RecordingTransport, make_policy

from siftark.asr import probe_omlx


def _models_and_transcribe(
    models_payload: dict | int, transcribe_payload: dict | int
) -> Callable[[httpx.Request], httpx.Response]:
    """按请求路径分发两个 mock 响应（int = 直接给状态码）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return (
                httpx.Response(models_payload, text="err")
                if isinstance(models_payload, int)
                else httpx.Response(200, json=models_payload)
            )
        if request.url.path == "/v1/audio/transcriptions":
            return (
                httpx.Response(transcribe_payload, text="err")
                if isinstance(transcribe_payload, int)
                else httpx.Response(200, json=transcribe_payload)
            )
        return httpx.Response(404)

    return handler


def test_probe_full_success(key_file: Path, granted) -> None:
    handler = _models_and_transcribe(
        {"data": [{"id": "qwen3-asr"}, {"id": "text-embed-x"}]},
        {"text": "静音", "segments": [{"start": 0.0, "end": 0.5, "text": "静音"}]},
    )
    caps = probe_omlx(
        make_policy(key_ref=str(key_file)),
        transport=RecordingTransport(handler),
        secrets_dir=str(key_file.parent),
        snapshot=granted,
    )
    assert caps.provider_name == "omlx"
    assert caps.model_id == "qwen3-asr"  # 第一个候选即成功
    assert caps.segment_timestamps is True
    assert caps.word_timestamps is False
    assert caps.http_error_codes_observed == ()
    assert any("models" in note for note in caps.notes)
    assert any("transcribe: 成功" in note for note in caps.notes)
    assert caps.max_upload_bytes is None  # 如实：未实测


def test_probe_without_snapshot_transcribe_denied_but_models_ok(key_file: Path) -> None:
    """无授权快照：models 照测，transcribe 被闸门拒（不发 HTTP）、记 note。"""
    transport = RecordingTransport(
        _models_and_transcribe({"data": [{"id": "m-asr"}]}, {"text": "x"})
    )
    caps = probe_omlx(
        make_policy(key_ref=str(key_file)),
        transport=transport,
        secrets_dir=str(key_file.parent),
    )
    assert transport.call_count == 1  # 只有 models
    assert transport.sent[0].url.path == "/v1/models"
    assert caps.segment_timestamps is None  # 未实测 → None，不是 False
    assert caps.word_timestamps is None
    assert any("闸门" in note for note in caps.notes)
    assert caps.model_id == "m-asr"  # 清单首个（注明「转写未验证」）


def test_probe_denied_scope_same_as_no_scope(key_file: Path, denied) -> None:
    transport = RecordingTransport(_models_and_transcribe({"data": []}, {"text": "x"}))
    caps = probe_omlx(
        make_policy(key_ref=str(key_file)),
        transport=transport,
        secrets_dir=str(key_file.parent),
        snapshot=denied,
    )
    assert transport.call_count == 1  # 仅 models
    assert any("闸门" in note for note in caps.notes)


def test_probe_all_failures_do_not_crash(secrets_dir: Path) -> None:
    """models 500 + 无授权（transcribe 拒）+ key 缺失：全部失败也返回 caps。"""
    transport = RecordingTransport(_models_and_transcribe(500, {"text": "x"}))
    caps = probe_omlx(
        make_policy(key_ref=str(secrets_dir / "missing-key")),
        transport=transport,
        secrets_dir=str(secrets_dir),
    )
    assert caps.model_id is None
    assert caps.http_error_codes_observed == (500,)
    assert any("category=upstream_error" in note for note in caps.notes)
    assert any("key_missing" in note or "缺失" in note for note in caps.notes)
    assert any("闸门" in note for note in caps.notes)


def test_probe_iterates_models_until_success(key_file: Path, granted) -> None:
    """第一个模型 404（可能是非 ASR 模型）→ 换下一个成功：尝试→分类→报告。"""
    state = {"transcribe_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "embed-a"}, {"id": "asr-b"}, {"id": "llm-c"}]}
            )
        state["transcribe_calls"] += 1
        if state["transcribe_calls"] == 1:
            return httpx.Response(404, text="nope")
        return httpx.Response(
            200, json={"text": "ok", "words": [{"word": "ok", "start": 0.0, "end": 0.2}]}
        )

    caps = probe_omlx(
        make_policy(key_ref=str(key_file)),
        transport=RecordingTransport(handler),
        secrets_dir=str(key_file.parent),
        snapshot=granted,
    )
    assert caps.model_id == "asr-b"
    assert caps.word_timestamps is True
    assert 404 in caps.http_error_codes_observed
    assert any("model_unavailable" in note for note in caps.notes)
    assert any("asr-b" in note for note in caps.notes)


def test_probe_key_missing_note_only(secrets_dir: Path, granted) -> None:
    """key 缺失：models 仍探测；transcribe 以 key_missing 拒并记录。"""
    transport = RecordingTransport(_models_and_transcribe({"data": [{"id": "m"}]}, 200))
    caps = probe_omlx(
        make_policy(key_ref=str(secrets_dir / "absent")),
        transport=transport,
        secrets_dir=str(secrets_dir),
        snapshot=granted,
    )
    assert transport.call_count == 1
    assert any("key_missing" in note for note in caps.notes)
    assert caps.segment_timestamps is None
