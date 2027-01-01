"""字幕原文读取与 cue 解析（任务卡 R02-S01）：vtt 与 json3 两种格式。

判型（:func:`read_payload`）：``WEBVTT`` 头 → vtt；合法 JSON 对象且含
``events`` 列表 → json3（YouTube 原生字幕格式）；其余一律拒收
（:class:`SubtitleFormatError`）。

cue 解析（:func:`parse_cues`）：

- **json3**：``events`` 项 ``{tStartMs, dDurationMs, segs:[{utf8}]}``；
  无 segs / segs 全空的事件是纯时间轴标记 → 跳过；文本 = 逐 seg utf8
  拼接；
- **vtt**：cue 起止行 + 后续文本行合并（同 cue 多行并成一句，空白行
  分隔）；行内样式标签（``<c>``、``<00:00:05.120>`` 类内嵌时间标签）
  剥离——那是渲染指令不是台词。平台自动轨的 vtt 有滚动窗重复行
  （同一句先单独出现、再并入多行块），**保留不去重**：documents 与
  subtitle_raw 原件保持逐字对齐（引文定位口径），重复文本对 FTS 检索
  无害。

可读版（:func:`to_readable_markdown`）：``[mm:ss] 文本`` 行序列 + 头部
注明字幕来源属性（与 bilibili/subtitle_files 同款形态，证据性质不混）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "SUBTITLE_KIND_LABELS",
    "Cue",
    "SubtitleFormatError",
    "parse_cues",
    "read_payload",
    "to_readable_markdown",
]

#: 字幕属性 → 人读标签（to_readable_markdown 头部标注用）
SUBTITLE_KIND_LABELS: dict[str, str] = {
    "manual": "人工上传字幕",
    "auto_generated": "平台自动字幕（自动语音识别）",
    "machine_translated": "平台机翻字幕",
}

#: vtt cue 时间轴行：``[HH:]MM:SS.mmm --> [HH:]MM:SS.mmm``（毫秒分隔符
#: 逗号/点都收；行尾 cue settings 不影响 match）
_VTT_SPAN = re.compile(
    r"^\s*(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[.,](\d{3})"
    r"\s*-->\s*"
    r"(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[.,](\d{3})"
)

#: vtt 块级元数据行（cue 文本不该长这样，防串进时间戳文本）
_VTT_META_PREFIXES = ("WEBVTT", "NOTE", "Kind:", "Language:", "Region:", "Style:")

#: vtt 行内样式/时间标签（仅剥离真实 WebVTT 时间戳和格式标签，保留 List<String> / a < b && c > d）
_VTT_INLINE_TAG = re.compile(
    r"<\d{1,3}:\d{2}(?::\d{2})?\.\d{3}>"
    r"|</?(?:c|i|b|u|v|lang|ruby|rt)(?:\.[^>\s]+)?(?:\s+[^>]*)?>"
)
#: 仅在 cue 块之外识别的独立元数据块头
_VTT_BLOCK_SKIP_RE = re.compile(r"^(?:NOTE(?:\s|$|:)|STYLE(?:\s|$|:)|REGION(?:\s|$|:))", re.I)


class SubtitleFormatError(Exception):
    """字幕文件不是支持的格式（vtt / json3）。消息不含文件内容。"""


@dataclass(frozen=True, slots=True)
class Cue:
    """一条字幕 cue（检索单元 / 引文定位单元）。"""

    start_ms: int
    end_ms: int
    text: str


def _looks_json3(text: str) -> bool:
    """合法 JSON 对象且含 events 列表 → json3 判型（防把无关 JSON 当字幕）。"""
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return False
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and isinstance(data.get("events"), list)


def read_payload(path: str | Path) -> tuple[str, str]:
    """读字幕原文 → ``(raw_text, fmt)``；fmt ∈ {"vtt", "json3"}。

    vtt 判型 = ``WEBVTT`` 头；json3 判型 = JSON 对象含 ``events`` 列表。
    其余 raise SubtitleFormatError（本函数不做任何语义解析）。
    """
    text = Path(path).read_text(encoding="utf-8-sig")
    if text.lstrip()[:6].upper() == "WEBVTT":
        return text, "vtt"
    if _looks_json3(text):
        return text, "json3"
    raise SubtitleFormatError("unsupported subtitle format (expected vtt or json3)")


def _vtt_ms(hours: str | None, minutes: str, seconds: str, millis: str) -> int:
    total = int(minutes) * 60_000 + int(seconds) * 1000 + int(millis)
    if hours is not None:
        total += int(hours) * 3_600_000
    return total


def _cues_from_vtt(raw_text: str) -> tuple[Cue, ...]:
    cleaned_raw = raw_text.lstrip("\ufeff")
    spans: list[Cue] = []
    pending_start: int | None = None
    pending_end: int | None = None
    pending_lines: list[str] = []
    in_header = True
    skip_block = False

    def _flush() -> None:
        nonlocal pending_start, pending_end, pending_lines
        if pending_start is not None and pending_lines:
            text = " ".join(line for line in pending_lines if line)
            if text:
                spans.append(Cue(pending_start, pending_end or pending_start, text))
        pending_start = pending_end = None
        pending_lines = []

    for raw in cleaned_raw.splitlines():
        match = _VTT_SPAN.match(raw)
        if match:
            _flush()
            in_header = False
            skip_block = False
            pending_start = _vtt_ms(match.group(1), match.group(2), match.group(3), match.group(4))
            pending_end = _vtt_ms(match.group(5), match.group(6), match.group(7), match.group(8))
            continue
        stripped_raw = raw.strip()
        if not stripped_raw:
            _flush()
            in_header = False
            skip_block = False
            continue
        if pending_start is not None:
            # Inside an active cue body: keep lines even if they start with NOTE:/Language:/etc.
            line = _VTT_INLINE_TAG.sub("", raw).strip()
            if line:
                pending_lines.append(line)
            continue
        if in_header or skip_block:
            continue
        if _VTT_BLOCK_SKIP_RE.match(stripped_raw) or stripped_raw.startswith(_VTT_META_PREFIXES):
            skip_block = True
            continue
    _flush()
    return tuple(spans)


def _cues_from_json3(raw_text: str) -> tuple[Cue, ...]:
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        return ()
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return ()
    cues: list[Cue] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        segs = event.get("segs")
        if not isinstance(segs, list):
            continue
        text = "".join(
            seg.get("utf8") or "" for seg in segs if isinstance(seg, dict)
        ).strip()
        if not text:
            continue  # 纯时间轴标记事件（无台词）
        # json3 的 utf8 段内含换行（live 实证 dQw4w9WgXcQ：'♪…\nand hurt you ♪'）
        # ——cue 是单行检索单元，空白归一为空格；subtitle_raw 原件仍逐字保留
        text = " ".join(text.split())
        try:
            start_ms = int(event.get("tStartMs") or 0)
            duration_ms = int(event.get("dDurationMs") or 0)
        except (TypeError, ValueError):
            continue
        cues.append(Cue(start_ms, start_ms + duration_ms, text))
    return tuple(cues)


def parse_cues(raw_text: str, fmt: str) -> tuple[Cue, ...]:
    """字幕原文 → 逐 cue 元组；未知格式 / 解析失败 → 空元组（不 raise）。"""
    if fmt == "vtt":
        return _cues_from_vtt(raw_text)
    if fmt == "json3":
        return _cues_from_json3(raw_text)
    return ()


def _mmss(ms: int) -> str:
    """毫秒 → ``mm:ss``（分钟数可超 60，人读定位用）。"""
    total = max(0, ms // 1000)
    return f"{total // 60:02d}:{total % 60:02d}"


def to_readable_markdown(cues: tuple[Cue, ...], *, subtitle_kind: str) -> str:
    """cue 序列 → 人读 Markdown：头部注明来源属性 + ``[mm:ss] 文本`` 行。"""
    label = SUBTITLE_KIND_LABELS.get(subtitle_kind)
    if label is None:
        raise ValueError(f"unknown subtitle kind: {subtitle_kind!r}")
    lines = [f"[{_mmss(cue.start_ms)}] {cue.text}" for cue in cues]
    header = [
        "# 字幕（可读版）",
        "",
        f"- 来源属性：{label}（{subtitle_kind}）",
        f"- 行数：{len(lines)}",
        "",
        "---",
        "",
    ]
    return "\n".join(header + lines) + "\n"
