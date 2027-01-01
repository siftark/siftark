"""key 纪律（铁律 3/6）：可选 key、缺失如实拒、值只进请求头不出现在任何输出。

key_ref 文件缺失 → 构造成功（记录状态）、probe 注明、transcribe 以
key_missing 拒（不发 HTTP）；存在 → Authorization 头携带；key 值绝不进
异常消息、返回对象或探测结论。
"""

from __future__ import annotations

import json
import traceback
from pathlib import Path

import httpx
import pytest
from helpers import TEST_KEY, RecordingTransport, make_policy, transcription_json

from siftark.asr import AsrError, OmlxAsrProvider, probe_omlx
from siftark.policy.gate import permission_scope


def _missing_key_ref(secrets_dir: Path) -> str:
    return str(secrets_dir / "nope-not-here")


def test_key_missing_recorded_at_construction(secrets_dir: Path) -> None:
    provider = OmlxAsrProvider(
        make_policy(key_ref=_missing_key_ref(secrets_dir)), secrets_dir=str(secrets_dir)
    )
    assert provider.key_available is False  # 记录状态，构造不炸


def test_key_missing_transcribe_raises_without_http(
    secrets_dir: Path, wav_path: Path, granted
) -> None:
    transport = RecordingTransport(lambda request: transcription_json({"text": "x"}))
    provider = OmlxAsrProvider(
        make_policy(key_ref=_missing_key_ref(secrets_dir)),
        transport=transport,
        secrets_dir=str(secrets_dir),
    )
    with permission_scope(granted), pytest.raises(AsrError) as excinfo:
        provider.transcribe(wav_path)
    assert excinfo.value.category == "key_missing"
    assert transport.call_count == 0


def test_probe_notes_key_missing(secrets_dir: Path) -> None:
    caps = probe_omlx(
        make_policy(key_ref=_missing_key_ref(secrets_dir)), secrets_dir=str(secrets_dir)
    )
    assert any("key_missing" in note or "缺失" in note for note in caps.notes)


def test_key_present_sent_as_bearer_header(
    tmp_path: Path, key_file: Path, wav_path: Path, granted
) -> None:
    transport = RecordingTransport(lambda request: transcription_json({"text": "ok"}))
    provider = OmlxAsrProvider(
        make_policy(key_ref=str(key_file)),
        transport=transport,
        secrets_dir=str(key_file.parent),
        model="qwen3-asr",  # 显式 model：单次调用即转写（key 纪律不含懒解析）
    )
    assert provider.key_available is True
    with permission_scope(granted):
        provider.transcribe(wav_path)
    assert transport.call_count == 1
    assert transport.sent[0].headers["authorization"] == f"Bearer {TEST_KEY}"


def test_key_never_in_exception_or_result_on_failure(
    tmp_path: Path, key_file: Path, wav_path: Path, granted, capsys
) -> None:
    """上游 500 + key 在配置里：异常、stderr、返回对象都不含 key 值。"""
    transport = RecordingTransport(lambda request: httpx.Response(500, text="upstream exploded"))
    provider = OmlxAsrProvider(
        make_policy(key_ref=str(key_file)),
        transport=transport,
        secrets_dir=str(key_file.parent),
    )
    with permission_scope(granted), pytest.raises(AsrError) as excinfo:
        provider.transcribe(wav_path)
    err = excinfo.value
    assert err.category == "upstream_error"
    assert err.status == 500
    blob = "\n".join(
        [
            str(err),
            repr(err),
            "".join(traceback.format_exception(err)),
            json.dumps(err.__dict__, default=str),
            capsys.readouterr().err,
            capsys.readouterr().out,
        ]
    )
    assert TEST_KEY not in blob


def test_caps_never_contain_key(tmp_path: Path, key_file: Path, granted) -> None:
    caps = probe_omlx(
        make_policy(key_ref=str(key_file)),
        transport=RecordingTransport(lambda request: transcription_json({"text": "x"})),
        secrets_dir=str(key_file.parent),
        snapshot=granted,
    )
    assert TEST_KEY not in json.dumps(caps.__dict__, default=str)
