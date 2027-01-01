"""longform 端到端：假 provider + mock ffmpeg（零真实子进程/零网络）。

覆盖：全成功合并 + 缓存写入；二跑缓存命中（provider 0 调用）；中段失败
（failed_segments + missing_spans + 其余段保留）；全失败不 raise；换模型
缓存未命中；停顿探测失败退化为硬切；零时长如实返回。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from siftark.asr.longform import LongformOutcome, transcribe_long
from siftark.asr.merge import MergeOutcome
from siftark.asr.provider import AsrError, TranscriptResult, TranscriptSegment

AUDIO_BYTES = b"fake-long-audio-bytes-for-cache-key"


class FakeProvider:
    """离线假 provider：脚本化返回值 / 指定段号抛 AsrError / 调用留档。"""

    provider_name = "fake"

    def __init__(
        self,
        texts: tuple[str, ...] = (),
        fail_indexes: frozenset[int] = frozenset(),
        model_id: str | None = "fake-asr-1",
    ) -> None:
        self.model_id = model_id
        self.texts = texts
        self.fail_indexes = fail_indexes
        self.calls: list[Path] = []

    def transcribe(self, audio_path: Path, *, language: str | None = None, timeout_s: float = 600):
        idx = len(self.calls)
        self.calls.append(audio_path)
        if idx in self.fail_indexes:
            raise AsrError("upstream_error")
        text = self.texts[idx] if idx < len(self.texts) else "默认文本。"
        return TranscriptResult(
            segments=(TranscriptSegment(0, 1000, text),),
            raw_text=text,
            time_alignment="segment",
            coverage_status="complete",
            model_revision=self.model_id,
            error_category=None,
        )


def install_ffmpeg_fakes(
    monkeypatch,
    *,
    duration_s: float,
    silence_stderr: str = "",
    extract_fail_indexes: frozenset[int] = frozenset(),
) -> list[list[str]]:
    """mock subprocess.run：ffprobe 给时长、-af 是 silencedetect、-ss 是段提取。"""
    argv_log: list[list[str]] = []

    def fake_run(argv, **kwargs):
        argv_log.append(list(argv))
        if argv[0] == "ffprobe":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{duration_s}\n", stderr="")
        if "-af" in argv:  # silencedetect 探测
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr=silence_stderr)
        if "-ss" in argv:  # 段提取
            extract_calls = [a for a in argv_log if a[0] == "ffmpeg" and "-ss" in a]
            if len(extract_calls) - 1 in extract_fail_indexes:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="extract boom")
            Path(argv[-1]).write_bytes(b"RIFF-fake-seg")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return argv_log


@pytest.fixture
def audio_path(tmp_path: Path) -> Path:
    path = tmp_path / "long-audio.m4a"
    path.write_bytes(AUDIO_BYTES)
    return path


TEXTS = (
    "上半场我们讨论了货币政策的三个工具。",
    "下半场的话题转到财政赤字的可持续性。",
    "最后用五分钟总结今天的核心结论。",
)
# duration 2000s / max 900s / overlap 2s / 无停顿 → 三段硬切
EXPECTED_SPANS = ((0.0, 900.0), (898.0, 1798.0), (1796.0, 2000.0))


# ------------------------------------------------------------------ 全成功


def test_full_success_merges_and_caches(monkeypatch, audio_path: Path, tmp_path: Path) -> None:
    install_ffmpeg_fakes(monkeypatch, duration_s=2000.0)
    provider = FakeProvider(TEXTS)
    cache_root = tmp_path / "library"
    progress: list[tuple[int, int, tuple[float, float]]] = []

    outcome = transcribe_long(
        provider,
        audio_path,
        cache_root=cache_root,
        progress_cb=lambda i, n, span: progress.append((i, n, span)),
    )

    assert isinstance(outcome, LongformOutcome)
    assert isinstance(outcome.result, MergeOutcome)
    assert outcome.cache_hit is False
    assert outcome.segments_n == 3
    assert outcome.failed_segments == ()
    assert outcome.result.missing_spans == ()
    assert outcome.result.result.raw_text == "\n".join(TEXTS)
    assert outcome.result.result.coverage_status == "complete"
    # 时间轴 = 段起点 + 段内偏移（0 / 898s / 1796s）
    starts = [s.start_ms for s in outcome.result.result.segments]
    assert starts == [0, 898_000, 1_796_000]
    # 每段调用一次 provider，且拿到的是提取出的段文件
    assert [p.name for p in provider.calls] == ["seg-0000.wav", "seg-0001.wav", "seg-0002.wav"]
    assert progress == [(i, 3, span) for i, span in enumerate(EXPECTED_SPANS)]
    # 缓存落盘（库根下 cache/asr/，恰一个键文件）
    cache_dir = cache_root / "cache" / "asr"
    assert len(list(cache_dir.glob("*.json"))) == 1


def test_second_run_hits_cache_with_zero_provider_calls(
    monkeypatch, audio_path: Path, tmp_path: Path
) -> None:
    install_ffmpeg_fakes(monkeypatch, duration_s=2000.0)
    cache_root = tmp_path / "library"
    first = transcribe_long(FakeProvider(TEXTS), audio_path, cache_root=cache_root)

    fresh_provider = FakeProvider(TEXTS)  # 全新 provider：调用计数从 0 开始
    second = transcribe_long(fresh_provider, audio_path, cache_root=cache_root)

    assert second.cache_hit is True
    assert fresh_provider.calls == []  # provider 0 次调用
    assert second.result.result == first.result.result  # 结果原样还原
    assert second.segments_n == 3  # 元数据从 merge_meta 还原
    assert second.failed_segments == ()
    assert second.result.missing_spans == ()


# ------------------------------------------------------------------ 部分失败


def test_middle_segment_failure_reported_others_kept(
    monkeypatch, audio_path: Path, tmp_path: Path
) -> None:
    install_ffmpeg_fakes(monkeypatch, duration_s=2000.0)
    cache_root = tmp_path / "library"
    provider = FakeProvider(TEXTS, fail_indexes=frozenset({1}))

    outcome = transcribe_long(provider, audio_path, cache_root=cache_root)

    assert outcome.failed_segments == (1,)
    assert outcome.result.missing_spans == ((898.0, 1798.0),)
    # 其余段文本原样保留，绝不用邻段内容填补空洞
    assert outcome.result.result.raw_text == TEXTS[0] + "\n" + TEXTS[2]
    assert outcome.result.result.coverage_status == "partial"
    assert outcome.result.result.error_category == "upstream_error"  # 透传
    assert len(provider.calls) == 3  # 失败后继续处理后续段
    # 部分失败结果也写入缓存（已成功段不重转）；失败清单在 meta 里
    outcome2 = transcribe_long(FakeProvider(TEXTS), audio_path, cache_root=cache_root)
    assert outcome2.cache_hit is True
    assert outcome2.failed_segments == (1,)
    assert outcome2.result.missing_spans == ((898.0, 1798.0),)


def test_extract_failure_counts_as_segment_failure(
    monkeypatch, audio_path: Path, tmp_path: Path
) -> None:
    """ffmpeg 段提取失败同样只算单段失败（ffmpeg_failed），不炸全局。"""
    install_ffmpeg_fakes(monkeypatch, duration_s=2000.0, extract_fail_indexes=frozenset({1}))
    provider = FakeProvider(TEXTS)

    outcome = transcribe_long(provider, audio_path, cache_root=tmp_path / "library")

    assert outcome.failed_segments == (1,)
    assert outcome.result.missing_spans == ((898.0, 1798.0),)
    # 第 2 段没到 provider（提取就失败了）
    assert [p.name for p in provider.calls] == ["seg-0000.wav", "seg-0002.wav"]
    assert outcome.result.result.error_category == "ffmpeg_failed"


def test_all_segments_failed_does_not_raise(
    monkeypatch, audio_path: Path, tmp_path: Path
) -> None:
    install_ffmpeg_fakes(monkeypatch, duration_s=2000.0)
    provider = FakeProvider(TEXTS, fail_indexes=frozenset({0, 1, 2}))

    outcome = transcribe_long(provider, audio_path, cache_root=tmp_path / "library")

    assert outcome.failed_segments == (0, 1, 2)
    assert outcome.result.missing_spans == EXPECTED_SPANS
    assert outcome.result.result.coverage_status == "unknown"
    assert outcome.result.result.segments == ()
    assert outcome.result.result.raw_text is None


# ------------------------------------------------------------------ 键成分


def test_model_change_misses_cache(monkeypatch, audio_path: Path, tmp_path: Path) -> None:
    install_ffmpeg_fakes(monkeypatch, duration_s=2000.0)
    cache_root = tmp_path / "library"
    transcribe_long(FakeProvider(TEXTS, model_id="model-a"), audio_path, cache_root=cache_root)

    provider_b = FakeProvider(TEXTS, model_id="model-b")
    outcome = transcribe_long(provider_b, audio_path, cache_root=cache_root)

    assert outcome.cache_hit is False  # §7.2：模型变了旧转写绝不复用
    assert len(provider_b.calls) == 3
    assert len(list((cache_root / "cache" / "asr").glob("*.json"))) == 2


def test_model_hint_used_when_provider_has_no_model(
    monkeypatch, audio_path: Path, tmp_path: Path
) -> None:
    install_ffmpeg_fakes(monkeypatch, duration_s=600.0)  # 单段
    provider = FakeProvider(("短音频。",), model_id=None)
    cache_root = tmp_path / "library"
    transcribe_long(provider, audio_path, cache_root=cache_root, model_hint="hinted-model")

    # 同 hint 二跑命中；无 hint（unknown-model 占位）未命中
    again = transcribe_long(
        FakeProvider(("短音频。",), model_id=None), audio_path, cache_root=cache_root,
        model_hint="hinted-model",
    )
    assert again.cache_hit is True
    fallback = transcribe_long(
        FakeProvider(("短音频。",), model_id=None), audio_path, cache_root=cache_root
    )
    assert fallback.cache_hit is False  # unknown-model 与 hinted-model 不同键


# ------------------------------------------------------------------ 退化路径


def test_pause_detection_failure_falls_back_to_hard_cut(
    monkeypatch, audio_path: Path, tmp_path: Path
) -> None:
    """silencedetect 失败 → §7.2 允许的有界时长硬切；退化事实进缓存 meta。"""
    import json

    def fake_run(argv, **kwargs):
        if argv[0] == "ffprobe":
            return subprocess.CompletedProcess(argv, 0, stdout="2000.0\n", stderr="")
        if "-af" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="detector broke")
        Path(argv[-1]).write_bytes(b"RIFF")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cache_root = tmp_path / "library"
    outcome = transcribe_long(FakeProvider(TEXTS), audio_path, cache_root=cache_root)

    assert outcome.segments_n == 3  # 与无停顿硬切一致
    assert outcome.failed_segments == ()
    doc = json.loads(next((cache_root / "cache" / "asr").glob("*.json")).read_text())
    assert doc["merge_meta"]["pause_detection"] == "fallback_hard_cut"


def test_zero_duration_returns_empty_outcome(
    monkeypatch, audio_path: Path, tmp_path: Path
) -> None:
    install_ffmpeg_fakes(monkeypatch, duration_s=0.0)
    provider = FakeProvider(TEXTS)

    outcome = transcribe_long(provider, audio_path, cache_root=tmp_path / "library")

    assert outcome.segments_n == 0
    assert provider.calls == []
    assert outcome.result.result.coverage_status == "unknown"


def test_single_segment_wav_skips_reextraction_and_auto_language(
    monkeypatch, tmp_path: Path
) -> None:
    """ADAPT-BUG-21: single-segment WAV reuses input directly; language='auto' sends None."""
    wav_path = tmp_path / "already.wav"
    wav_path.write_bytes(b"RIFF" + b"\x00" * 32)
    argv_log = install_ffmpeg_fakes(monkeypatch, duration_s=12.0)
    seen_langs: list[str | None] = []

    class CaptureProvider(FakeProvider):
        def transcribe(
            self, audio_path: Path, *, language: str | None = None, timeout_s: float = 600
        ):
            seen_langs.append(language)
            return super().transcribe(audio_path, language=language, timeout_s=timeout_s)

    provider = CaptureProvider(("hello",))
    outcome = transcribe_long(
        provider, wav_path, cache_root=tmp_path / "library", language="auto"
    )
    assert outcome.segments_n == 1
    assert provider.calls == [wav_path]
    assert seen_langs == [None]
    assert not any(a[0] == "ffmpeg" and "-ss" in a for a in argv_log)
