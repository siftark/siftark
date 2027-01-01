"""提取结果包装与冻结预算（契约 §8）：单块字符上限、块数上限、切分语义。

- 单块 4000 字符、代码块 8000：超限**切分**（不丢内容，各块拼接 == 原文），
  并把超出单块预算的字数记入 ``meta.truncated_chars``（= 原长 - 上限，
  同一原始块切出的每个块携带同一值）。
- 单 capture 20000 块：超限截断（丢弃多余块），``ExtractResult.dropped_blocks``
  记录丢弃数（供上层落 missing_detail，契约 §1.3）。

ord 语义沿用 R02：0 基、空白块跳过不占 ord；anchor 按 ord 稳定生成
（``b-000123``，六位零填充）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from siftark.contracts.records import ContentBlock

_FENCE_LINE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")

#: 单块字符上限（表格行/段落/标题等一切非代码块；契约 §8）
BLOCK_CHAR_LIMIT = 4000

#: 代码块字符上限（换行保真；契约 §8）
CODE_BLOCK_CHAR_LIMIT = 8000

#: 单 capture 块数上限（契约 §8；超限截断并记录）
MAX_BLOCKS_PER_CAPTURE = 20000

#: 非代码块切分时，在预算边界附近回找空白符的窗口（找不到则硬切，零丢失）
_WHITESPACE_LOOKBACK = 200


@dataclass(frozen=True)
class ExtractResult:
    """一次结构提取的完整结果（HTML/Markdown 两路共用）。

    - ``blocks``：结构块（已按预算切分、ord/anchor 就绪）；
    - ``dropped_blocks``：超过 20000 块上限被截断的块数（0=未截断）；
    - ``recovered_elements``：从原 DOM 正文容器恢复（readability 丢弃）的
      表格/列表元素个数——恢复块的 ``meta.provenance_detail`` 同步标注。
    """

    blocks: list[ContentBlock]
    dropped_blocks: int = 0
    recovered_elements: int = 0

    @property
    def truncated(self) -> bool:
        """是否发生块数截断（字符级切分不算——切分零丢失）。"""
        return self.dropped_blocks > 0


@dataclass(slots=True)
class RawBlock:
    """finalize 前的原始块（内部载体）：文本 + kind + 章节 + meta。"""

    text: str
    kind: str
    section: tuple[str, ...] = ()
    meta: dict = field(default_factory=dict)
    is_code: bool = False


def match_fence_line(line: str) -> tuple[str, str] | None:
    """Return ``(marker, tail)`` if ``line`` looks like a CommonMark code fence line."""
    match = _FENCE_LINE_RE.match(line)
    return (match.group(1), match.group(2)) if match else None


def is_opening_fence(marker: str, tail: str) -> bool:
    """CommonMark §4.5: backtick fence info strings cannot contain backticks."""
    return not (marker[0] == "`" and "`" in tail)


def is_closing_fence(opened: str, marker: str, tail: str) -> bool:
    """Return True when ``marker``/``tail`` closes ``opened``."""
    return marker[0] == opened[0] and len(marker) >= len(opened) and not tail.strip()


def split_paragraphs_preserving_fences(body: str) -> list[str]:
    """Split on blank lines while keeping balanced fenced code blocks intact."""
    parts = body.replace("\r\n", "\n").replace("\r", "\n").split("\n\n")
    out: list[str] = []
    buf: list[str] = []
    opened: str | None = None
    for part in parts:
        started_open = opened is not None
        for line in part.splitlines():
            parsed = match_fence_line(line)
            if parsed is None:
                continue
            marker, tail = parsed
            if opened is None:
                if is_opening_fence(marker, tail):
                    opened = marker
            elif is_closing_fence(opened, marker, tail):
                opened = None
        if started_open or opened is not None:
            buf.append(part)
            if opened is None:
                merged = "\n\n".join(buf)
                if merged.strip():
                    out.append(merged)
                buf.clear()
        elif part.strip():
            out.append(part)
    if buf:
        out.extend(p for p in buf if p.strip())
    return out


def split_by_budget(
    text: str, *, limit: int, prefer_newline: bool = False
) -> tuple[list[str], int]:
    """按上限切分文本：零丢失（各块拼接 == 原文）。

    - ``prefer_newline=True``（代码块）：在预算内回找最后一个换行，换行边界切；
    - 否则在预算内回找最近的空白符（近 200 字符窗口），空白边界切；
    - 找不到边界则硬切（CJK 长串的常态），内容仍零丢失。
    :return: (chunks, 超出上限的字数 overflow)；``overflow == 0`` 表示未超限。
    """
    if len(text) <= limit:
        return [text], 0
    overflow = len(text) - limit
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = limit
        if prefer_newline:
            nl = rest.rfind("\n", 0, limit)
            if nl >= 0:
                cut = nl + 1
        else:
            low = max(1, limit - _WHITESPACE_LOOKBACK)
            for i in range(limit, low, -1):
                if rest[i - 1].isspace():
                    cut = i
                    break
        chunks.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        chunks.append(rest)
    return chunks, overflow


def finalize_blocks(raw_blocks: list[RawBlock]) -> tuple[list[ContentBlock], int]:
    """原始块序列 → 最终 ContentBlock 列表。

    空白块跳过不占 ord；超限块按 kind 上限切分并记 ``truncated_chars``；
    超过 20000 块截断（返回丢弃数）。origin 恒为 ``source``（提取阶段
    只产出来源正文；ai_subtitle/asr 等写入路径不经本模块）。
    """
    prepared: list[ContentBlock] = []
    for raw_index, item in enumerate(raw_blocks):
        if not item.text or not item.text.strip():
            continue
        limit = CODE_BLOCK_CHAR_LIMIT if item.is_code else BLOCK_CHAR_LIMIT
        chunks, overflow = split_by_budget(item.text, limit=limit, prefer_newline=item.is_code)
        offset = 0
        for part, chunk in enumerate(chunks):
            meta = dict(item.meta)
            if overflow:
                meta["truncated_chars"] = overflow
                meta["split_group"] = raw_index
                meta["split_part"] = part
                meta["split_parts"] = len(chunks)
                cells = meta.get("cells")
                if (
                    item.kind == "table_row"
                    and isinstance(cells, list)
                    and all(isinstance(c, str) for c in cells)
                    and " | ".join(cells) == item.text
                ):
                    # Keep the original text chunks and only their cell slices.
                    # Reader joins these slices into one row; anchors remain per chunk.
                    start = 0
                    fragments = []
                    template: list[int | str] = []
                    for cell_index, cell in enumerate(cells):
                        end = start + len(cell)
                        lo, hi = max(start, offset), min(end, offset + len(chunk))
                        fragments.append(cell[lo - start : hi - start] if lo < hi else "")
                        if lo < hi:
                            template.append(cell_index)
                        sep_lo = max(end, offset)
                        sep_hi = min(end + 3, offset + len(chunk), len(item.text))
                        if sep_lo < sep_hi:
                            template.append(item.text[sep_lo:sep_hi])
                        start = end + 3
                    meta.update(
                        cells=fragments,
                        row_group=raw_index,
                        row_part=part,
                        row_parts=len(chunks),
                        cell_template=template,
                    )
            prepared.append(
                ContentBlock(
                    text=chunk,
                    kind=item.kind,
                    origin="source",
                    section=item.section,
                    ord=0,
                    meta=meta,
                )
            )
            offset += len(chunk)
    kept = prepared[:MAX_BLOCKS_PER_CAPTURE]
    final = [replace(block, ord=i, anchor=f"b-{i:06d}") for i, block in enumerate(kept)]
    return final, max(0, len(prepared) - MAX_BLOCKS_PER_CAPTURE)
