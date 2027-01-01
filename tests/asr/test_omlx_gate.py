"""闸门真实战场（G1-2）：白名单构造拒 + transcribe 授权闸门 0/0/1 次调用。

铁律 1/5 在第一个真实敏感调用点（oMLX 转写）的落地验证：
无授权快照 / 未批准 asr → PermissionDenied 且 transport 一次都不被调用。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers import TEST_KEY, RecordingTransport, make_policy, transcription_json

from siftark.asr import AsrError, OmlxAsrProvider
from siftark.policy.engine import PermissionSnapshot
from siftark.policy.gate import PermissionDenied, permission_scope


def _provider(
    tmp_path: Path, key_file: Path, transport: httpx.BaseTransport, model: str | None = None
):
    return OmlxAsrProvider(
        make_policy(key_ref=str(key_file)),
        transport=transport,
        secrets_dir=str(key_file.parent),
        model=model,
    )


def test_construct_rejects_endpoint_outside_allowlist(tmp_path: Path) -> None:
    """127.0.0.1:9999 不在白名单：构造即拒（fail-closed），轮不到发请求。"""
    policy = make_policy(endpoint="http://127.0.0.1:9999/v1/audio/transcriptions")
    with pytest.raises(AsrError) as excinfo:
        OmlxAsrProvider(policy)
    assert excinfo.value.category == "endpoint_forbidden"


def test_construct_allows_public_https_as_cloud(tmp_path: Path, monkeypatch) -> None:
    """P09.2 双通道语义：https 公网端点=云端转写，构造放行（fetch_external）；
    http 公网（明文音频出机器）仍拒。DNS 用假解析（离线）。"""
    monkeypatch.setattr("siftark.policy.network._default_resolver", lambda host: ["8.8.8.8"])
    policy = make_policy(endpoint="https://asr.example.com/v1/audio/transcriptions")
    provider = OmlxAsrProvider(policy)  # 云端：放行
    assert provider.provider_name == "omlx"
    http_policy = make_policy(endpoint="http://asr.example.com/v1/audio/transcriptions")
    with pytest.raises(AsrError) as excinfo:
        OmlxAsrProvider(http_policy)
    assert excinfo.value.category == "endpoint_forbidden"


def test_construct_rejects_allowlisted_host_wrong_port(tmp_path: Path) -> None:
    policy = make_policy(
        endpoint="http://127.0.0.1:8000/v1/audio/transcriptions",
        allowlist=("http://127.0.0.1:9000",),
    )
    with pytest.raises(AsrError):
        OmlxAsrProvider(policy)


def test_transcribe_without_scope_denied_zero_http(
    tmp_path: Path, key_file: Path, wav_path: Path
) -> None:
    transport = RecordingTransport(lambda request: transcription_json({"text": "x"}))
    provider = _provider(tmp_path, key_file, transport)
    with pytest.raises(PermissionDenied) as excinfo:
        provider.transcribe(wav_path)
    assert excinfo.value.scope == "asr"
    assert transport.call_count == 0  # G1-2：闸门前置，HTTP 一次都没发


def test_transcribe_scope_without_asr_denied_zero_http(
    tmp_path: Path, key_file: Path, wav_path: Path, denied: PermissionSnapshot
) -> None:
    transport = RecordingTransport(lambda request: transcription_json({"text": "x"}))
    provider = _provider(tmp_path, key_file, transport)
    with permission_scope(denied), pytest.raises(PermissionDenied):
        provider.transcribe(wav_path)
    assert transport.call_count == 0


def test_transcribe_approved_calls_exactly_once(
    tmp_path: Path, key_file: Path, wav_path: Path, granted: PermissionSnapshot
) -> None:
    transport = RecordingTransport(lambda request: transcription_json({"text": "授权后的转写"}))
    # model 显式给出：本测试的「恰 1 次」度量的是转写调用本身（授权闸门
    # 语义）；model_id 未定时的懒解析额外 GET 由 test_omlx_model_required.py 覆盖。
    provider = _provider(tmp_path, key_file, transport, model="qwen3-asr")
    with permission_scope(granted):
        result = provider.transcribe(wav_path)
    assert transport.call_count == 1
    assert result.raw_text == "授权后的转写"
    assert result.coverage_status == "complete"


def test_asr_approval_does_not_grant_other_scopes(
    tmp_path: Path, key_file: Path, wav_path: Path
) -> None:
    """asr=True 的快照只批 asr（快照结构本身保证，这里回归守住管道语义）。"""
    snapshot = PermissionSnapshot(asr=True, vision=False, cloud_processing=False)
    assert snapshot.asr is True and snapshot.vision is False


def test_fetch_models_uses_local_model_guard_path(tmp_path: Path, key_file: Path) -> None:
    """models 探测同源白名单：ok handler 正常拿到清单（授权闸门不管模型清单）。"""
    transport = RecordingTransport(
        lambda request: httpx.Response(200, json={"data": [{"id": "qwen3-asr"}]})
    )
    provider = _provider(tmp_path, key_file, transport)
    assert provider.fetch_models() == ["qwen3-asr"]
    assert transport.call_count == 1
    assert transport.sent[0].url.path == "/v1/models"
    # key 在且只在请求头
    assert transport.sent[0].headers["authorization"] == f"Bearer {TEST_KEY}"
