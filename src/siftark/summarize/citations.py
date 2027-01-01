"""程序化引文校验（P2-S1 核心，Q05/§7.3 的落地）。

不依赖模型自评：把 summary 文本里的引用标记解析出来，逐个映射回真实
documents span——

- 时间码引用 ``[[mm:ss]]``（可 ``[[h:mm:ss]]``）→ 找 ``start_ms ≤ t ≤ end_ms``
  的 span；找不到时用最近 span 兜底，容差 ±3 秒（含端点）。全部 span 无
  时间戳或超出容差 = 映射失败；
- 引文块 ``> 原句``（连续 ``>`` 行合并为一块）→ 与 span 的归一化文本做
  匹配（子串，或 difflib 相似度 ≥ 0.9）。子串比对不只对单个 span：
  字幕 cue 是秒级短句（P01 复验实测单 cue ≈ 8 字），忠实引文天然横跨
  相邻 cue——因此子串同时比对**按序拼接的全文**（span 按 ord/时间序
  拼接后的归一化文本；子串命中天然连续，跳字省略与跳序拼接不可能命中，
  fail-closed 方向不变）。短引文有最小长度门槛：归一化后不足
  :data:`MIN_QUOTE_SUBSTR_CHARS`（6）字不走子串直通（短串在长转写里
  极易偶然命中，无甄别力），只走滑窗相似且须过 0.9 阈值；归一化后不足
  2 字的引文直接无效（1 字引文映射到任何 span 都无意义）。

归一化 = 仅保留字母/数字/CJK（``str.isalnum``）并小写——空白与标点差异
不影响命中（转写标点不可靠）。

**任一映射失败 → 该摘要版本作废**（ok=False，调用方不得落 summary.md）。

数字一致性抽查（§7.3）：summary 中出现的数字/百分比/金额（先剥掉
``[[…]]`` 时间码再抽取，避免时间码数字误报）与全部 span 的数字集比对；
summary 独有数字 > :data:`NUMBER_WARNING_THRESHOLD`（3）→ 警示列表
（**不作废**——数字可能来自概括，但按 §7.3 语义标 partial 警示交调用方
注明）。数字按去 ``%``、去前导零的归一化形态比较（``0.5%`` ≡ ``0.5``）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

__all__ = [
    "MIN_QUOTE_SUBSTR_CHARS",
    "NUMBER_WARNING_THRESHOLD",
    "QUOTE_SIMILARITY_THRESHOLD",
    "TIMECODE_TOLERANCE_MS",
    "CitationCheck",
    "SpanRef",
    "check_citations",
    "extract_timecodes",
    "format_citation_timecode",
    "extract_quote_blocks",
]

#: 时间码映射容差（毫秒）：严格包含之外，最近 span 边界 ±3s 内仍算命中
TIMECODE_TOLERANCE_MS = 3_000

#: 引文块相似度阈值（归一化子串未命中时的兜底）
QUOTE_SIMILARITY_THRESHOLD = 0.9

#: 引文子串直通的最小归一化长度（对齐 asr.merge.MIN_DEDUP_MATCH_CHARS 的
#: 思路）：短于该长度的引文不走「子串命中即过」直通——短串在长转写里
#: 极易偶然命中，无甄别力；只走滑窗相似且 best 须 ≥ 阈值。
MIN_QUOTE_SUBSTR_CHARS = 6

#: 数字抽查警示阈值：summary 独有数字**超过**该数才警示（任务卡定 3）
NUMBER_WARNING_THRESHOLD = 3

#: 时间码引用标记：[[mm:ss]] 或 [[h:mm:ss]]（h 可多位）
_TIMECODE_RE = re.compile(r"\[\[(?:(\d+):)?(\d{1,3}):(\d{2})\]\]")

#: 数字/百分比/金额形态（§7.3：数字、日期、金额的抽查口径）
_NUMBER_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?%?")


@dataclass(frozen=True)
class SpanRef:
    """一个待映射的 documents span（只带校验所需字段）。

    start_ms/end_ms 可为 None（文章段落等无时间戳的 span）——时间码引用
    无法映射到它们，但引文块仍可与它们匹配。ord 为段落序（R02-T09 起
    文章模板的定位字段；缺省 None 时调用方以 span 序列位置兜底）。
    """

    doc_id: str
    start_ms: int | None
    end_ms: int | None
    text: str
    ord: int | None = None


@dataclass(frozen=True)
class CitationCheck:
    """一次校验的完整结论（全部如实，无字段虚构）。

    - ok：全部引用映射成功（citations_valid == citations_total）；
    - failures：每个失败引用的脱敏描述（时间码原样；引文只给前 20 字头）；
    - number_warnings：summary 独有数字超过阈值时的列表（否则为空），
      **不参与 ok 判定**（警示不作废）。
    """

    ok: bool
    citations_total: int
    citations_valid: int
    failures: tuple[str, ...]
    number_warnings: tuple[str, ...]


def _normalize(text: str) -> str:
    """归一化：仅保留字母/数字/CJK 并小写（空白与标点全部剥掉）。"""
    return "".join(ch for ch in text.lower() if ch.isalnum())


def format_citation_timecode(ms: int) -> str:
    """Format a citation's millisecond offset as mm:ss or h:mm:ss, to whole seconds."""
    hours, remainder = divmod(ms // 1000, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"


def extract_timecodes(text: str) -> list[tuple[str, int]]:
    """解析全部 ``[[mm:ss]]`` / ``[[h:mm:ss]]`` 时间码 → ``(原标记, 毫秒)``
    列表（按出现序；原标记供失败描述给人读）。"""
    out: list[tuple[str, int]] = []
    for m in _TIMECODE_RE.finditer(text):
        hours = int(m.group(1) or 0)
        minutes = int(m.group(2))
        seconds = int(m.group(3))
        out.append((m.group(0), ((hours * 60 + minutes) * 60 + seconds) * 1000))
    return out


def extract_quote_blocks(text: str) -> list[str]:
    """解析 ``> 引文块``：连续 ``>`` 行合并为一块（剥前缀与首尾空白）。

    纯 ``>``（无内容）的行跳过；行内 ``>`` 不算（必须是行首，允许缩进）。
    块内的 ``[[mm:ss]]`` 时间码标记剥掉（定位元数据不是被摘内容——
    模型常把时间码缀在引文尾，剥掉后引文才与 span 文本同口径）。
    """
    blocks: list[str] = []
    current: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(">"):
            piece = stripped.lstrip(">").strip()
            if piece:
                current.append(piece)
        elif current:
            blocks.append(" ".join(current))
            current = []
    if current:
        blocks.append(" ".join(current))
    return [_TIMECODE_RE.sub(" ", block).strip() for block in blocks]


def _timecode_maps(t_ms: int, spans: Iterable[SpanRef]) -> bool:
    """时间码 → span 映射：先严格包含，再 ±容差最近 span。"""
    timed = [s for s in spans if s.start_ms is not None and s.end_ms is not None]
    if not timed:
        return False
    for s in timed:  # 严格包含：start_ms ≤ t ≤ end_ms
        if s.start_ms <= t_ms <= s.end_ms:
            return True
    for s in timed:  # 最近 span 容差：t 距任一边界 ≤ 3s
        if (
            abs(s.start_ms - t_ms) <= TIMECODE_TOLERANCE_MS
            or abs(s.end_ms - t_ms) <= TIMECODE_TOLERANCE_MS
        ):
            return True
    return False


def _window_ratio(nq: str, ntext: str) -> float:
    """滑窗局部相似（G2-2 实跑修复）：引文 ~50 字符 vs span ~4000 字符时，
    整体 ratio() 必然趋零——以引文长度为窗口在 span 上滑动取最佳局部
    相似；窗口带 12% 余量容忍摘要器的轻度改写。
    """
    if not nq or not ntext:
        return 0.0
    w = len(nq)
    pad = max(4, w // 8)
    step = max(1, w // 4)
    best = 0.0
    upper = max(1, len(ntext) - w + pad + 1)
    for start in range(0, upper, step):
        seg = ntext[start : start + w + pad]
        r = SequenceMatcher(None, nq, seg).ratio()
        if r > best:
            best = r
            if best >= 0.99:
                break
    return best


#: 省略拼接形态（G2-2 实跑发现）：LLM 常以 “原文……跳过的原文……” 引用，
#: 整块当连续子串校验必然失败。按省略号拆段、每段独立映射，全部通过才算过。
_ELLIPSIS_RE = re.compile(r"…+|\.{3,}")


def _quote_maps(quote: str, normalized_spans: list[tuple[SpanRef, str]], full_text: str) -> bool:
    """引文块 → span 的归一化匹配（子串优先，滑窗相似兜底）。

    引文含省略号拼接时按 ``…``/``...`` 拆段，每段独立映射（拼接引文的
    每个片段都必须真实存在于 span——忠实于原文，也容忍摘要器的节引）。
    """
    parts = [p for p in _ELLIPSIS_RE.split(quote) if _normalize(p)]
    if not parts:
        return True  # 空引文（解析层已滤，防御）
    return all(_single_quote_maps(p, normalized_spans, full_text) for p in parts)


def _single_quote_maps(
    part: str, normalized_spans: list[tuple[SpanRef, str]], full_text: str
) -> bool:
    """单段引文 → span 匹配：归一化子串优先（≥最小长度），滑窗相似兜底。

    子串比对范围 = 单 span 归一化文本 + 按序拼接全文（字幕 cue 秒级
    短句，忠实引文常横跨相邻 cue；子串命中天然连续，跳字/跳序不可能
    命中）。短引文（归一化后 < MIN_QUOTE_SUBSTR_CHARS 字）不走子串
    直通——短串在长转写里极易偶然命中，无甄别力；只走滑窗相似且
    best 须 ≥ 阈值。归一化后不足 2 字的引文直接无效（1 字引文映射到
    任何 span 都无意义）。
    """
    nq = _normalize(part)
    if not nq:
        return True
    if len(nq) < 2:
        return False
    if len(nq) >= MIN_QUOTE_SUBSTR_CHARS:
        if any(nq in ntext for _s, ntext in normalized_spans):
            return True
        if full_text and nq in full_text:
            return True
    best = max(
        (_window_ratio(nq, ntext) for _s, ntext in normalized_spans),
        default=0.0,
    )
    return best >= QUOTE_SIMILARITY_THRESHOLD


def _normalize_number(token: str) -> str:
    """数字 token 归一化：去 ``%``、去前导零、去小数尾零（``0.50%``→``0.5``）。"""
    s = token.rstrip("%")
    if "." in s:
        int_part, frac = s.split(".", 1)
        int_part = int_part.lstrip("0") or "0"
        frac = frac.rstrip("0")
        return f"{int_part}.{frac}" if frac else int_part
    return s.lstrip("0") or "0"


def _numbers_in(text: str) -> set[str]:
    return {_normalize_number(m.group(0)) for m in _NUMBER_RE.finditer(text)}


def _strip_timecode_marks(text: str) -> str:
    return _TIMECODE_RE.sub(" ", text)


def check_citations(summary_text: str, spans: Sequence[SpanRef]) -> CitationCheck:
    """校验 summary 的全部引用标记；数字抽查结果一并返回（见模块 docstring）。"""
    normalized_spans = [(s, _normalize(s.text)) for s in spans if s.text]
    # 按序拼接的归一化全文（子串命中天然连续——跳字省略/跳序不可能命中）
    full_text = "".join(ntext for _s, ntext in normalized_spans)
    failures: list[str] = []
    valid = 0

    for label, t_ms in extract_timecodes(summary_text):
        if _timecode_maps(t_ms, spans):
            valid += 1
        else:
            failures.append(f"timecode {label} not mapped to any span (tolerance ±3s)")

    for quote in extract_quote_blocks(summary_text):
        if _quote_maps(quote, normalized_spans, full_text):
            valid += 1
        else:
            head = quote[:20].replace("\n", " ")
            failures.append(f"quote not found in any span (head: {head}…)")

    total = valid + len(failures)

    # 数字抽查：先剥时间码标记（mm:ss 数字属定位元数据，不是内容数字）
    span_numbers: set[str] = set()
    for s in spans:
        span_numbers |= _numbers_in(s.text)
    unique = sorted(_numbers_in(_strip_timecode_marks(summary_text)) - span_numbers)
    warnings = tuple(unique) if len(unique) > NUMBER_WARNING_THRESHOLD else ()

    return CitationCheck(
        ok=not failures,
        citations_total=total,
        citations_valid=valid,
        failures=tuple(failures),
        number_warnings=warnings,
    )
