"""Markdown → 结构化正文块（R03-T04；与 HTML 路径同构，V11）。

手动导入的 Markdown 是已取得的正文，本模块只做结构切分（与
``service/indexing.markdown_paragraphs`` 的宽容口径一致：剥 BOM 与 YAML
frontmatter，开头 ``---`` 无闭合线时全文当正文，宁多存不丢正文）。

支持的 GFM 子集（覆盖正文语义，不追求完整 CommonMark）：

- ATX 标题（``#``–``######``，井号后须有空格）；
- 围栏代码块（``` ``` `` / ``~~~``，info 首词=语言；未闭合按代码收尾，如实）；
- 列表（``-``/``*``/``+``/``1.``，缩进每 2 空格一级 → ``meta.level``）；
- GFM 表格（表头行 + ``|---|`` 分隔行 → 每行一个 table_row 块 + ``meta.headers``，
  表头行本身也成块，与 HTML 路径同构）；
- 引用（``>`` 连续行合并为一个 quote 块）；
- 其余非空行按空行分段（段内空白折叠）。

已知边界：

- 行内 HTML 不解析（按文本保留）；``\\|`` 转义竖线不拆格；
- setext 标题（下划线式）不识别（文本保留为段落，零丢失）；
- 列表项的**缩进续行**会把紧随其后的缩进 GFM 表格行吞进 item 文本
  （文本零丢失，但不解析为 table_row 块——该形态与 HTML 路径不同构；
  顶格 GFM 表格不受影响）。
"""

from __future__ import annotations

import re

from siftark.extract.result import ExtractResult, RawBlock, finalize_blocks

__all__ = ["markdown_to_blocks"]

_ATX_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LIST_RE = re.compile(r"^(\s*)(?:[-*+]|\d{1,9}[.)])\s+(.+)$")
_QUOTE_RE = re.compile(r"^ {0,3}>\s?(.*)$")
_TABLE_DELIM_RE = re.compile(r"^\s*\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)*\|?\s*$")


def _collapse(text: str) -> str:
    return " ".join(text.split())


def _split_row(line: str) -> list[str]:
    cells, cell = [], []
    escaped = False
    for char in line.strip():
        if char == "|" and not escaped:
            cells.append(''.join(cell).strip())
            cell = []
        else:
            if char == "|" and escaped:
                cell.pop()  # one Markdown escape; the pipe belongs to this cell
            cell.append(char)
        escaped = not escaped if char == "\\" else False
    cells.append(''.join(cell).strip())
    if cells and not cells[0] and line.strip().startswith('|'):
        cells.pop(0)
    if cells and not cells[-1] and line.strip().endswith('|'):
        cells.pop()
    return cells


def _strip_frontmatter(md: str) -> list[str]:
    """剥 BOM 与 YAML frontmatter（与 indexing.markdown_paragraphs 同口径）。"""
    lines = md.removeprefix("\ufeff").splitlines()
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if first is None:
        return []
    start = first
    if lines[first].strip() == "---":
        close = next(
            (j for j in range(first + 1, len(lines)) if lines[j].strip() == "---"), None
        )
        if close is not None:
            start = close + 1
    return lines[start:]


class _MdState:
    """行解析累积状态：标题链 + 原始块。"""

    def __init__(self) -> None:
        self.raw: list[RawBlock] = []
        self.stack: list[tuple[int, str]] = []

    def section(self) -> tuple[str, ...]:
        return tuple(text for _, text in self.stack)

    def push_heading(self, level: int, text: str) -> None:
        self.stack = [(lv, tx) for lv, tx in self.stack if lv < level]
        self.stack.append((level, text))


