"""Markdown 同源生成（R03-T21，契约 §6）：``render_markdown(bundle) -> str``。

同一 :class:`~siftark.export.bundle.Bundle` 对象生成（**不二次查库**，
同源保证——JSON 与 Markdown 引文逐条可互核）。结构：题头（生成时间/
范围描述/条目数）→ 每资源一节（标题+URL+捕获时间+版本+标签+质量+缺失）
→ 摘要 → 引文（doc_id/锚点/时刻+逐字 quote）→ 笔记（作者/状态标注）→
附件清单（描述+sha256）→（include_blocks 时）原文块 → 缺失与排除报告。

转义纪律（契约 §6「无脚本/可执行内容」）：

- **正文（摘要/引文 quote/原文块）一律代码围栏包裹**——逐字字节可核，
  围栏长度自适应（内容含 ``` 时加长），杜绝围栏逃逸；
- **围栏外的短字段（标题/标签/笔记/描述/缺失原因）经 HTML 实体转义 +
  控制字符替换**（C0 除 \\n/\\t → U+FFFD——不进终端/阅读器控制面）；
- **链接只允许 http(s)**：``submitted_url`` 的 scheme 白名单 + 字符检查
  （空白/方括号/尖括号一律降级纯文本）；``javascript:``/``data:``/相对
  协议永不进链接位；文件名/标题原样但不进链接位。

确定性：同一 bundle 重复渲染字节稳定（无时间戳、无字典序漂移）；渲染
完成做泄漏扫描断言（fail-closed，防未来字段回归）。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from siftark.export.bundle import Bundle, BundleItem
from siftark.export.redact import assert_no_leaks
from siftark.summarize.citations import format_citation_timecode

__all__ = ["render_markdown"]

_DANGEROUS_MD_LINK_RE = re.compile(
    r"\]\(\s*(?=j[\t\r\n]*a[\t\r\n]*v[\t\r\n]*a[\t\r\n]*s[\t\r\n]*c[\t\r\n]*r"
    r"[\t\r\n]*i[\t\r\n]*p[\t\r\n]*t[\t\r\n]*:"
    r"|v[\t\r\n]*b[\t\r\n]*s[\t\r\n]*c[\t\r\n]*r[\t\r\n]*i[\t\r\n]*p[\t\r\n]*t[\t\r\n]*:"
    r"|d[\t\r\n]*a[\t\r\n]*t[\t\r\n]*a[\t\r\n]*:)",
    re.IGNORECASE,
)


def _display(value: str | None) -> str:
    """围栏外短字段：控制字符（除 \\n/\\t）→ U+FFFD，HTML 转义，禁用危险 Markdown 链接协议。"""
    if value is None:
        return ""
    cleaned = "".join(
        ch if ch >= " " or ch in "\n\t" else "\ufffd" for ch in value
    )
    escapes = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
    escaped = "".join(escapes.get(ch, ch) for ch in cleaned)
    return _DANGEROUS_MD_LINK_RE.sub("&#93;(", escaped)


def _fence_text(value: str | None) -> str:
    """围栏内正文：仅替换控制字符（除 \\n/\\t）——逐字保真可核。"""
    if value is None:
        return ""
    return "".join(ch if ch >= " " or ch in "\n\t" else "\ufffd" for ch in value)


def _fence_for(*texts: str) -> str:
    """围栏长度自适应：内容里已出现的反引号串永不等于围栏（防逃逸）。"""
    fence = "```"
    for text in texts:
        while fence in text:
            fence += "`"
    return fence


def _url_field(url: str | None) -> str:
    """URL 字段：http(s) 且无危险字符 → markdown 链接；否则纯文本（不产 href）。"""
    if url is None:
        return "（无）"
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        scheme = ""
    hostile = any(ch.isspace() or ch in "[]()<>" for ch in url)
    if scheme in ("http", "https") and not hostile:
        return f"[{url}]({url})"
    return _display(url)


def _quality_line(item: BundleItem) -> str:
    if item.quality is None:
        return "未评估（无 capture_quality 记录）"
    q = item.quality
    return (
        f"fetch={q.fetch} · extract={q.extract} · index={q.index_status}"
        f" · summary={q.summary_status}（checked_at={_display(q.checked_at)}，"
        f"confidence={_display(q.confidence)}）"
    )


def _render_item(index: int, item: BundleItem, lines: list[str]) -> None:
    title = _display(item.title) if item.title is not None else "（无标题）"
    lines.append(f"## {index}. {title}")
    lines.append("")
    lines.append(f"- 来源：{_url_field(item.submitted_url)}")
    lines.append(f"- 捕获时间：{_display(item.captured_at) or '（无）'}")
    version = _display(item.capture_id) if item.capture_id is not None else "（无 capture）"
    lines.append(f"- 版本：capture {version}")
    lines.append(f"- 标签：{('、'.join(_display(t) for t in item.tags)) or '（无）'}")
    lines.append(f"- 质量：{_quality_line(item)}")
    if item.missing:
        lines.append("- 缺失：")
        lines.extend(f"  - {_display(reason)}" for reason in item.missing)
    lines.append("")

    if item.summary is not None:
        fence = _fence_for(item.summary)
        lines.append("### 摘要")
        lines.append("")
        lines.append(fence)
        lines.append(_fence_text(item.summary))
        lines.append(fence)
        lines.append("")
    elif _summary_requested(item):
        lines.append("### 摘要")
        lines.append("")
        lines.append("（摘要不可得：见上方缺失清单——如实标注，不以标题凑数）")
        lines.append("")

    if item.citations:
        lines.append(f"### 引文（{len(item.citations)} 条）")
        lines.append("")
        for i, cite in enumerate(item.citations, start=1):
            section = " / ".join(_display(s) for s in cite.section) or "—"
            timecode = f" · `{_display(cite.timecode)}`" if cite.timecode else ""
            lines.append(f"{i}. `{_display(cite.doc_id)}` · 章节 {section}{timecode}")
            fence = _fence_for(cite.quote)
            lines.append(fence)
            lines.append(_fence_text(cite.quote))
            lines.append(fence)
            lines.append("")

    if item.notes:
        lines.append(f"### 笔记（{len(item.notes)} 条）")
        lines.append("")
        for note in item.notes:
            head = (
                f"- （{_display(note.author)} · {_display(note.status)} · "
                f"{_display(note.kind)} · {_display(note.created_at)}）"
            )
            body = _display(note.body).replace("\n", "\n  ")
            lines.append(f"{head} {body}".rstrip())
        lines.append("")

    if item.attachments:
        lines.append(f"### 附件（{len(item.attachments)} 项 · 默认描述+哈希，不含内容）")
        lines.append("")
        for att in item.attachments:
            size = f"{att.bytes} B" if att.bytes is not None else "大小未登记"
            digest = _display(att.sha256) if att.sha256 else "sha256 未登记"
            copied = (
                f" · 已复制为附件目录下 `{_display(att.copied_file)}`"
                if att.copied_file
                else ""
            )
            lines.append(
                f"- {_display(att.description)} · kind={_display(att.kind)} · {size}"
                f" · sha256={digest}{copied}"
            )
        lines.append("")

    if item.origin_blocks:
        lines.append(f"### 原文块（{len(item.origin_blocks)} 块）")
        lines.append("")
        body: list[str] = []
        for block in item.origin_blocks:
            section = "/".join(_display(s) for s in block.section)
            if block.start_ms is not None and block.end_ms is not None:
                start = format_citation_timecode(block.start_ms)
                end = format_citation_timecode(block.end_ms)
                timing = f" · {start}-{end}"
            else:
                timing = ""
            body.append(
                f"[doc:{_fence_text(block.doc_id)}] kind={_fence_text(block.kind)}"
                f" origin={_fence_text(block.origin)}"
                f" section={section or '—'}{timing}"
            )
            body.append(_fence_text(block.text))
            body.append("")
        text = "\n".join(body)
        fence = _fence_for(text)
        lines.append(fence)
        lines.append(text)
        lines.append(fence)
        lines.append("")


def _summary_requested(item: BundleItem) -> bool:
    """摘要节是否被请求过（missing 里的摘要原因=请求但不可得）。"""
    return any("摘要" in reason for reason in item.missing) or item.summary is not None


def render_markdown(bundle: Bundle) -> str:
    """bundle → 人可读 Markdown（关 App 可读；引文可回溯 JSON 核对）。"""
    lines: list[str] = []
    lines.append("# 纸燕（Siftark） · 选定资料导出")
    lines.append("")
    lines.append(f"- 生成时间：{_display(bundle.generated_at)}")
    lines.append(f"- 导出范围：{_display(bundle.scope.description)}")
    lines.append(f"- 条目数：{bundle.scope.count}")
    lines.append("- 结构化核对：同目录 bundle.json（本文件引文 doc_id/quote 与其逐条对应）")
    lines.append("")
    lines.append("---")
    lines.append("")
    for index, item in enumerate(bundle.items, start=1):
        _render_item(index, item, lines)
    lines.append("---")
    lines.append("")
    lines.append("## 缺失与排除报告")
    lines.append("")
    if bundle.missing_report:
        for entry in bundle.missing_report:
            capture = f"/{_display(entry.capture_id)}" if entry.capture_id else ""
            lines.append(f"- {_display(entry.resource_id)}{capture} — {_display(entry.reason)}")
    else:
        lines.append("（无缺失或排除项）")
    lines.append("")
    text = "\n".join(lines)
    assert_no_leaks(text)
    return text
