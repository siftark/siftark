"""结构化正文提取（R03-T04）：HTML/Markdown → ContentBlock 统一载荷。

公开入口：

- :func:`extract_blocks`（HTML → 块列表，任务卡签名）与
  :func:`extract_document`（HTML → :class:`ExtractResult`，含截断/恢复信息）；
- :func:`markdown_to_blocks`（Markdown → :class:`ExtractResult`，手动导入
  与网页路径共享正文语义）。

块类别/kind 封闭集见 ``contracts.enums.BlockKind``；预算见契约 §8
（常量在本包 ``result`` 模块导出）。落库（write_document_spans + v5 新列）
与 pipeline 接线归主控（T07），本包只产出内存载荷。
"""

from __future__ import annotations

from siftark.extract.html import extract_blocks, extract_content_html, extract_document
from siftark.extract.markdown import markdown_to_blocks
from siftark.extract.result import (
    BLOCK_CHAR_LIMIT,
    CODE_BLOCK_CHAR_LIMIT,
    MAX_BLOCKS_PER_CAPTURE,
    ExtractResult,
)

__all__ = [
    "BLOCK_CHAR_LIMIT",
    "CODE_BLOCK_CHAR_LIMIT",
    "MAX_BLOCKS_PER_CAPTURE",
    "ExtractResult",
    "extract_blocks",
    "extract_document",
    "extract_content_html",
    "markdown_to_blocks",
]