def _parse(md: str) -> list[RawBlock]:
    state = _MdState()
    raw = state.raw
    paragraph: list[str] = []
    quote: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            text = _collapse(" ".join(paragraph))
            if text:
                raw.append(RawBlock(text=text, kind="paragraph", section=state.section()))
            paragraph.clear()

    def flush_quote() -> None:
        if quote:
            text = _collapse(" ".join(quote))
            if text:
                raw.append(RawBlock(text=text, kind="quote", section=state.section()))
            quote.clear()

    lines = _strip_frontmatter(md)
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        fence_match = _FENCE_RE.match(line)
        if fence_match:
            flush_paragraph()
            flush_quote()
            marker, info = fence_match.groups()
            fence_char = marker[0]
            language = info.split()[0] if info.strip() else None
            code_lines: list[str] = []
            i += 1
            close = re.compile(r"^ {0,3}" + re.escape(fence_char) + r"{" + str(len(marker))
                               + r",}[ \t]*$")
            while i < len(lines) and not close.fullmatch(lines[i]):
                code_lines.append(lines[i])
                i += 1
            i += 1  # 越过闭合围栏（未闭合则越过末尾，代码如实收尾）
            text = "\n".join(code_lines).strip("\n")
            if text.strip():
                meta = {} if language is None else {"language": language}
                raw.append(
                    RawBlock(
                        text=text,
                        kind="code_block",
                        section=state.section(),
                        meta=meta,
                        is_code=True,
                    )
                )
            continue

        heading_match = _ATX_RE.match(stripped)
        if heading_match:
            flush_paragraph()
            flush_quote()
            level = len(heading_match.group(1))
            text = _collapse(heading_match.group(2))
            if text:
                state.push_heading(level, text)
                raw.append(RawBlock(text=text, kind="heading", section=state.section()))
            i += 1
            continue

        quote_match = _QUOTE_RE.match(line)
        if quote_match and stripped:
            flush_paragraph()
            quote.append(quote_match.group(1))
            i += 1
            continue
        flush_quote()

        if not stripped:
            flush_paragraph()
            i += 1
            continue

        # GFM 表格：当前行含 | 且下一行是分隔行
        if "|" in stripped and i + 1 < len(lines) and _TABLE_DELIM_RE.match(lines[i + 1]):
            flush_paragraph()
            headers = _split_row(stripped)
            raw.append(
                RawBlock(
                    text=" | ".join(headers),
                    kind="table_row",
                    section=state.section(),
                    meta={"headers": headers, "cells": list(headers), "is_header": True},
                )
            )
            i += 2  # 越过表头与分隔行
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                cells = _split_row(lines[i])
                raw.append(
                    RawBlock(
                        text=" | ".join(cells),
                        kind="table_row",
                        section=state.section(),
                        meta={"headers": list(headers), "cells": cells},
                    )
                )
                i += 1
            continue

        list_match = _LIST_RE.match(line)
        if list_match:
            flush_paragraph()
            indent_text, content = list_match.groups()
            level = len(indent_text.expandtabs(4)) // 2
            item_parts = [content]
            i += 1
            # 缩进续行并入当前列表项（更深缩进且非新结构）
            while i < len(lines):
                nxt = lines[i]
                if (
                    nxt.strip()
                    and nxt.startswith((" " * (len(indent_text) + 2), "\t"))
                    and not _ATX_RE.match(nxt.strip())
                    and not _LIST_RE.match(nxt)
                    and not _FENCE_RE.match(nxt)
                    and not _QUOTE_RE.match(nxt)
                ):
                    item_parts.append(nxt.strip())
                    i += 1
                else:
                    break
            text = _collapse(" ".join(item_parts))
            if text:
                raw.append(
                    RawBlock(
                        text=text,
                        kind="list_item",
                        section=state.section(),
                        meta={"level": level},
                    )
                )
            continue

        paragraph.append(stripped)
        i += 1

    flush_paragraph()
    flush_quote()
    return raw


def markdown_to_blocks(md: str) -> ExtractResult:
    """Markdown 正文 → ExtractResult（与 HTML 路径产出同构 ContentBlock）。

    空正文 → 空 blocks（非 None、不抛异常）；非 str 输入按 TypeError 如实报错。
    """
    if not isinstance(md, str):
        raise TypeError(f"md 必须是 str，得到 {type(md).__name__}")
    blocks, dropped = finalize_blocks(_parse(md))
    return ExtractResult(blocks=blocks, dropped_blocks=dropped, recovered_elements=0)
