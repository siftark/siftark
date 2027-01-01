"""A1 修复回归：oMLX transcriptions 端点 model 必填（实测 422，2026-10-05）。

transcribe 的正式路径 model_id 未定时必须懒解析（/v1/models 优先含
ASR/whisper 字样者）并在请求带上 model 字段；解析不出 → model_unavailable，
绝不发无 model 请求（缺失即 422 invalid_request）。
"""

from __future__ import annotations

import wave
from pathlib import Path

import httpx
import pytest
from helpers import RecordingTransport, make_policy, transcription_json

from siftark.asr.omlx import AsrError, OmlxAsrProvider
from siftark.policy.engine import PermissionSnapshot
from siftark.policy.gate import permission_scope

MODELS_JSON = {
    "data": [{"id": "Qwen3-LLM-8B"}, {"id": "Qwen3-ASR-1.7B"}],
}
TRANSCRIBE_JSON = {
    "text": "你好",
    "segments": [{"start": 0.0, "end": 1.0, "text": "你好"}],
}


@pytest.fixture()
def granted() -> PermissionSnapshot:
    return PermissionSnapshot(asr=True, vision=False, cloud_processing=False)


@pytest.fixture()
def wav_file(tmp_path: Path) -> Path:
    p = tmp_path / "t.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000)
    return p


@pytest.fixture()
def key_file(tmp_path: Path) -> Path:
    d = tmp_path / "secrets"
    d.mkdir()
    f = d / "omlx_api_key"
    f.write_text("TEST-KEY-123456")
    return f


def _provider(tmp_path: Path, transport: httpx.BaseTransport, key_file: Path):
    return OmlxAsrProvider(
        make_policy(key_ref=str(key_file)),
        transport=transport,
        secrets_dir=str(key_file.parent),
    )


def test_transcribe_sends_model_field(
    tmp_path, monkeypatch, wav_file, key_file, granted
):
    monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(tmp_path))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=MODELS_JSON)
        return transcription_json(TRANSCRIBE_JSON)

    rt = RecordingTransport(handler)
    provider = _provider(tmp_path, rt, key_file)
    with permission_scope(granted):
        result = provider.transcribe(wav_file, timeout_s=10)
    assert result.raw_text == "你好"
    posts = [r for r in rt.sent if r.url.path.endswith("/transcriptions")]
    assert posts, "transcribe 请求未发出"
    assert b'name="model"' in posts[0].content
    assert b"Qwen3-ASR-1.7B" in posts[0].content  # 优先 ASR 字样模型
    assert provider.model_id == "Qwen3-ASR-1.7B"


def test_explicit_model_skips_lazy_resolve(
    tmp_path, monkeypatch, wav_file, key_file, granted
):
    monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(tmp_path))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path != "/v1/models", "显式 model 不应触发模型探测"
        return transcription_json(TRANSCRIBE_JSON)

    rt = RecordingTransport(handler)
    provider = OmlxAsrProvider(
        make_policy(key_ref=str(key_file)),
        transport=rt,
        secrets_dir=str(key_file.parent),
        model="MyAsr-Model",
    )
    with permission_scope(granted):
        provider.transcribe(wav_file, timeout_s=10)
    posts = [r for r in rt.sent if r.url.path.endswith("/transcriptions")]
    assert b"MyAsr-Model" in posts[0].content


def test_no_models_available(
    tmp_path, monkeypatch, wav_file, key_file, granted
):
    monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(tmp_path))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    rt = RecordingTransport(handler)
    provider = _provider(tmp_path, rt, key_file)
    with permission_scope(granted), pytest.raises(AsrError) as ei:
        provider.transcribe(wav_file, timeout_s=10)
    assert ei.value.category == "model_unavailable"
    assert not [r for r in rt.sent if r.url.path.endswith("/transcriptions")]
