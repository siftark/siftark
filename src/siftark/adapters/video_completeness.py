"""字幕完整性检查（任务卡 P2-B2）：视频时长 vs 字幕覆盖比对。

核验报告 §4.2/§7.1：字幕错集、后半段缺失或只有开头广告，必须在生成
摘要**前**发现——本模块就是那道防线。纯函数、零副作用：pipeline 在
写字幕 artifacts 后调用，结果落 captures.coverage_complete / missing
与 manifest.coverage（落库点见 pipeline._capture_with_subtitle）。

判定语义（宁可如实标注不可判定，也不猜）：

- ``subtitle_tail``：时长已知且 tail_gap > max(30s, 10% 时长)——长视频
  只读到前十分钟这类情形（P05 用例）；
- ``subtitle_sparse``：时长已知且覆盖比例 < 0.5（错集 / 抽稀字幕）；
- ``subtitle_empty``：没有任何可用时间段（零覆盖的精确说法，不再叠加
  tail/sparse 标签）；
- ``duration_unknown``：时长未知——**不判** tail/sparse（没有分母硬算
  比例就是编数据），covered_ratio 记 -1。

head_gap 只记录不参与判定（任务卡只定义 tail 缺失；「开头广告型」——
head 大但 tail 正常——不算 incomplete，证据已在 head_gap_s 字段里，
怎么用是上层的事）。时间段先做区间并集（排序 + 合并重叠/相接）再算
覆盖秒数，重复 cue 不重复计数。

``parse_subtitle_timings`` 解析失败 / 空 / 未知格式一律返回空元组，
不 raise：完整性检查是质量防线不是致命错误，调用方按零覆盖处理；
原文另有 subtitle_raw artifact 存档，可人工复核。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass

__all__ = [
    "COVERED_MIN_RATIO",
    "TAIL_GAP_RATIO",
    "TAIL_GAP_WARN_S",
    "SubtitleCoverage",
    "check",
    "parse_subtitle_timings",
]

#: tail 缺失判定的绝对阈值（秒）：末字幕结束后还有超过这么多没字幕 → 疑后半缺失
TAIL_GAP_WARN_S = 30.0

#: tail 缺失判定的相对阈值：tail_gap 超过时长的该比例 → 疑后半缺失
TAIL_GAP_RATIO = 0.10

#: 覆盖比例下限：去重合并后覆盖秒数 / 时长 低于该值 → 疑错集/抽稀
COVERED_MIN_RATIO = 0.5

#: VTT cue 时间轴行：``[HH:]MM:SS.mmm --> [HH:]MM:SS.mmm``。毫秒分隔符
#: 逗号/点都收（SRT 习惯逗号，转 VTT 时常见残留）；小时段可省略；行尾
#: cue settings（如 ``align:start``）不影响 match。
_VTT_CUE = re.compile(
    r"^\s*(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[.,](\d{3})"
    r"\s*-->\s*"
    r"(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[.,](\d{3})"
)


@dataclass(frozen=True, slots=True)
class SubtitleCoverage:
    """一次完整性比对的结论（pipeline 落库 / manifest 同步用）。

    - ``covered_ratio``：去重合并后覆盖秒数 / 时长；时长未知 → -1.0
      （区分「没覆盖」与「没法算」）。上游字幕越界时可能 > 1，如实呈现
      不截断——那是「时长与字幕不一致」的另一类数据信号。
    - ``tail_gap_s``：时长 - 最大字幕结束时间（负值归 0）；时长未知 → -1.0。
    - ``head_gap_s``：最小字幕开始时间（负值归 0）；只记录不判定。
    - ``missing``：缺失证据标签（subtitle_tail / subtitle_sparse /
      subtitle_empty / duration_unknown），空元组 = 完整。
    - ``duration_s``：参与比对的时长；None 或 <=0 的输入归一为 None。
    """

    covered_ratio: float
    tail_gap_s: float
    head_gap_s: float
    missing: tuple[str, ...]
    duration_s: float | None


def _timings_from_bili_json(raw_text: str) -> tuple[tuple[float, float], ...]:
    """B站原生 JSON（body 列表 {from,to}，单位秒）→ 时间段元组。"""
    try:
        data = json.loads(raw_text)
    except ValueError:  # JSONDecodeError 是其子类；坏 JSON 不 raise
        return ()
    body = data.get("body") if isinstance(data, dict) else None
    if not isinstance(body, list):
        return ()
    timings: list[tuple[float, float]] = []
    for item in body:
        if not isinstance(item, dict):
            continue
        try:
            start = float(item["from"])
            end = float(item["to"])
        except (KeyError, TypeError, ValueError):
            continue  # 缺 from/to / 非数值：跳过该条，不拖垮整份字幕
        timings.append((start, end))
    return tuple(timings)


def _vtt_seconds(hours: str | None, minutes: str, seconds: str, millis: str) -> float:
    """VTT 时间戳分量 → 秒。"""
    total = int(minutes) * 60 + int(seconds) + int(millis) / 1000
    if hours is not None:
        total += int(hours) * 3600
    return total


def _timings_from_vtt(raw_text: str) -> tuple[tuple[float, float], ...]:
    """VTT cue 时间戳行 → 时间段元组（逐行扫描，无 cue 的行跳过）。"""
    timings: list[tuple[float, float]] = []
    for line in raw_text.splitlines():
        match = _VTT_CUE.match(line)
        if match is None:
            continue
        start = _vtt_seconds(match.group(1), match.group(2), match.group(3), match.group(4))
        end = _vtt_seconds(match.group(5), match.group(6), match.group(7), match.group(8))
        timings.append((start, end))
    return tuple(timings)


def parse_subtitle_timings(raw_text: str, fmt: str) -> tuple[tuple[float, float], ...]:
    """字幕原文 → 时间段元组（单位秒，``(start, end)`` 逐 cue）。

    :param raw_text: 字幕原文（subtitle_raw artifact 的内容）
    :param fmt: ``read_subtitle_payload`` 的格式标记——``json``（B站原生）
        或 ``vtt``；其余（含未知格式）→ 空元组。
    :return: 时间段元组；解析失败 / 空 / 未知格式 → 空元组（不 raise）。
    """
    if fmt == "json":
        return _timings_from_bili_json(raw_text)
    if fmt == "vtt":
        return _timings_from_vtt(raw_text)
    return ()


def _merge_overlaps(
    timings: Iterable[tuple[float, float]],
) -> tuple[tuple[float, float], ...]:
    """排序 + 合并重叠/相接区间 → 不相交区间并集。

    零长 / 负长段自然丢弃（对覆盖秒数与首末时刻均无贡献）。
    """
    spans = sorted(span for span in ((float(s), float(e)) for s, e in timings) if span[1] > span[0])
    merged: list[list[float]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return tuple((start, end) for start, end in merged)


def check(duration_s: float | None, timings: Iterable[tuple[float, float]]) -> SubtitleCoverage:
    """时长 vs 字幕覆盖 → :class:`SubtitleCoverage`（纯函数，不 raise）。

    :param duration_s: 视频时长（秒）；None 或 <=0 视为未知（dump-json 缺
        duration 时 meta 层给 0.0——没有分母就不硬算比例）。
    :param timings: ``parse_subtitle_timings`` 产出的时间段（任意可迭代）。
    """
    merged = _merge_overlaps(timings)
    covered_s = sum(end - start for start, end in merged)
    if duration_s is None or duration_s <= 0:
        return SubtitleCoverage(
            covered_ratio=-1.0,
            tail_gap_s=-1.0,
            head_gap_s=-1.0,
            missing=("duration_unknown",),
            duration_s=None,
        )
    max_end = merged[-1][1] if merged else 0.0
    min_start = merged[0][0] if merged else 0.0
    tail_gap_s = max(0.0, duration_s - max_end)
    head_gap_s = max(0.0, min_start)
    covered_ratio = covered_s / duration_s
    missing: list[str] = []
    if not merged:
        missing.append("subtitle_empty")
    else:
        if tail_gap_s > max(TAIL_GAP_WARN_S, TAIL_GAP_RATIO * duration_s):
            missing.append("subtitle_tail")
        if covered_ratio < COVERED_MIN_RATIO:
            missing.append("subtitle_sparse")
    return SubtitleCoverage(
        covered_ratio=covered_ratio,
        tail_gap_s=tail_gap_s,
        head_gap_s=head_gap_s,
        missing=tuple(missing),
        duration_s=duration_s,
    )
