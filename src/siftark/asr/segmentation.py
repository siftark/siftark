"""长音频分段（P2-A2）：ffmpeg 停顿探测 + 有界贪心分段 + 段提取。

核验报告 §7.2（Q02：分段、失败恢复、时间轴不漂移）的执行层落地：

- **先取真实时长**（``probe_duration``，ffprobe），不凭文件名/元数据猜；
- **按语音停顿或有界时长分段**（``plan_segments``）：silencedetect 找到的
  停顿点优先作为切点，窗口内无停顿则按 ``max_seg_s`` 硬切——§7.2 明示
  「有界时长」是停顿不可用时的合法退路（longform.py 在 detect_pauses
  失败时走该退路）；
- **保留原始时间轴**：段边界是全局秒；provider 返回的段时间戳是段内
  相对的，合并时加段起点（merge.py），全局时间轴不漂移；
- **相邻段重叠** ``overlap_s``（下一段起点 = 切点 - overlap_s），重叠区
  造成的重复文本由 merge.py 边界去重消除。

全 mock 可测：ffmpeg/ffprobe 一律 ``subprocess.run``（list argv、无 shell、
timeout 传递），测试 monkeypatch ``subprocess.run`` 即零真实调用。失败一律
:class:`SegmentationError` 脱敏类别（ffprobe_failed / ffmpeg_failed），不
回显 stderr 原文（argv/输出可能携带本机路径等环境信息）。
"""

from __future__ import annotations

import re
import subprocess
from bisect import bisect_right
from pathlib import Path

__all__ = [
    "EXTRACT_TIMEOUT_S",
    "PROBE_TIMEOUT_S",
    "SEGMENTATION_RULES_VERSION",
    "SegmentationError",
    "detect_pauses",
    "extract_segment",
    "plan_segments",
    "probe_duration",
]

#: 分段规则版本（缓存键成分之一：规则变了旧缓存必须失效，见 cache.py）
SEGMENTATION_RULES_VERSION = 1

#: 时长探测 / 停顿探测的子进程超时（秒）
PROBE_TIMEOUT_S = 120.0

#: 单段提取的子进程超时（秒）；按 ≤15min 段长留足余量
EXTRACT_TIMEOUT_S = 900.0

#: silencedetect 输出行格式（ffmpeg 写 stderr）
_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")


class SegmentationError(Exception):
    """ffmpeg/ffprobe 分段子系统失败的脱敏异常。

    ``category`` 封闭集合：ffprobe_failed / ffmpeg_failed（含二进制缺失、
    非零退出、超时、输出不可解析）。消息不携带 stderr/argv 原文。
    """

    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(f"segmentation error (category={category})")


def probe_duration(
    path: Path, *, ffprobe_bin: str = "ffprobe", timeout_s: float = PROBE_TIMEOUT_S
) -> float:
    """ffprobe 取音频真实时长（秒）。

    ``ffprobe -v error -show_entries format=duration``，stdout 即秒数。
    非零退出 / 超时 / 二进制缺失 / 输出不可解析 →
    SegmentationError("ffprobe_failed")。
    """
    argv = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SegmentationError("ffprobe_failed") from exc
    except OSError as exc:
        raise SegmentationError("ffprobe_failed") from exc
    if proc.returncode != 0:
        raise SegmentationError("ffprobe_failed")
    try:
        duration = float((proc.stdout or "").strip())
    except ValueError as exc:
        raise SegmentationError("ffprobe_failed") from exc
    if duration < 0:
        raise SegmentationError("ffprobe_failed")
    return duration


