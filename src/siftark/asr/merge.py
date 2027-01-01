"""段级转写合并（P2-A2）：全局时间轴、边界去重、失败段如实上报。

核验报告 §7.2 的三条纪律在本模块执行层落地：

- **保留原始时间轴**：provider 返回的段时间戳是**段内相对**的，合并时加
  段起点（秒 → 毫秒）还原全局时间轴；段内缺失时间戳保持 None，不编造；
- **相邻段重叠去重**：分段时相邻段重叠 overlap_s（segmentation.py），同
  一句话会在上段结尾与后段开头各转写一次——后段开头 vs 上段结尾做
  ``difflib.SequenceMatcher`` 相似匹配（阈值 0.75，窗口取前/后 ≤60 字符的
  句子列表），重复句丢弃后段的；
- **失败的段落明确列出，不用其他段落推测填补**（Q02）：``error_category``
  非空的段只进 :class:`MergeOutcome`.missing_spans，其文本绝不参与合并；
  邻段文本原样保留——既不裁剪、也不复制邻段内容去补洞。

coverage 语义（保守取值）：全部成功段 complete 才 complete；任一段
unknown → unknown（最保守）；任一段 partial 或存在失败段 → partial。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from siftark.asr.provider import TranscriptResult, TranscriptSegment

__all__ = [
    "DEDUP_SIMILARITY_THRESHOLD",
    "DEDUP_WINDOW_CHARS",
    "MIN_DEDUP_MATCH_CHARS",
    "MergeOutcome",
    "merge_transcripts",
]

#: 边界去重的相似度阈值（difflib.SequenceMatcher.ratio()）
DEDUP_SIMILARITY_THRESHOLD = 0.75

#: 边界去重要求的最少绝对匹配字符数。只看比值时，短句（如「第一段」vs
#: 「第二段」，5/6 字匹配 → ratio 0.83）会假阳性去重；叠加该下限后，
#: 过短的公式化相似句不再误删（重叠区重复句通常是完整句，远超此长度）。
MIN_DEDUP_MATCH_CHARS = 6

#: 边界去重的句子窗口宽度（字符数，前/后各取 ≤ 该值）
DEDUP_WINDOW_CHARS = 60

#: 中文/通用句子边界（保留分隔符），无标点文本整体视作一个句子
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")

#: time_alignment 保守度排序：任一段更弱则合并结果取更弱值
_ALIGNMENT_RANK = {"none": 0, "segment": 1, "word": 2}


@dataclass(frozen=True)
class MergeOutcome:
    """合并结果 + 失败段清单（missing_spans 不进 TranscriptResult——
    后者是统一转写中间 JSON 的载体，失败明细是编排层事实）。"""

    result: TranscriptResult
    #: 失败段的全局时间范围（秒）；文本绝不用邻段填补
    missing_spans: tuple[tuple[float, float], ...]


def _sentences(text: str) -> list[str]:
    """文本 → 句子列表（分隔符保留，拼接还原原文）。"""
    return [part for part in _SENTENCE_SPLIT_RE.split(text) if part]


def _window(sents: Sequence[str], *, from_start: bool) -> list[str]:
    """从头/尾取句子窗口，累计 ≤ DEDUP_WINDOW_CHARS 字符（至少 1 句）。

    单句超窗时截取该句的头/尾 DEDUP_WINDOW_CHARS 字符，窗口宽度不破约。
    """
    order = list(sents) if from_start else list(reversed(sents))
    window: list[str] = []
    total = 0
    for sent in order:
        if window and total + len(sent) > DEDUP_WINDOW_CHARS:
            break
        window.append(sent)
        total += len(sent)
    if len(window) == 1 and len(window[0]) > DEDUP_WINDOW_CHARS:
        window[0] = (
            window[0][:DEDUP_WINDOW_CHARS] if from_start else window[0][-DEDUP_WINDOW_CHARS:]
        )
    return window if from_start else list(reversed(window))


def _similar(a: str, b: str) -> bool:
    """两句（组）是否算重复：ratio ≥ 阈值 **且** 绝对匹配字符数达下限。"""
    matcher = SequenceMatcher(None, a, b)
    if matcher.ratio() < DEDUP_SIMILARITY_THRESHOLD:
        return False
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched >= MIN_DEDUP_MATCH_CHARS


def _dedup_head_count(tail_units: Sequence[str], head_units: Sequence[str]) -> int:
    """后段开头与上段结尾相似匹配 → 应从后段丢弃的开头句数。

    按句数 k 对齐比较：上段窗口的**末 k 句**拼接 vs 后段窗口的**前 k 句**
    拼接（k = 1..min(两侧句数)），_similar 判重复；取通过判定的最大 k，
    丢弃后段开头 k 句。整窗拼接对比会把非重叠的上下文稀释进比值，按句
    对齐则只看真正接壤的两组句子。
    """
    tail_window = _window(tail_units, from_start=False)
    head_window = _window(head_units, from_start=True)
    if not tail_window or not head_window:
        return 0
    best = 0
    for k in range(1, min(len(tail_window), len(head_window)) + 1):
        tail_text = "".join(tail_window[-k:])
        head_text = "".join(head_window[:k])
        if _similar(tail_text, head_text):
            best = k
    return best


def _units(result: TranscriptResult) -> list[TranscriptSegment]:
    """段结果 → 去重/合并的最小文本单元。

    有 segments 用 segments（带时间戳，可参与边界去重与时间轴偏移）；
    仅 raw_text 时按句子合成为无时间戳单元（时间戳缺失不编造）。
    """
    if result.segments:
        return list(result.segments)
    if result.raw_text:
        return [TranscriptSegment(None, None, sent) for sent in _sentences(result.raw_text)]
    return []


def _offset_ms(unit: TranscriptSegment, offset_ms: int) -> TranscriptSegment:
    if unit.start_ms is None and unit.end_ms is None:
        return unit
    return TranscriptSegment(
        start_ms=unit.start_ms + offset_ms if unit.start_ms is not None else None,
        end_ms=unit.end_ms + offset_ms if unit.end_ms is not None else None,
        text=unit.text,
    )


def _conservative_alignment(alignments: Sequence[str]) -> str:
    if not alignments:
        return "none"
    return min(alignments, key=lambda value: _ALIGNMENT_RANK.get(value, 0))


def _merged_coverage(coverages: Sequence[str], *, has_missing: bool) -> str:
    if not coverages:
        return "unknown"  # 没有任何成功段：覆盖范围不可知，不冒充
    if "unknown" in coverages:
        return "unknown"
    if has_missing or "partial" in coverages:
        return "partial"
    return "complete"


def _merged_revision(results: Sequence[TranscriptResult]) -> str | None:
    revisions = sorted({r.model_revision for r in results if r.model_revision is not None})
    if not revisions:
        return None
    return revisions[0] if len(revisions) == 1 else "|".join(revisions)


def merge_transcripts(
    segments: Sequence[tuple[tuple[float, float], TranscriptResult]],
) -> MergeOutcome:
    """段级结果合并为全局时间轴的单个 TranscriptResult + 失败段清单。

    输入按时间顺序；``(span, result)`` 的 span 是段的全局秒范围。
    失败段（result.error_category 非空）只进 missing_spans；合并结果的
    ``error_category`` 取首个失败段的类别（代表值，完整清单看
    missing_spans / 调用方元数据）。
    """
    missing_spans: list[tuple[float, float]] = []
    first_error: str | None = None
    kept: list[tuple[tuple[float, float], TranscriptResult]] = []
    for span, result in segments:
        if result.error_category is not None:
            missing_spans.append((float(span[0]), float(span[1])))
            if first_error is None:
                first_error = result.error_category
            continue
        kept.append(((float(span[0]), float(span[1])), result))

    merged_units: list[TranscriptSegment] = []
    pieces: list[str] = []
    tail_texts: list[str] = []  # 已累积的文本单元（上段结尾窗口从此取）
    alignments: list[str] = []
    coverages: list[str] = []

    for span, result in kept:
        units = _units(result)
        drop = _dedup_head_count(tail_texts, [u.text for u in units]) if tail_texts and units else 0
        kept_units = units[drop:] if drop else units
        offset_ms = int(round(span[0] * 1000))
        merged_units.extend(_offset_ms(u, offset_ms) for u in kept_units)
        if kept_units:
            pieces.append("".join(u.text for u in kept_units))
            tail_texts.extend(u.text for u in kept_units if u.text)
        alignments.append(result.time_alignment)
        coverages.append(result.coverage_status)

    return MergeOutcome(
        result=TranscriptResult(
            segments=tuple(merged_units),
            raw_text="\n".join(pieces) if pieces else None,
            time_alignment=_conservative_alignment(alignments),
            coverage_status=_merged_coverage(coverages, has_missing=bool(missing_spans)),
            model_revision=_merged_revision([r for _, r in kept]),
            error_category=first_error,
        ),
        missing_spans=tuple(missing_spans),
    )
