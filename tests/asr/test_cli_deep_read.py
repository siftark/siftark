"""CLI 冒烟：clipctl deep-read（mock transport + mock ffmpeg，零真实网络/子进程）。

全链走真实 service → run_deep_read → OmlxAsrProvider(TRANSPORT 注入)：
授权 job → 音频提取（mock ffmpeg）→ 3 段转写（MockTransport）→ 落库 →
completed 输出。负例：无 awaiting job → 非零退出 + 如实错误。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from deeplib import TEXTS, install_deep_ffmpeg_fakes, seed_imported_video
from helpers import TEST_KEY, RecordingTransport


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """假 HOME：让默认 omlx_api_key 落在 tmp（provider key 检查用）。"""
    home = tmp_path / "fakehome"
    secrets_dir = home / "Library" / "Application Support" / "Siftark" / "secrets"
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "omlx_api_key").write_text(f"{TEST_KEY}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(secrets_dir))
    return home


@pytest.fixture
def transport() -> RecordingTransport:
    """models + 每次转写返回一段固定文本（与 A2 三段切分对齐）。"""
    counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            # model 必填（docs/omlx-probe.md）：model_id 未定时 transcribe
            # 懒解析走这里；不消耗 counter（三段文本仍按转写调用序递增）
            return httpx.Response(200, json={"data": [{"id": "qwen3-asr"}]})
        assert request.url.path == "/v1/audio/transcriptions"
        idx = counter["n"]
        counter["n"] += 1
        text = TEXTS[idx] if idx < len(TEXTS) else "默认文本。"
        return httpx.Response(
            200,
            json={
                "text": text,
                "segments": [{"start": 0.0, "end": 1.0, "text": text}],
                "model": "qwen3-asr",
            },
        )

    return RecordingTransport(handler)


def test_cli_deep_read_full_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_home: Path,
    transport: RecordingTransport,
    capsys,
) -> None:
    from siftark.cli.app import main

    install_deep_ffmpeg_fakes(monkeypatch)
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", transport)
    seed = seed_imported_video(tmp_path)  # asr 已授权，awaiting_deep_read

    code = main(["deep-read", "--root", str(seed.library_root), seed.resource_id])

    assert code == 0
    out = capsys.readouterr().out
    assert "状态: completed" in out
    assert "覆盖度: local_transcript" in out
    assert "缺失: 无" in out
    assert "documents 行数: 3" in out
    assert out.count("转写产物: captures/") == 2
    assert "下一步: 已入库，可 search/read" in out
    # 转写真实 HTTP 恰 3 次（三段各一次）+ 首段前恰 1 次 /v1/models 懒解析
    # （model 必填，实测 422；解析结果缓存，后续段零额外探测）；
    # key 只在请求头，绝不进输出
    posts = [r for r in transport.sent if r.url.path == "/v1/audio/transcriptions"]
    models_gets = [r for r in transport.sent if r.url.path == "/v1/models"]
    assert len(posts) == 3
    assert len(models_gets) == 1
    assert transport.call_count == 4
    assert TEST_KEY not in out
    # documents 真实入库（可检索）
    rows = seed.conn.execute(
        "SELECT COUNT(*) FROM documents WHERE capture_id=?", (seed.capture_id,)
    ).fetchone()
    assert rows[0] == 3


def test_cli_deep_read_without_awaiting_job_exits_nonzero(
    tmp_path: Path, fake_home: Path, transport: RecordingTransport, capsys
) -> None:
    from siftark.cli.app import main

    seed = seed_imported_video(tmp_path, with_media=False)
    # 先把 job 推离 awaiting_deep_read（模拟没有待深读任务的资源）
    from siftark.jobs import JobState

    seed.queue.transition(seed.job_id, JobState.PROCESSING)
    seed.queue.transition(seed.job_id, JobState.COMPLETED)

    code = main(["deep-read", "--root", str(seed.library_root), seed.resource_id])

    assert code == 1
    err = capsys.readouterr().err
    assert "没有 awaiting_deep_read 的活跃 job" in err
