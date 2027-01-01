"""tests/asr 公共夹具：全离线 + 假 secrets 根 + 落盘静音 WAV。

零真实网络（RecordingTransport 即 httpx.MockTransport）；真实探测由主控跑。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from helpers import TEST_KEY, transcription_json

from siftark.asr.probe import make_silence_wav
from siftark.policy.engine import PermissionSnapshot


@pytest.fixture
def secrets_dir(tmp_path: Path) -> Path:
    root = tmp_path / "secrets"
    root.mkdir()
    return root


@pytest.fixture
def key_file(secrets_dir: Path) -> Path:
    path = secrets_dir / "omlx_api_key"
    path.write_text(f"{TEST_KEY}\n", encoding="utf-8")
    return path


@pytest.fixture
def granted() -> PermissionSnapshot:
    """已批准 asr（且仅 asr）的授权快照。"""
    return PermissionSnapshot(True, False, False)


@pytest.fixture
def denied() -> PermissionSnapshot:
    return PermissionSnapshot(False, False, False)


@pytest.fixture
def wav_path(tmp_path: Path) -> Path:
    """512 字节合法静音 WAV 落盘（transcribe 入参是 Path）。"""
    path = tmp_path / "probe-silence.wav"
    path.write_bytes(make_silence_wav())
    return path


@pytest.fixture
def ok_handler() -> Callable[[httpx.Request], httpx.Response]:
    """models + transcribe 都成功的默认 handler（断言鉴权头存在）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3-asr"}]})
        if request.url.path == "/v1/audio/transcriptions":
            assert request.headers.get("authorization") == f"Bearer {TEST_KEY}"
            return transcription_json({"text": "静音", "segments": []})
        return httpx.Response(404)

    return handler
