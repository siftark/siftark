"""HTML → 结构化正文块（R03-T04；契约 §1.1/§2.1）。

两阶段策略（在 readability 文章定位基础上补结构保真）：

1. **readability 正文走查**：``Document(html).summary()`` 定位正文容器，
   全结构走查产出 heading/paragraph/list_item/table_row/code_block/quote 块
   （章节路径 = 文档序标题链，外→内）。
2. **原 DOM 恢复**：readability 丢掉有意义表格/列表时，从原 DOM 的正文容器
   （``article``/``main``，无则 ``body`` 兜底）重新走查，**只恢复**主走查未见
   的表格/列表（按规格化全文签名去重），并做噪声检查（nav/aside/footer
   祖先一律不恢复——不索引整页导航）。恢复块 ``meta.provenance_detail``
   标注来源，供质量层（T06）区分 readability 直得与恢复所得。

块语义（契约 §1.1）：

- 表格行 text=整行可读文本（单元格 " | " 连接），列名进 ``meta.headers``
  （首个含 th 的行，或 thead 首行；无表头则不设该键，不虚构）；仅表头的
  表只产表头块，不造数据行；
- 代码块换行保真、语言来自 ``language-*``/``lang-*`` 类名（无则不设键）；
- 列表项 ``meta.level`` 记层级（0 基）；列表项文本不含被拆出的嵌套
  表格/代码/子列表内容；
- 脚本/样式/表单控件等不可读内容不进块；原始 HTML 由调用方作为隔离原件
  留存，本模块不负责落盘。

已知边界：

- **恢复签名去重按规格化全文逐字比较**：正文里出现文本完全相同的第二张
  表格/列表（结构独立但内容一样）时，恢复阶段只保一份——内容仍可检索
  一次、不虚构；其相对形态是 readability 改写它保留的表格/列表文本时
  签名不匹配、原 DOM 副本再产一份（双份可检索，provenance_detail 可辨）。
  两种形态都零丢失，差别只在重复副本有无。
- 全部正文块可逐字映射回原 DOM 时，恢复块按原文顺序插回；无法完整映射
  时保留 readability 正文的稳定顺序，不猜测位置或补入被过滤的段落。
- 恢复范围限表格/列表/代码；readability 丢弃的段落/标题不恢复（整页
  readability 失败 → 空 blocks，由质量层如实报 partial，不伪装完整）。

预算与 ord/anchor 语义见 :mod:`siftark.extract.result`。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field

import lxml.html
from lxml.html import HtmlElement
from readability import Document

from siftark.contracts.records import ContentBlock
from siftark.extract.result import ExtractResult, RawBlock, finalize_blocks

__all__ = ["extract_blocks", "extract_document", "extract_content_html"]

#: code/pre 类名里的语言标记（与 adapters/web/extract.py 同规则）
_LANG_CLASS_RE = re.compile(r"(?:^|\s)(?:language|lang)-([\w+#.-]+)", re.IGNORECASE)
_VALID_LANG_RE = re.compile(r"^[\w+#.-]+$")

_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

#: 不可读/不进块的内容（脚本、样式、控件、嵌入媒体占位由 Markdown 路径负责）
_NOISE_TAGS = frozenset(
    {
        "script", "style", "noscript", "template", "head", "title", "meta", "link",
        "iframe", "video", "audio", "object", "embed", "svg", "canvas", "picture",
        "source", "img", "input", "select", "option", "textarea", "button", "form",
        "label", "map", "area", "track",
    }
)

#: 结构性噪声：正文走查中整体跳过（不索引整页导航/页脚/侧栏）
_SKIP_STRUCT_TAGS = frozenset({"nav", "aside", "footer"})

#: 递归走查的容器标签（其余未知标签按行内文本收编，宁多保正文）；
#: nav/aside/footer 不在此列——结构性噪声整体跳过
_CONTAINER_TAGS = frozenset(
    {
        "html", "body", "div", "article", "main", "section", "header", "figure",
        "figcaption", "center", "details", "summary", "address", "blockquote",
        "dd", "dt", "dl", "fieldset",
    }
)

#: 列表项文本中排除的嵌套结构（各自成块，不重复进 list_item 文本）
_LI_EXCLUDE_TAGS = frozenset({"ul", "ol", "table", "pre", "blockquote"})

#: 恢复阶段的噪声祖先（原 DOM 里表格/列表位于其中即不恢复）
_RECOVERY_NOISE_ANCESTORS = frozenset({"nav", "aside", "footer"})

#: 恢复块 meta.provenance_detail 的固定值
_RECOVERED_PROVENANCE = "recovered_from_original_dom"


@dataclass(slots=True)
class _WalkContext:
    """一次走查的累积状态：原始块 + 标题链 + 已见表格/列表签名。"""

    raw: list[RawBlock] = field(default_factory=list)
    #: (level, text) 自外向内；section() 取当前章节路径
    stack: list[tuple[int, str]] = field(default_factory=list)
    #: 已产块的表格/列表规格化签名（"table:…" / "list:…"），跨阶段共享
    seen: set[str] = field(default_factory=set)

    def section(self) -> tuple[str, ...]:
        return tuple(text for _, text in self.stack)

    def push_heading(self, level: int, text: str) -> None:
        self.stack = [(lv, tx) for lv, tx in self.stack if lv < level]
        self.stack.append((level, text))


# ---------------------------------------------------------------------------
# 文本工具
# ---------------------------------------------------------------------------


def _collapse(text: str) -> str:
    """块级文本空白折叠（换行与连续空白折成单空格；代码块不走这里）。"""
    return " ".join(text.split())


def _signature(kind: str, el: HtmlElement) -> str:
    """表格/列表的跨树去重签名：规格化全文（空白折叠后逐字比较）。"""
    return f"{kind}:{' '.join(el.text_content().split())}"


def _iter_children(el: HtmlElement):
    for child in el:
        if isinstance(child.tag, str):
            yield child


def _plain_text(
    el: HtmlElement, *, exclude: frozenset[str] = frozenset()
) -> str:
    """el 的可读纯文本（行内拼接，含 tail）：排除噪声标签与 exclude 子树。

    被 exclude 的子树自成块（如 li 内嵌表格），其 tail 仍属于父级文本流。
    """
    parts: list[str] = []
    if el.text:
        parts.append(el.text)
    for child in el:
        if not isinstance(child.tag, str):  # 注释/PI
            if child.tail:
                parts.append(child.tail)
            continue
        tag = child.tag.lower()
        skip_subtree = tag in _NOISE_TAGS or tag in _SKIP_STRUCT_TAGS or tag in exclude
        if skip_subtree:
            pass
        elif tag == "br":
            parts.append(" ")
        else:
            parts.append(_plain_text(child, exclude=exclude))
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _has_noise_ancestor(el: HtmlElement) -> bool:
    for ancestor in el.iterancestors():
        if (
            isinstance(ancestor.tag, str)
            and ancestor.tag.lower() in _RECOVERY_NOISE_ANCESTORS
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# 块发射
# ---------------------------------------------------------------------------


def _emit(
    ctx: _WalkContext,
    text: str,
    kind: str,
    *,
    meta: dict | None = None,
    is_code: bool = False,
    recovered: bool = False,
) -> None:
    if recovered:
        meta = {**(meta or {}), "provenance_detail": _RECOVERED_PROVENANCE}
    ctx.raw.append(
        RawBlock(
            text=text,
            kind=kind,
            section=ctx.section(),
            meta=meta or {},
            is_code=is_code,
        )
    )


# ---------------------------------------------------------------------------
# 各结构元素的走查
# ---------------------------------------------------------------------------


def _walk_heading(el: HtmlElement, ctx: _WalkContext, *, recovered: bool) -> None:
    text = _collapse(_plain_text(el))
    if not text:
        return
    ctx.push_heading(_HEADINGS[el.tag.lower()], text)
    if not recovered:  # 恢复阶段只借标题定位章节，不产标题块（避免整页标题涌入）
        _emit(ctx, text, "heading")


def _walk_paragraph(
    el: HtmlElement, ctx: _WalkContext, *, quote: bool, recovered: bool
) -> None:
    if recovered:
        return
    text = _collapse(_plain_text(el))
    if text:
        _emit(ctx, text, "quote" if quote else "paragraph")


def _extract_pre_text(el: HtmlElement) -> str:
    """Collect text inside ``<pre>``, turning ``<br>`` and sibling ``<code>`` into newlines."""
    parts: list[str] = []
    if el.text:
        parts.append(el.text)
    prev_was_code = False
    prev_code_ended_nl = False
    for child in el:
        if not isinstance(child.tag, str):
            if child.tail:
                parts.append(child.tail)
                if prev_was_code and "\n" in child.tail:
                    prev_code_ended_nl = True
            continue
        tag = child.tag.lower()
        if tag in _NOISE_TAGS:
            if child.tail:
                parts.append(child.tail)
                if prev_was_code and "\n" in child.tail:
                    prev_code_ended_nl = True
            continue
        if tag == "code":
            if prev_was_code and not prev_code_ended_nl:
                parts.append("\n")
            code_text = _extract_pre_text(child)
            parts.append(code_text)
            prev_was_code = True
            prev_code_ended_nl = code_text.endswith("\n")
        elif tag == "br":
            parts.append("\n")
            prev_was_code = False
            prev_code_ended_nl = False
        else:
            parts.append(_extract_pre_text(child))
            prev_was_code = False
            prev_code_ended_nl = False
        if child.tail:
            parts.append(child.tail)
            if prev_was_code and "\n" in child.tail:
                prev_code_ended_nl = True
    return "".join(parts)


def _walk_code(el: HtmlElement, ctx: _WalkContext, *, recovered: bool) -> bool:
    text = _extract_pre_text(el).strip("\n")
    if not text.strip():
        return False
    sig = _signature("code", el)
    if recovered and (sig in ctx.seen or _has_noise_ancestor(el)):
        return False
    language = None
    for node in [el, *el.iter("code")]:
        for attr in ("data-lang", "data-language"):
            raw = (node.get(attr) or "").strip()
            if raw:
                token = raw.split()[0]
                if _VALID_LANG_RE.fullmatch(token):
                    language = token
                    break
        if language:
            break
        for cls in (node.get("class") or "").split():
            match = _LANG_CLASS_RE.search(cls)
            if match:
                language = match.group(1)
                break
        if language:
            break
    meta = {} if language is None else {"language": language}
    _emit(ctx, text, "code_block", meta=meta, is_code=True, recovered=recovered)
    ctx.seen.add(sig)
    return True


def _table_rows(el: HtmlElement) -> list[tuple[HtmlElement, list[str], bool]]:
    """表格的数据行：[(tr, 单元格文本列表, 是否含 th)]，空行剔除。

    只收「最近祖先表格即 el」的 tr（嵌套表格的行归嵌套表自己）。
    """
    rows: list[tuple[HtmlElement, list[str], bool]] = []
    for tr in el.iter("tr"):
        parent = tr.getparent()
        while parent is not None and (
            not isinstance(parent.tag, str) or parent.tag.lower() != "table"
        ):
            parent = parent.getparent()
        if parent is not el:
            continue
        cells = [
            child for child in _iter_children(tr) if child.tag.lower() in ("th", "td")
        ]
        texts = [_collapse(_plain_text(cell, exclude=frozenset({"table"}))) for cell in cells]
        if not any(texts):
            continue
        has_th = any(cell.tag.lower() == "th" for cell in cells)
        rows.append((tr, texts, has_th))
    return rows


def _walk_table(el: HtmlElement, ctx: _WalkContext, *, recovered: bool) -> bool:
    sig = _signature("table", el)
    if recovered and (sig in ctx.seen or _has_noise_ancestor(el)):
        return False
    rows = _table_rows(el)
    if not rows:
        return False
    headers: list[str] | None = None
    header_row: HtmlElement | None = None
    for tr, texts, has_th in rows:
        if has_th:
            headers = texts
            header_row = tr
            break
    if headers is None:
        thead_rows = el.xpath("./thead/tr")
        if thead_rows:
            for tr, texts, _has_th in rows:
                if tr is thead_rows[0]:
                    headers = texts
                    header_row = tr
                    break
    caption = el.find("caption")
    if caption is not None:
        caption_text = _collapse(_plain_text(caption))
        if caption_text:
            _emit(ctx, caption_text, "paragraph", recovered=recovered)
    emitted = False
    for tr, texts, _has_th in rows:
        meta = {} if headers is None else {"headers": list(headers)}
        if tr is header_row:
            meta["is_header"] = True
        meta["cells"] = texts
        _emit(ctx, " | ".join(texts), "table_row", meta=meta, recovered=recovered)
        emitted = True
    # 单元格内嵌套表格：单元格文本已排除其内容，这里补走查**直接**嵌套表
    # （最近表格祖先即 el；更深层由各自父表负责，避免重复产块）
    for nested in el.iter("table"):
        if nested is el:
            continue
        parent = nested.getparent()
        while parent is not None and (
            not isinstance(parent.tag, str) or parent.tag.lower() != "table"
        ):
            parent = parent.getparent()
        if parent is el:
            emitted |= _walk_table(nested, ctx, recovered=recovered)
    if emitted:
        ctx.seen.add(sig)
    return emitted


def _walk_li_structures(
    el: HtmlElement, ctx: _WalkContext, *, depth: int, recovered: bool
) -> bool:
    """li 子树内的嵌套结构（ul/ol/table/pre/blockquote）按文档序各自成块。

    div/section 等包裹层不吞结构：递归下钻（``li > div > table`` 与直接
    ``li > table`` 同样产块；层级只在真正的 ul/ol 上 +1）。其余标签不产块
    ——其文本已并入 list_item 文本（``_LI_EXCLUDE_TAGS`` 排除结构子树），
    再产会重复。
    """
    emitted = False
    for child in _iter_children(el):
        tag = child.tag.lower()
        if tag in ("ul", "ol"):
            emitted |= _walk_list(child, ctx, depth=depth + 1, recovered=recovered)
        elif tag == "table":
            emitted |= _walk_table(child, ctx, recovered=recovered)
        elif tag == "pre":
            emitted |= _walk_code(child, ctx, recovered=recovered)
        elif tag == "blockquote":
            _walk_container(child, ctx, quote=True, recovered=recovered)
        elif tag in _CONTAINER_TAGS:
            emitted |= _walk_li_structures(child, ctx, depth=depth, recovered=recovered)
    return emitted


def _walk_list(
    el: HtmlElement, ctx: _WalkContext, *, depth: int, recovered: bool
) -> bool:
    sig = _signature("list", el)
    if recovered and (sig in ctx.seen or _has_noise_ancestor(el)):
        return False
    emitted = False
    for li in _iter_children(el):
        if li.tag.lower() in ("ul", "ol"):
            # Some MP editors put nested lists beside a li instead of inside
            # it. Preserve these siblings in source order as a child level.
            emitted |= _walk_list(li, ctx, depth=depth + 1, recovered=recovered)
            continue
        if li.tag.lower() != "li":
            continue
        text = _collapse(_plain_text(li, exclude=_LI_EXCLUDE_TAGS))
        if text:
            _emit(ctx, text, "list_item", meta={"level": depth}, recovered=recovered)
            emitted = True
        # li 内嵌套结构按文档序各自成块（包裹层下钻，见 _walk_li_structures）
        emitted |= _walk_li_structures(li, ctx, depth=depth, recovered=recovered)
    if emitted:
        ctx.seen.add(sig)
    return emitted


def _walk_container(
    el: HtmlElement, ctx: _WalkContext, *, quote: bool = False, recovered: bool = False
) -> None:
    """容器走查：行内文本累积成段（quote 上下文 → quote 块），块级子元素各自成块。

    recovered=True 时只让标题链与表格/列表/代码走查生效，段落类不产块
    （恢复阶段不重收 readability 已过滤的正文/导航文本）。
    """
    buffer: list[str] = []

    def flush() -> None:
        if recovered:
            buffer.clear()
            return
        text = _collapse("".join(buffer))
        buffer.clear()
        if text:
            _emit(ctx, text, "quote" if quote else "paragraph")

    if el.text:
        buffer.append(el.text)
    for child in el:
        if not isinstance(child.tag, str):
            if child.tail:
                buffer.append(child.tail)
            continue
        tag = child.tag.lower()
        if tag in _NOISE_TAGS or tag in _SKIP_STRUCT_TAGS:
            pass
        elif tag in _HEADINGS:
            flush()
            _walk_heading(child, ctx, recovered=recovered)
        elif tag == "p":
            flush()
            _walk_paragraph(child, ctx, quote=quote, recovered=recovered)
        elif tag == "pre":
            flush()
            _walk_code(child, ctx, recovered=recovered)
        elif tag in ("ul", "ol"):
            flush()
            _walk_list(child, ctx, depth=0, recovered=recovered)
        elif tag == "table":
            flush()
            _walk_table(child, ctx, recovered=recovered)
        elif tag == "blockquote":
            flush()
            _walk_container(child, ctx, quote=True, recovered=recovered)
        elif tag in ("li", "tr", "td", "th", "dt", "dd", "figcaption", "caption"):
            flush()
            _walk_paragraph(child, ctx, quote=quote, recovered=recovered)
        elif tag == "hr":
            flush()
        elif tag == "br":
            buffer.append(" ")
        elif tag in _CONTAINER_TAGS:
            flush()
            _walk_container(child, ctx, quote=quote, recovered=recovered)
        else:
            buffer.append(_plain_text(child))
        if child.tail:
            buffer.append(child.tail)
    flush()


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def _readability_summary(html: str, url: str) -> str:
    try:
        return Document(html, url=url).summary(html_partial=True)
    except Exception:  # readability 对空壳/畸形输入抛 ParserError 等：如实按无正文处理
        return ""


def _recovery_containers(root: HtmlElement) -> list[HtmlElement]:
    """原 DOM 的正文容器：article/main（GOAT 型多 tab 页=多个 main 全收），
    无则 body 兜底（噪声检查仍在元素级生效）。"""
    containers = root.xpath("//article | //main")
    if containers:
        return containers
    body = root.xpath("//body")
    return body if body else [root]


def _restore_order(raw: list[RawBlock], original: list[RawBlock]) -> list[RawBlock]:
    """Order only existing blocks; never import discarded source paragraphs."""
    positions: dict[tuple[str, str], deque[int]] = defaultdict(deque)
    for index, block in enumerate(original):
        positions[(block.kind, _collapse(block.text))].append(index)
    counts = Counter((block.kind, _collapse(block.text)) for block in raw)
    if any(len(positions[key]) > count for key, count in counts.items()):
        return raw  # A repeated source occurrence was discarded; position is ambiguous.
    mapped: list[tuple[int, RawBlock]] = []
    for block in raw:
        bucket = positions.get((block.kind, _collapse(block.text)))
        if not bucket:
            return raw  # Readability rewrote text: retain its stable order.
        mapped.append((bucket.popleft(), block))
    return [block for _, block in sorted(mapped, key=lambda item: item[0])]


def extract_content_html(html: str) -> ExtractResult:
    """Walk an adapter-selected body without locating/filtering it a second time.

    The caller must select the article container first. Budgets, structure,
    script exclusion and order match the ordinary HTML extraction path.
    """
    root = lxml.html.fromstring(html)
    ctx = _WalkContext()
    _walk_container(root, ctx)
    blocks, dropped = finalize_blocks(ctx.raw)
    return ExtractResult(blocks=blocks, dropped_blocks=dropped)


def extract_document(
    html: str,
    *,
    base_url: str | None = None,
    content_html: str | None = None,
    page_root: HtmlElement | None = None,
    content_root: HtmlElement | None = None,
) -> ExtractResult:
    """原始 HTML → ExtractResult（readability 正文 + 原 DOM 表格/列表恢复）。

    :param html: 原始响应 HTML（原始件由调用方留档，本函数只读）。
    :param base_url: 页面 URL（预留：链接/图注关联与绝对化的基准；块文本
        为纯可读文本，当前不携带链接目标）。
    :param content_html: 可选预计算的 readability summary HTML（跳过重复 Readability）。
    :param page_root: 可选预解析原 DOM 树（只读复用，不修改）。
    :param content_root: 可选预解析正文容器 DOM 树（跳过重复 Readability 与解析）。
    """
    if not isinstance(html, str):
        raise TypeError(f"html 必须是 str，得到 {type(html).__name__}")
    if not html.strip() and page_root is None and content_root is None and not content_html:
        return ExtractResult(blocks=[], dropped_blocks=0, recovered_elements=0)

    ctx = _WalkContext()
    if content_root is not None:
        content_node: HtmlElement | None = content_root
    else:
        summary_html = (
            content_html if content_html is not None else _readability_summary(html, base_url or "")
        )
        content_node = None
        if summary_html and summary_html.strip():
            try:
                content_node = lxml.html.fromstring(summary_html)
            except Exception:
                content_node = None
    if content_node is not None:
        _walk_container(content_node, ctx)

    recovered = 0
    if page_root is not None:
        page_node: HtmlElement | None = page_root
    else:
        try:
            page_node = lxml.html.fromstring(html)
        except Exception:
            page_node = None
    if page_node is not None:
        original_ctx = _WalkContext()
        for container in _recovery_containers(page_node):
            _walk_container(container, original_ctx)
            recovery_ctx = _WalkContext(seen=ctx.seen)
            before = len(recovery_ctx.seen)
            _walk_container(container, recovery_ctx, recovered=True)
            ctx.raw.extend(recovery_ctx.raw)
            recovered += len(recovery_ctx.seen) - before
        ctx.raw = _restore_order(ctx.raw, original_ctx.raw)

    blocks, dropped = finalize_blocks(ctx.raw)
    return ExtractResult(blocks=blocks, dropped_blocks=dropped, recovered_elements=recovered)


def extract_blocks(html: str, *, base_url: str | None = None) -> list[ContentBlock]:
    """便捷入口：只取结构块列表（截断/恢复信息在 :func:`extract_document`）。"""
    return extract_document(html, base_url=base_url).blocks