def detect_pauses(
    path: Path,
    *,
    noise_db: float = -35.0,
    min_pause_s: float = 0.6,
    ffmpeg_bin: str = "ffmpeg",
    timeout_s: float = PROBE_TIMEOUT_S,
    duration_s: float | None = None,
    max_seg_s: float = 900.0,
) -> tuple[float, ...]:
    """ffmpeg silencedetect 找停顿点，返回停顿**中点**列表（秒，升序）。

    ``-af silencedetect=noise=<noise_db>dB:d=<min_pause_s>`` 只报 ≥ min_pause_s
    的静音；成对的 ``silence_start`` / ``silence_end`` 取中点作为切点候选。
    文件尾部未闭合的静音（有 start 无 end）**丢弃**——文件末尾本来就是
    终止边界，其中点不可知也不需要。

    当 ``duration_s`` 已知且 ``duration_s <= max_seg_s``（默认 900.0 s）时，
    ``plan_segments`` 会产出单段并丢弃全部停顿，故直接返回 ``()`` 跳过
    ffmpeg silencedetect。

    非零退出 / 超时 → SegmentationError("ffmpeg_failed")（调用方可退化为
    无停顿硬切，见 longform.py）。
    """
    if duration_s is not None and duration_s <= max_seg_s:
        return ()
    argv = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-i",
        str(path),
        "-af",
        f"silencedetect=noise={noise_db}dB:d={min_pause_s}",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SegmentationError("ffmpeg_failed") from exc
    except OSError as exc:
        raise SegmentationError("ffmpeg_failed") from exc
    if proc.returncode != 0:
        raise SegmentationError("ffmpeg_failed")

    midpoints: list[float] = []
    open_start: float | None = None
    for line in (proc.stderr or "").splitlines():
        if match := _SILENCE_START_RE.search(line):
            open_start = float(match.group(1))
            continue
        if match := _SILENCE_END_RE.search(line):
            end = float(match.group(1))
            if open_start is not None:
                midpoints.append((open_start + end) / 2.0)
                open_start = None
    return tuple(midpoints)


def plan_segments(
    duration_s: float,
    pauses: tuple[float, ...],
    *,
    max_seg_s: float = 900.0,
    overlap_s: float = 2.0,
) -> tuple[tuple[float, float], ...]:
    """贪心分段：停顿点优先、窗口内无停顿硬切、相邻段重叠 overlap_s。

    从当前位置 ``start`` 起在 ``(start, start + max_seg_s]`` 内选**最靠后**的
    停顿点作切点；无候选停顿则在 ``start + max_seg_s`` 硬切；下一段起点 =
    切点 - overlap_s（切点需严格晚于 start + overlap_s，保证起点单调推进
    不死循环）。``start + max_seg_s >= duration`` 时收尾段直达终点。

    保证（任务卡验收）：首段从 0 起；每段长度 ≤ max_seg_s（任务卡的宽松上界
    是 max_seg_s + overlap_s，本实现更强）；起点严格递增；相邻段重叠恰为
    overlap_s（或首尾相接）；并集完整覆盖 ``[0, duration_s]``。

    :raises ValueError: max_seg_s ≤ 0、overlap_s < 0 或 max_seg_s ≤ overlap_s。
    """
    if max_seg_s <= 0:
        raise ValueError(f"max_seg_s must be > 0, got {max_seg_s}")
    if overlap_s < 0:
        raise ValueError(f"overlap_s must be >= 0, got {overlap_s}")
    if max_seg_s <= overlap_s:
        raise ValueError(f"max_seg_s ({max_seg_s}) must exceed overlap_s ({overlap_s})")
    if duration_s <= 0:
        return ()

    sorted_pauses = sorted(float(p) for p in pauses)
    spans: list[tuple[float, float]] = []
    start = 0.0
    while start < duration_s:
        limit = start + max_seg_s
        if limit >= duration_s:
            spans.append((start, duration_s))
            break
        # 候选停顿：严格晚于 start + overlap_s（否则下一段起点不推进）且 ≤ limit
        lo = start + overlap_s
        i = bisect_right(sorted_pauses, limit) - 1
        while i >= 0 and sorted_pauses[i] <= lo:
            i -= 1
        cut = sorted_pauses[i] if i >= 0 else limit  # 无停顿候选 → max_seg_s 硬切
        spans.append((start, cut))
        start = cut - overlap_s
    return tuple(spans)


def extract_segment(
    path: Path,
    start_s: float,
    end_s: float,
    dest: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    timeout_s: float = EXTRACT_TIMEOUT_S,
) -> Path:
    """提取 ``[start_s, end_s)`` 音频段到 dest（存在即返回 dest）。

    ``-vn -ac 1 -ar 16000`` 输出单声道 16 kHz WAV——ASR 模型的通用输入口径
    （oMLX/Whisper 系模型均按 16 kHz 单声道重采样，此处前置统一，避免上游
    二次重采样引入的口径差）。

    非零退出 / 超时 / dest 未产出 → SegmentationError("ffmpeg_failed")。
    """
    argv = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        str(start_s),
        "-i",
        str(path),
        "-t",
        str(end_s - start_s),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        str(dest),
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SegmentationError("ffmpeg_failed") from exc
    except OSError as exc:
        raise SegmentationError("ffmpeg_failed") from exc
    if proc.returncode != 0 or not dest.is_file():
        raise SegmentationError("ffmpeg_failed")
    return dest
