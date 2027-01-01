"""CLI 冒烟：clipctl asr-probe（mock 工厂注入 ASR_TRANSPORT，零真实网络）。

--transcribe 是命令行上的明示授权（铁律 1）：批则转写步实测；缺省则该步
被闸门拒绝（transcribe HTTP 0 次）。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from helpers import TEST_KEY, RecordingTransport

from siftark.cli.app import main
from siftark.policy.default import DEFAULT_POLICY_DICT


@pytest.fixture
def probe_root(tmp_path: Path) -> Path:
    """假库根：默认 policy.json（endpoint/白名单即默认本地 oMLX 配置）。"""
    root = tmp_path / "cliasrroot"
    (root / "policy").mkdir(parents=True)
    (root / "policy" / "policy.json").write_text(
        json.dumps(DEFAULT_POLICY_DICT, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return root


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """假 HOME：让默认 omlx_api_key 落在 tmp（read_secret 默认根）。"""
    home = tmp_path / "fakehome"
    secrets_dir = home / "Library" / "Application Support" / "Siftark" / "secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "omlx_api_key").write_text(f"{TEST_KEY}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(secrets_dir))
    return home


def _handler(
    request: httpx.Request,
) -> httpx.Response:
    if request.url.path == "/v1/models":
        return httpx.Response(200, json={"data": [{"id": "qwen3-asr"}]})
    if request.url.path == "/v1/audio/transcriptions":
        return httpx.Response(
            200,
            json={
                "text": "静音段",
                "segments": [{"start": 0.0, "end": 0.5, "text": "静音段"}],
            },
        )
    return httpx.Response(404)


def test_asr_probe_with_transcribe_authorization(
    probe_root: Path, fake_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    transport = RecordingTransport(_handler)
    monkeypatch.setattr("siftark.cli.app.ASR_TRANSPORT", transport)
    code = main(["asr-probe", "--root", str(probe_root), "--transcribe"])
    assert code == 0
    out = capsys.readouterr().out
    # 人读摘要 + JSON 行
    assert "provider: omlx" in out
    assert "模型 ID: qwen3-asr" in out
    assert "ASR_PROBE_JSON" in out
    caps_line = next(line for line in out.splitlines() if line.startswith("ASR_PROBE_JSON"))
    caps = json.loads(caps_line[len("ASR_PROBE_JSON ") :])
    assert caps["model_id"] == "qwen3-asr"
    assert caps["segment_timestamps"] is True
    assert caps["word_timestamps"] is False
    # 转写步真的跑了（models 1 + transcribe 1）
    assert transport.call_count == 2
    # 脱敏：key 绝不出现在输出
    assert TEST_KEY not in out


def test_asr_probe_without_transcribe_flag_denied_by_gate(
    probe_root: Path, fake_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    transport = RecordingTransport(_handler)
    monkeypatch.setattr("siftark.cli.app.ASR_TRANSPORT", transport)
    code = main(["asr-probe", "--root", str(probe_root)])
    assert code == 0
    out = capsys.readouterr().out
    assert "ASR_PROBE_JSON" in out
    assert any("闸门" in line for line in out.splitlines())
    transcribe_calls = [r for r in transport.sent if r.url.path == "/v1/audio/transcriptions"]
    assert transcribe_calls == []  # 未授权：转写 HTTP 一次都没发


def test_asr_probe_endpoint_outside_allowlist_exits_nonzero(
    tmp_path: Path, fake_home: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """端点不在白名单：探测无法开始，非 0 退出 + 脱敏错误（fail-closed）。"""
    root = tmp_path / "badroot"
    (root / "policy").mkdir(parents=True)
    doc = json.loads(json.dumps(DEFAULT_POLICY_DICT))
    doc["asr"]["endpoint"] = "http://127.0.0.1:9999/v1/audio/transcriptions"
    (root / "policy" / "policy.json").write_text(json.dumps(doc), encoding="utf-8")
    transport = RecordingTransport(_handler)
    monkeypatch.setattr("siftark.cli.app.ASR_TRANSPORT", transport)
    code = main(["asr-probe", "--root", str(root), "--transcribe"])
    assert code == 1
    err = capsys.readouterr().err
    assert "endpoint_forbidden" in err
    assert TEST_KEY not in err
    assert transport.call_count == 0
