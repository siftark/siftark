"""正文提取与结构保留的 Markdown 转换（任务卡 P1-T7）。

两步走：

1. readability-lxml 定位正文容器：``Document(html, url).summary()``；
   元数据（标题/作者/发布日期）从**原始页面**的 meta / title / time 标签
   提取，优先级：og:title > <title> > readability 标题；作者
   meta[name=author] > article:author；日期 article:published_time >
   <time datetime>。均无则 None（**不猜**）。
2. content_html → Markdown **自己写**（lxml 遍历，不引入 markdownify 等
   第三方库，选型纪律）：h1-h6 → #..######、p → 空行分段、pre/code →
   围栏代码块（识别 language-* 类名）、ul/ol → - / 1.（嵌套缩进）、
   table → Markdown 表格、strong/em → **/*、a → [text](href)、img →
   ![alt](src)、blockquote → > 前缀。链接与图片地址相对页面 URL
   绝对化（供图片本地化下载）。

嵌入媒体（iframe/video/embed/object/audio）是 P2 子资源，本卡只标注
不处理：正文容器内的转 ``<!-- embedded media: <url> -->`` 占位注释。
readability 的 sanitize 会丢弃非视频站 iframe，故对原始页面
article/main 容器再扫一遍，把正文里消失的嵌入媒体追加占位注释
（只标注，不下载，不渲染）。

抓取内容永远当数据：本模块不执行页面里的任何脚本，提取的文本只做
字符串处理。
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

import lxml.etree
import lxml.html
from lxml.html import HtmlElement
from readability import Document
from readability.readability import Unparseable

from siftark.adapters.web.image_sources import (
    count_unrasterized_charts,
    extract_image_url,
)

__all__ = ["ExtractedArticle", "extract_article"]

#: 视频站 iframe 之外 readability 会丢的嵌入媒体标签（占位注释用）
_EMBED_TAGS = ("iframe", "video", "embed", "object", "audio")

#: code/pre 类名里的语言标记（围栏代码块语言）
_LANG_CLASS_RE = re.compile(r"(?:^|\s)(?:language|lang)-([\w+#.-]+)", re.IGNORECASE)
_VALID_LANG_RE = re.compile(r"^[\w+#.-]+$")

#: content_md 里已生成的嵌入媒体占位注释（回补扫描去重用）
_EMBEDDED_MD_RE = re.compile(r"<!-- embedded media: (\S+) -->")

#: 标题标签 → Markdown 井号
_HEADINGS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "#####", "h6": "######"}

#: 透明容器标签：不产生自己的 Markdown 语法，只递归渲染子节点
_TRANSPARENT_TAGS = frozenset(
    {
        "html",
        "body",
        "div",
        "article",
        "section",
        "main",
        "header",
        "footer",
        "aside",
        "nav",
        "figure",
        "figcaption",
        "dl",
        "dt",
        "dd",
        "center",
        "span",
        "font",
        "small",
        "label",
        "picture",
        "source",
        "template",
    }
)

#: 块级标签：在容器层遇到时各自成块
_BLOCK_TAGS = (
    frozenset(_HEADINGS)
    | {
        "p",
        "pre",
        "blockquote",
        "ul",
        "ol",
        "table",
        "hr",
        "br",
    }
    | _TRANSPARENT_TAGS
    | frozenset(_EMBED_TAGS)
)
# 注意 span 不在 _BLOCK_TAGS：span 属行内——曾在 _TRANSPARENT_TAGS 里连带被并入
# 块级，导致 _inline 把 span 整体丢弃（公众号正文全包在 span 内，整篇被丢，
# 只剩分隔符——live 教训 2026-10-05）。

_INLINE_SKIP_TAGS = frozenset({"script", "style", "noscript", "head", "template"})


@dataclass(frozen=True, slots=True)
class ExtractedArticle:
    """一篇文章的提取结果。

    - ``content_html``：readability 定位的正文容器 HTML（summary 原文）；
    - ``content_md``：content_html 的结构保留 Markdown（嵌入媒体占位注释
      含正文容器内被 readability 丢弃者的回补）；
    - ``paragraphs``：正文 p 元素的纯文本（按文档序，供后续 documents 表
      建检索单元；本卡不写 documents）；
    - ``published_at``：页面声明的原始字符串（带不带时区原样保留，
      manifest 侧自行决定取舍）；均无则 None（不猜）。
    """

    title: str
    author: str | None
    published_at: str | None
    content_html: str
    content_md: str
    paragraphs: list[str] = field(default_factory=list)
    unrasterized_charts: int = 0


# ---------------------------------------------------------------------------
# 元数据提取（原始页面 meta / title / time；均无则 None，不猜）
# ---------------------------------------------------------------------------


def _meta_content(
    root: HtmlElement, *, name: str | None = None, prop: str | None = None
) -> str | None:
    if name is not None:
        el = root.xpath(f'//meta[@name="{name}"]')
    else:
        el = root.xpath(f'//meta[@property="{prop}"]')
    for meta in el:
        content = (meta.get("content") or "").strip()
        if content:
            return content
    return None


def _first_non_empty(*values: str | None) -> str | None:
    for value in values:
        if value and value.strip():
            return value.strip()
    return None


def _time_datetime(root: HtmlElement) -> str | None:
    found = root.xpath("(//time[@datetime])[1]/@datetime")
    return found[0].strip() if found else None


def _extract_metadata(
    root: HtmlElement, readability_title: str
) -> tuple[str, str | None, str | None]:
    og_title = _meta_content(root, prop="og:title")
    doc_title = root.xpath("string(//title)").strip() if root.xpath("//title") else None
    title = _first_non_empty(og_title, doc_title, readability_title, "")
    author = _first_non_empty(
        _meta_content(root, name="author"), _meta_content(root, prop="article:author")
    )
    published = _first_non_empty(
        _meta_content(root, prop="article:published_time"), _time_datetime(root)
    )
    return (title or "", author, published)


# ---------------------------------------------------------------------------
# content_html → Markdown（lxml 遍历，自写转换器）
# ---------------------------------------------------------------------------


def _absolute(url: str, base: str) -> str:
    if not url:
        return url
    return urljoin(base, url.strip())


def _inline(el: HtmlElement, base_url: str, *, in_li: bool = False) -> str:
    """渲染 el 的行内内容（文本 + 行内子元素 + tail），块级子元素跳过。

    in_li=True 时列表嵌套块（ul/ol）也不渲染（由列表渲染器单独处理）。
    """
    parts: list[str] = []
    if el.text and el.text.strip("\n"):
        parts.append(el.text)
    for child in el:
        if not isinstance(child.tag, str):
            continue
        tag = child.tag.lower()
        if tag in _INLINE_SKIP_TAGS:
            pass
        elif tag in ("strong", "b"):
            inner = _inline(child, base_url)
            core = inner.strip()
            if core:
                lead = inner[: len(inner) - len(inner.lstrip())]
                trail = inner[len(inner.rstrip()) :]
                parts.append(f"{lead}**{core}**{trail}")
        elif tag in ("em", "i"):
            inner = _inline(child, base_url)
            core = inner.strip()
            if core:
                lead = inner[: len(inner) - len(inner.lstrip())]
                trail = inner[len(inner.rstrip()) :]
                parts.append(f"{lead}*{core}*{trail}")
        elif tag == "code":
            code_text = child.text_content()
            if code_text.strip():
                stripped = code_text.strip()
                fence = _backtick_fence(stripped, min_len=1)
                if stripped.startswith("`") or stripped.endswith("`"):
                    parts.append(f"{fence} {stripped} {fence}")
                else:
                    parts.append(f"{fence}{stripped}{fence}")
        elif tag == "a":
            inner = _inline(child, base_url).strip()
            href = _absolute(child.get("href") or "", base_url)
            if href:
                parts.append(f"[{inner or href}]({href})")
            elif inner:
                parts.append(inner)
        elif tag == "img":
            src = extract_image_url(child, base_url)
            if src:
                parts.append(_image_md(child, src))
        elif tag == "br":
            parts.append("\n")
        elif tag in ("ul", "ol") and in_li:
            pass  # 嵌套列表由列表渲染器处理
        elif tag in _TRANSPARENT_TAGS:
            # 透明容器（span/font/label…）本质是行内包裹层：递归取内容。
            # 曾走下面的块级丢弃分支——公众号正文全包在 span 里，整篇被丢
            # 只剩分隔符（live 教训 2026-10-05：source-text 281 字节空壳）
            parts.append(_inline(child, base_url, in_li=in_li))
        elif tag in _BLOCK_TAGS:
            pass  # 块级子元素混进行内上下文（脏页面）：交给上层容器
        else:
            parts.append(_inline(child, base_url, in_li=in_li))
        if child.tail and child.tail.strip("\n"):
            parts.append(child.tail)
    return "".join(parts)


def _collapse(text: str) -> str:
    """块级输出的空白折叠：换行与连续空白折成单个空格（代码块不走这里）。"""
    return " ".join(text.split())


def _image_md(el: HtmlElement, src: str) -> str:
    """img 元素 → ``![alt](src "title")``（R14-T03/REV08：title 随图保留）。

    alt 里的方括号替换为圆括号（防提前闭合）；title 里的双引号替换为
    单引号（markdown 标题字面量以双引号定界）。均无虚构：属性缺失就省略。
    """
    alt = (el.get("alt") or "").strip().replace("[", "(").replace("]", ")")
    title = (el.get("title") or "").strip().replace('"', "'")
    title_part = f' "{title}"' if title else ""
    return f"![{alt}]({src}{title_part})"


def _backtick_fence(content: str, *, min_len: int) -> str:
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", content)), default=0)
    return "`" * max(min_len, longest + 1)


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
        if tag in _INLINE_SKIP_TAGS:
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


def _code_language(el: HtmlElement) -> str:
    for node in [el, *el.iter("code")]:
        for attr in ("data-lang", "data-language"):
            raw = (node.get(attr) or "").strip()
            if raw:
                token = raw.split()[0]
                if _VALID_LANG_RE.fullmatch(token):
                    return token
        for cls in (node.get("class") or "").split():
            match = _LANG_CLASS_RE.search(cls)
            if match:
                return match.group(1)
    return ""


def _fenced_code(el: HtmlElement) -> str:
    lang = _code_language(el)
    code = _extract_pre_text(el).rstrip("\n")
    fence = _backtick_fence(code, min_len=3)
    return f"{fence}{lang}\n{code}\n{fence}"


def _direct_table_rows(table_el: HtmlElement) -> list[HtmlElement]:
    """Return ``<tr>`` rows owned directly by ``table_el`` (excluding nested tables)."""
    rows: list[HtmlElement] = []
    for child in table_el:
        if not isinstance(child.tag, str):
            continue
        tag = child.tag.lower()
        if tag == "tr":
            rows.append(child)
        elif tag in ("thead", "tbody", "tfoot"):
            for sub in child:
                if isinstance(sub.tag, str) and sub.tag.lower() == "tr":
                    rows.append(sub)
    return rows


def _table(el: HtmlElement, base_url: str) -> str:
    rows: list[list[str]] = []
    for tr in _direct_table_rows(el):
        cells = []
        for cell in tr:
            if isinstance(cell.tag, str) and cell.tag.lower() in ("th", "td"):
                rendered = _render_children(cell, base_url)
                text = _collapse(rendered).replace("|", "\\|")
                cells.append(text)
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    for row in rows:
        row.extend([""] * (width - len(row)))
    lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    for row in rows[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _render_li_parts(li: HtmlElement, base_url: str, *, depth: int) -> tuple[str, list[str]]:
    """Render an ``<li>`` preserving ``<p>``, ``<pre>``, and other block children."""
    inline_buf: list[str] = []
    parts: list[str] = []

    def flush_inline() -> None:
        if inline_buf:
            text = _collapse("".join(inline_buf))
            if text:
                parts.append(text)
            inline_buf.clear()

    if li.text and li.text.strip("\n"):
        inline_buf.append(li.text)
    for child in li:
        if not isinstance(child.tag, str):
            continue
        tag = child.tag.lower()
        if tag in _INLINE_SKIP_TAGS:
            pass
        elif tag == "ul":
            flush_inline()
            nested = _list(child, base_url, ordered=False, depth=depth + 1)
            if nested:
                parts.append(nested)
        elif tag == "ol":
            flush_inline()
            nested = _list(child, base_url, ordered=True, depth=depth + 1)
            if nested:
                parts.append(nested)
        elif tag == "br":
            inline_buf.append("\n")
        elif tag in _BLOCK_TAGS and tag not in _TRANSPARENT_TAGS:
            flush_inline()
            block = _render_block(child, base_url)
            if block.strip():
                parts.append(block)
        elif tag == "img":
            src = extract_image_url(child, base_url)
            if src:
                inline_buf.append(_image_md(child, src))
        else:
            rendered = _inline(child, base_url, in_li=True)
            if rendered:
                inline_buf.append(rendered)
        if child.tail and child.tail.strip("\n"):
            inline_buf.append(child.tail)
    flush_inline()

    if not parts:
        return "", []
    first = parts[0]
    if "\n" in first or first.startswith("  " * (depth + 1)):
        return "", parts
    return first, parts[1:]


def _list(el: HtmlElement, base_url: str, *, ordered: bool, depth: int = 0) -> str:
    lines: list[str] = []
    indent = "  " * depth
    cont_indent = "  " * (depth + 1)
    index = 0
    for li in el:
        if not (isinstance(li.tag, str) and li.tag.lower() == "li"):
            continue
        head, extras = _render_li_parts(li, base_url, depth=depth)
        if not head and not extras:
            continue
        index += 1
        marker = f"{index}. " if ordered else "- "
        lines.append(f"{indent}{marker}{head}".rstrip())
        for extra in extras:
            if extra.startswith(cont_indent) or extra.startswith(f"{cont_indent}- "):
                lines.append(extra)
            else:
                indented = "\n".join(
                    f"{cont_indent}{line}" if line else "" for line in extra.splitlines()
                )
                lines.append(indented)
    return "\n".join(lines)


def _embedded_comment(el: HtmlElement, base_url: str) -> str:
    src = el.get("src") or el.get("data") or ""
    if not src:
        for source in el.iter("source"):
            src = source.get("src") or ""
            if src:
                break
    src = _absolute(src, base_url)
    if not src:
        return ""
    return f"<!-- embedded media: {src} -->"


def _render_block(el: HtmlElement, base_url: str) -> str:
    tag = el.tag.lower()
    if tag in _HEADINGS:
        text = _collapse(_inline(el, base_url))
        return f"{_HEADINGS[tag]} {text}".rstrip() if text else ""
    if tag == "p":
        return _collapse(_inline(el, base_url))
    if tag == "pre":
        return _fenced_code(el)
    if tag == "blockquote":
        inner = _render_children(el, base_url)
        if not inner.strip():
            return ""
        return "\n".join(f"> {line}" for line in inner.splitlines())
    if tag == "ul":
        return _list(el, base_url, ordered=False)
    if tag == "ol":
        return _list(el, base_url, ordered=True)
    if tag == "table":
        return _table(el, base_url)
    if tag == "hr":
        return "---"
    if tag == "img":
        src = extract_image_url(el, base_url)
        if not src:
            return ""
        return _image_md(el, src)
    if tag in _EMBED_TAGS:
        return _embedded_comment(el, base_url)
    # 透明容器 / 未知标签：递归子节点
    return _render_children(el, base_url)


def _render_children(el: HtmlElement, base_url: str) -> str:
    """渲染容器的子节点流：文本/行内元素累积成段，块级元素各自成块。"""
    blocks: list[str] = []
    inline_buffer: list[str] = []

    def flush() -> None:
        if inline_buffer:
            text = _collapse("".join(inline_buffer))
            if text:
                blocks.append(text)
            inline_buffer.clear()

    if el.text and el.text.strip("\n"):
        inline_buffer.append(el.text)
    for child in el:
        if not isinstance(child.tag, str):
            continue
        tag = child.tag.lower()
        if tag in _INLINE_SKIP_TAGS:
            continue
        if tag == "br":
            inline_buffer.append("\n")
        elif tag in _BLOCK_TAGS or tag in ("td", "th", "tr", "li"):
            flush()
            block = _render_block(child, base_url)
            if block.strip():
                blocks.append(block)
        else:
            # R14-T03：img 是叶子元素（无子节点），走 ``_inline`` 会因「只有
            # 子节点分支」被静默丢弃——figure/正文直挂的图在这里直接渲染，
            # 否则新抓取的独立图片根本进不了 content_md（链路实测缺口）。
            if tag == "img":
                src = extract_image_url(child, base_url)
                rendered = _image_md(child, src) if src else ""
            else:
                rendered = _inline(child, base_url)
            if rendered:
                inline_buffer.append(rendered)
        if child.tail and child.tail.strip("\n"):
            inline_buffer.append(child.tail)
    flush()
    # 块间统一空行分段；blockquote 等多行块保持内部换行
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# 嵌入媒体回补：readability sanitize 丢掉的非视频 iframe 在原始页面再扫一遍
# ---------------------------------------------------------------------------


def _collect_embedded_urls(scope: HtmlElement | None, *, base_url: str = "") -> list[str]:
    if scope is None:
        return []
    urls: list[str] = []
    for el in scope.iter(*_EMBED_TAGS):
        comment = _embedded_comment(el, base_url=base_url)
        match = re.search(r"embedded media: (\S+)", comment)
        if match and match.group(1) not in urls:
            urls.append(match.group(1))
    return urls


def _content_scope(root: HtmlElement) -> HtmlElement | None:
    """原始页面的正文范围容器（article/main，无则不回补）。"""
    for xpath in ("//article", "//main"):
        found = root.xpath(xpath)
        if found:
            return found[0]
    return None


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def _extract_article_with_roots(
    html: str, url: str, *, page_root: HtmlElement | None = None
) -> tuple[ExtractedArticle, HtmlElement | None]:
    """Extract article metadata/markdown and return the parsed ``content_root`` for reuse."""
    if not html or not html.strip():
        return (
            ExtractedArticle(
                title="",
                author=None,
                published_at=None,
                content_html="",
                content_md="",
                paragraphs=[],
                unrasterized_charts=0,
            ),
            None,
        )
    try:
        doc_source = copy.deepcopy(page_root) if page_root is not None else html
        doc = Document(doc_source, url=url)
        content_html = doc.summary(html_partial=True)
        readability_title = (doc.short_title() or "").strip()
        orig_root = page_root if page_root is not None else lxml.html.fromstring(html)
        content_root = lxml.html.fromstring(content_html)
    except (Unparseable, lxml.etree.LxmlError, ValueError):
        return (
            ExtractedArticle(
                title="",
                author=None,
                published_at=None,
                content_html="",
                content_md="",
                paragraphs=[],
                unrasterized_charts=0,
            ),
            None,
        )

    title, author, published_at = _extract_metadata(orig_root, readability_title)
    content_md = _render_children(content_root, url).strip()

    paragraphs = [
        (p.text_content() or "").strip()
        for p in content_root.iter("p")
        if (p.text_content() or "").strip()
    ]

    orig_scope = _content_scope(orig_root)
    emitted = set(_EMBEDDED_MD_RE.findall(content_md))
    fallback_urls = [
        src
        for src in _collect_embedded_urls(orig_scope, base_url=url)
        if src not in emitted
    ]
    if fallback_urls:
        extra = "\n\n".join(f"<!-- embedded media: {src} -->" for src in fallback_urls)
        content_md = f"{content_md}\n\n{extra}" if content_md else extra

    chart_count = max(
        count_unrasterized_charts(content_root),
        count_unrasterized_charts(orig_scope),
    )
    return (
        ExtractedArticle(
            title=title,
            author=author,
            published_at=published_at,
            content_html=content_html,
            content_md=content_md,
            paragraphs=paragraphs,
            unrasterized_charts=chart_count,
        ),
        content_root,
    )


def extract_article(
    html: str, url: str, *, page_root: HtmlElement | None = None
) -> ExtractedArticle:
    """原始页面 HTML → ExtractedArticle（readability 定位 + 自写 Markdown 转换）。

    :param html: 原始响应 HTML（FetchedPage.html）
    :param url: 页面 URL（相对链接/图片地址绝对化的基准）
    :param page_root: 可选预解析原始 DOM 树（只读复用，内部给 readability 传拷贝）
    """
    article, _content_root = _extract_article_with_roots(html, url, page_root=page_root)
    return article
