"""segmentation：ffprobe 时长 / silencedetect 停顿 / 贪心分段 / 段提取。

全离线：monkeypatch ``subprocess.run``（list argv 捕获 + 假 CompletedProcess），
零真实 ffmpeg/ffprobe 调用。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from siftark.asr.segmentation import (
    SegmentationError,
    detect_pauses,
    extract_segment,
    plan_segments,
    probe_duration,
)

# --------------------------------------------------------------------- 工具


def _completed(argv: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------- probe_duration


def test_probe_duration_parses_stdout(monkeypatch) -> None:
    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return _completed(argv, stdout="2000.480000\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert probe_duration(Path("a.m4a")) == pytest.approx(2000.48)
    argv = seen[0]
    assert argv[0] == "ffprobe"
    assert "-show_entries" in argv and "format=duration" in argv
    assert str(Path("a.m4a")) in argv
    assert "-v" in argv and "error" in argv


def test_probe_duration_nonzero_exit(monkeypatch) -> None:
    def fake_run(argv, **kwargs):
        return _completed(argv, returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(SegmentationError) as excinfo:
        probe_duration(Path("a.m4a"))
    assert excinfo.value.category == "ffprobe_failed"


def test_probe_duration_malformed_stdout(monkeypatch) -> None:
    def fake_run(argv, **kwargs):
        return _completed(argv, stdout="N/A\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(SegmentationError) as excinfo:
        probe_duration(Path("a.m4a"))
    assert excinfo.value.category == "ffprobe_failed"


def test_probe_duration_oserror_and_timeout(monkeypatch) -> None:
    def raise_os(argv, **kwargs):
        raise OSError("no such binary")

    monkeypatch.setattr(subprocess, "run", raise_os)
    with pytest.raises(SegmentationError):
        probe_duration(Path("a.m4a"))

    def raise_timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(SegmentationError) as excinfo:
        probe_duration(Path("a.m4a"))
    assert excinfo.value.category == "ffprobe_failed"


# ---------------------------------------------------------------- detect_pauses

_SILENCE_STDERR = (
    "[silencedetect @ 0x7fa] silence_start: 100.5\n"
    "[silencedetect @ 0x7fa] silence_end: 101.9 | silence_duration: 1.4\n"
    "[silencedetect @ 0x7fa] silence_start: 900.1\n"
    "[silencedetect @ 0x7fa] silence_end: 902.3 | silence_duration: 2.2\n"
    "[silencedetect @ 0x7fa] silence_start: 1500.0\n"  # 文件尾部未闭合静音
)


def test_detect_pauses_midpoints(monkeypatch) -> None:
    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return _completed(argv, stderr=_SILENCE_STDERR)

    monkeypatch.setattr(subprocess, "run", fake_run)
    pauses = detect_pauses(Path("a.m4a"))
    assert pauses == pytest.approx((101.2, 901.2))
    # 尾部未闭合静音（只有 silence_start）不产出中点
    argv = seen[0]
    assert argv[0] == "ffmpeg"
    assert "silencedetect=noise=-35.0dB:d=0.6" in argv
    assert str(Path("a.m4a")) in argv


def test_detect_pauses_skips_ffmpeg_when_within_max_seg(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return _completed(argv, stderr=_SILENCE_STDERR)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert detect_pauses(Path("short.m4a"), duration_s=300.0) == ()
    assert detect_pauses(Path("exact.m4a"), duration_s=900.0) == ()
    assert calls == []
    assert detect_pauses(Path("long.m4a"), duration_s=901.0) == pytest.approx((101.2, 901.2))
    assert len(calls) == 1


def test_detect_pauses_custom_params_in_argv(monkeypatch) -> None:
    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(argv)
        return _completed(argv, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert detect_pauses(Path("a.wav"), noise_db=-40.0, min_pause_s=1.0) == ()
    assert "silencedetect=noise=-40.0dB:d=1.0" in seen[0]


def test_detect_pauses_failure_categories(monkeypatch) -> None:
    def failing(argv, **kwargs):
        return _completed(argv, returncode=1)

    monkeypatch.setattr(subprocess, "run", failing)
    with pytest.raises(SegmentationError) as excinfo:
        detect_pauses(Path("a.m4a"))
    assert excinfo.value.category == "ffmpeg_failed"

    def raise_timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(SegmentationError) as excinfo:
        detect_pauses(Path("a.m4a"))
    assert excinfo.value.category == "ffmpeg_failed"


# ---------------------------------------------------------------- plan_segments


def test_plan_segments_short_audio_single_segment() -> None:
    assert plan_segments(600.0, ()) == ((0.0, 600.0),)


def test_plan_segments_exactly_max_is_single() -> None:
    assert plan_segments(900.0, ()) == ((0.0, 900.0),)


def test_plan_segments_hard_cut_without_pauses() -> None:
    spans = plan_segments(2600.0, ())
    assert spans == ((0.0, 900.0), (898.0, 1798.0), (1796.0, 2600.0))


def test_plan_segments_prefers_latest_pause_in_window() -> None:
    # 窗口 (0, 900] 内停顿 {100, 850}：取最靠后的 850 切；下一段起点 848
    spans = plan_segments(2000.0, (100.0, 850.0))
    assert spans[0] == (0.0, 850.0)
    assert spans[1][0] == pytest.approx(848.0)


def test_plan_segments_pause_must_be_beyond_overlap() -> None:
    # 停顿 849.9 在第一窗口内可用；第二窗口的 lo = 847.9 + 2.0 = 849.9，
    # 候选须严格 > lo —— 同一停顿不可复用，第二段退化为硬切
    spans = plan_segments(2000.0, (849.9,))
    assert spans[0] == (0.0, 849.9)
    assert spans[1] == (847.9, 1747.9)
    assert spans[2] == (1745.9, 2000.0)


def test_plan_segments_nonpositive_duration() -> None:
    assert plan_segments(0.0, (10.0,)) == ()
    assert plan_segments(-5.0, ()) == ()


def test_plan_segments_invalid_config() -> None:
    with pytest.raises(ValueError):
        plan_segments(100.0, (), max_seg_s=0)
    with pytest.raises(ValueError):
        plan_segments(100.0, (), overlap_s=-1)
    with pytest.raises(ValueError):
        plan_segments(100.0, (), max_seg_s=2.0, overlap_s=2.0)


def test_plan_segments_invariants_on_hard_cuts() -> None:
    duration = 4000.0
    spans = plan_segments(duration, ())
    assert spans[0][0] == 0.0
    assert spans[-1][1] == duration
    for i, (start, end) in enumerate(spans):
        assert end - start <= 900.0  # 段长 ≤ max_seg_s（比任务卡的宽松上界更强）
        if i > 0:
            prev_start, prev_end = spans[i - 1]
            assert start > prev_start  # 起点严格递增（不死循环）
            assert start <= prev_end  # 不留洞（重叠或恰好相接）
            assert start == pytest.approx(prev_end - 2.0)  # 重叠恰为 overlap_s


def test_plan_segments_invariants_with_pauses() -> None:
    duration = 5000.0
    pauses = (120.0, 930.0, 1750.0, 2900.0, 3900.0)
    spans = plan_segments(duration, pauses)
    assert spans[0][0] == 0.0
    assert spans[-1][1] == duration
    covered = spans[0][0]
    for start, end in spans:
        assert start <= covered + 1e-9  # 无洞
        covered = end
    assert covered == duration
    # 全部切点（末段除外）都落在停顿点上，或退化为硬切边界
    cut_points = {span[1] for span in spans[:-1]}
    for cut in cut_points:
        assert cut in pauses or cut in {start + 900.0 for start, _ in spans[:-1]}


# ---------------------------------------------------------------- extract_segment


def test_extract_segment_argv_and_dest(monkeypatch, tmp_path: Path) -> None:
    dest = tmp_path / "seg-0000.wav"
    seen: dict[str, list[str]] = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        dest.write_bytes(b"RIFF-fake-wav")
        return _completed(argv)

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = extract_segment(Path("in.m4a"), 12.5, 92.5, dest)
    assert out == dest
    argv = seen["argv"]
    assert argv[0] == "ffmpeg"
    assert argv[argv.index("-ss") + 1] == "12.5"
    assert argv[argv.index("-t") + 1] == "80.0"
    assert argv[argv.index("-ac") + 1] == "1"
    assert argv[argv.index("-ar") + 1] == "16000"
    assert "-vn" in argv
    assert str(dest) in argv
    assert str(Path("in.m4a")) in argv


def test_extract_segment_failures(monkeypatch, tmp_path: Path) -> None:
    dest = tmp_path / "seg-0001.wav"

    def nonzero(argv, **kwargs):
        return _completed(argv, returncode=1)

    monkeypatch.setattr(subprocess, "run", nonzero)
    with pytest.raises(SegmentationError) as excinfo:
        extract_segment(Path("in.m4a"), 0.0, 10.0, dest)
    assert excinfo.value.category == "ffmpeg_failed"

    def no_output(argv, **kwargs):  # 退出码 0 但产物没落盘
        return _completed(argv)

    monkeypatch.setattr(subprocess, "run", no_output)
    with pytest.raises(SegmentationError):
        extract_segment(Path("in.m4a"), 0.0, 10.0, dest)

    def raise_timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

    monkeypatch.setattr(subprocess, "run", raise_timeout)
    with pytest.raises(SegmentationError) as excinfo:
        extract_segment(Path("in.m4a"), 0.0, 10.0, dest)
    assert excinfo.value.category == "ffmpeg_failed"
