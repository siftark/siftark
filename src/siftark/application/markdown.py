"""安全 Markdown 阅读渲染（R02-T15，对应 R01-4 / R01-13）。

R01-13 的根因之一：``webui/render.py`` 的 ``_md_preview_html`` 是摘要
预览用的最小渲染（标题/引用/列表/时间码 chip），不产 ``a``/``img``/
``pre``/``code``/``table``——文章全文在库里完整可读，页面上却读不了。
本模块给阅读页提供完整且**安全**的 Markdown→HTML 片段（不含 html/body
骨架，由调用方包 layout）。

支持范围——块级：ATX/setext 标题、有序/无序（可嵌套）列表、引用、
分隔线、围栏代码块（``` / ~~~）、GFM 管道表格、段落；行内：代码 span、
粗/斜/删除线、链接、图片、尖括号自动链接、反斜杠转义。不支持缩进
代码块与脚注（本库语料不产这两种形态；缩进行按普通段落文本处理）。

安全模型（纵深两层，恶意样本的最终防线是第 2 层）：

1. 渲染层只自产白名单标签；代码块/代码 span/alt/title 等字面内容在
   拼接时即 ``html.escape``，原文里的裸 HTML 以原文形态交给第 2 层；
2. 产物整体过 :func:`sanitize_html`（stdlib ``html.parser`` 白名单
   清洗）：``script``/``style``/``iframe``/``svg`` 等连同内容整体丢弃；
   未知标签剥壳留文；``on*`` 事件属性与 ``style`` 属性一律剥离；URL
   属性复检——``href`` 仅 http(s)，``src`` 仅站内相对端点（远程、
   ``data:``、``javascript:``、协议相对 ``//host`` 全拒）。原文脚本
   **永不执行**，远程资源**永不加载**。

链接策略：仅 http(s) 生效，统一附加 ``rel="noopener noreferrer"`` 与
``target="_blank"``；相对链接与 ``javascript:``/``data:`` 等渲染为纯
文本（阅读端没有原文 base URL，相对链接无法安全解析，不猜）。

图片策略：远程图片不加载（占位说明，仅显示主机名）；本地图片经可注入
的 ``asset_src`` 回调改写为登记资产端点（``/api/assets/{rid}/{cid}?path=…``，
端点与回调由主控接线）；``.svg`` 一律不内联（占位 +「在资料包中打开」
链接，防 SVG 内嵌脚本）。

零第三方依赖：锁文件无 markdown 库，且本任务文件归属不含
pyproject/uv.lock（无法新增依赖），渲染器为 stdlib 实现。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html import escape as escape_html
from html.parser import HTMLParser
from urllib.parse import urlsplit

__all__ = ["AssetSrc", "heading_anchors", "render_markdown_safe", "sanitize_html"]

#: 本地图片路径 → 登记资产端点 URL；返回 None/抛错 = 未登记（占位）
AssetSrc = Callable[[str], "str | None"]


@dataclass(slots=True)
class _RenderCtx:
    """一次渲染的上下文（asset_src 回调 + 目录锚点收集）。"""

    asset_src: AssetSrc | None = None
    #: (level, 纯文本, html id)；id 与渲染输出严格一致（同一解析路径产出）
    headings: list[tuple[int, str, str]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 行内解析（最早 token 优先的递归下降：代码 span / 自动链接 / 图片 / 链接 / 强调）
# ---------------------------------------------------------------------------

_CODESPAN_RE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.S)
_AUTOLINK_RE = re.compile(r"<(https?://[^<>\s]+)>")
_LINK_RE = re.compile(
    r"(?P<bang>!?)"
    r"\[(?P<text>(?:[^\[\]]|\[[^\[\]]*\])*)\]"
    r"\(\s*(?P<url>(?:[^\s()]|\([^()\s]*\))+)"
    r'(?:\s+"(?P<title>(?:[^"\\]|\\.)*)")?\s*\)',
    re.S,
)
#: 强调开标记（按优先级排列；``_`` 不允许词内）
_EMPH_OPEN_RE = re.compile(r"\*\*\*|\*\*|__|~~|(?<![\w])_(?!\s)|\*(?!\s)")
#: token → 闭标记正则（闭标记不允许紧邻空白；``_`` 不允许词内）
_EMPH_CLOSE: dict[str, re.Pattern[str]] = {
    "***": re.compile(r"(?<!\s)\*\*\*"),
    "**": re.compile(r"(?<!\s)\*\*"),
    "__": re.compile(r"(?<!\s)__"),
    "~~": re.compile(r"(?<!\s)~~"),
    "*": re.compile(r"(?<!\s)\*"),
    "_": re.compile(r"(?<!\s)_(?![\w])"),
}
#: token → (开标签, 闭标签)
_EMPH_WRAP: dict[str, tuple[str, str]] = {
    "***": ("<strong><em>", "</em></strong>"),
    "**": ("<strong>", "</strong>"),
    "__": ("<strong>", "</strong>"),
    "~~": ("<del>", "</del>"),
    "*": ("<em>", "</em>"),
    "_": ("<em>", "</em>"),
}
#: 行内反斜杠转义（CommonMark 标点集的常用子集）
_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!~|>])")


def _unescaped_codespans(raw: str):
    pos = 0
    while match := _CODESPAN_RE.search(raw, pos):
        before = match.start()
        while before > 0 and raw[before - 1] == '\\':
            before -= 1
        backslashes = match.start() - before
        if backslashes % 2 == 0:
            yield match
            pos = match.end()
        else:
            pos = match.start() + len(match.group(1))

#: 页内锚白名单（R03-T19：#rd-<doc_id> 等——id 字符集 ULIDI 同族 + 连字符）
_ANCHOR_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")

#: 强调嵌套深度上限（防恶意长串 ``*****…`` 递归）
_MAX_EMPH_DEPTH = 16


def _find_emph_region(raw: str, pos: int) -> tuple[int, str, int] | None:
    """从 pos 起找第一个「有配对闭标记」的强调开标记。

    返回 (开标记起点, token, 闭标记终点)；没有可配对的开标记 → None。
    开标记无配对时跳过该候选继续向后找（保持扫描推进，不死循环）。
    """
    for m in _EMPH_OPEN_RE.finditer(raw, pos):
        token = m.group(0)
        closer = _EMPH_CLOSE[token].search(raw, m.end())
        if closer is None:
            continue
        inner = raw[m.end() : closer.start()]
        if not inner.strip():
            continue
        return m.start(), token, closer.end()
    return None


def _inline_html(raw: str, ctx: _RenderCtx, depth: int = 0) -> str:
    """行内 markdown → HTML。字面文本不做转义（交给 sanitize_html 统一
    转义并过滤），本函数自产标签的字面内容（代码 span）单独转义。"""
    out: list[str] = []
    pos = 0
    while pos < len(raw):
        mc = _CODESPAN_RE.search(raw, pos)
        ml = _LINK_RE.search(raw, pos)
        ma = _AUTOLINK_RE.search(raw, pos)
        candidates = [m for m in (mc, ml, ma) if m is not None]
        me = None if depth >= _MAX_EMPH_DEPTH else _find_emph_region(raw, pos)
        best = min(candidates, key=lambda m: m.start()) if candidates else None
        if best is None and me is None:
            out.append(raw[pos:])
            break
        if best is not None and (me is None or best.start() <= me[0]):
            out.append(raw[pos : best.start()])
            if best is mc:
                out.append(f"<code>{escape_html(best.group(2))}</code>")
            elif best is ma:
                url = best.group(1)
                out.append(_active_link(url, url, None, ctx))
            else:
                out.append(_link_or_image_html(best, ctx))
            pos = best.end()
        else:
            start, token, end = me
            out.append(raw[pos:start])
            open_tag, close_tag = _EMPH_WRAP[token]
            inner = _inline_html(raw[start + len(token) : end - len(token)], ctx, depth + 1)
            out.append(open_tag + inner + close_tag)
            pos = end
    return "".join(out)


def _active_link(url: str, inner_html: str, title: str | None, ctx: _RenderCtx) -> str:
    """http(s) 链接的统一产出（inner_html 已是行内渲染结果或转义文本）。"""
    t = f' title="{escape_html(title)}"' if title else ""
    return (
        f'<a href="{escape_html(url)}"{t} target="_blank" rel="noopener noreferrer">'
        f"{inner_html}</a>"
    )


def _link_or_image_html(m: re.Match[str], ctx: _RenderCtx) -> str:
    """``[text](url)`` / ``![alt](url)`` token → 链接或图片（含安全策略）。"""
    url = m.group("url").strip()
    title = (m.group("title") or "").replace('\\"', '"')
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if m.group("bang"):  # ![alt](url)
        alt = m.group("text")
        if scheme in ("http", "https"):
            host = parts.hostname or ""
            return f'<span class="md-img-blocked">外部图片未自动加载（{escape_html(host)}）</span>'
        if scheme or parts.netloc:  # data:/javascript:/协议相对 //host
            return '<span class="md-img-blocked">图片地址被拒绝（不支持的协议）</span>'
        return _local_image_html(alt, url, ctx, title or None)
    if scheme not in ("http", "https"):
        # R03-T19：页内锚（#rd-… 同页跳转）放行——无协议无 netloc，无外发
        # 面；锚字符集白名单（id 生成侧=doc_id/ULID 同集）
        if url.startswith("#") and _ANCHOR_RE.fullmatch(url[1:]):
            return (
                f'<a href="{escape_html(url)}" class="anchor-jump">'
                f"{_inline_html(m.group('text'), ctx)}</a>"
            )
        # javascript:/data:/相对链接等：渲染为纯文本，不产 href（如实不猜）
        return _inline_html(m.group("text"), ctx)
    return _active_link(url, _inline_html(m.group("text"), ctx), title or None, ctx)


def _local_image_html(alt: str, path: str, ctx: _RenderCtx, title: str | None = None) -> str:
    """本地图片：经 asset_src 回调改写为登记资产端点；SVG 不内联。

    R14-T03/REV08：``title`` 属性透传（``_LINK_RE`` 已解析 ``"标题"``），
    存量/新抓取里带的可靠图题随 ``<img title>`` 保留。
    """
    endpoint: str | None = None
    if ctx.asset_src is not None:
        try:
            endpoint = ctx.asset_src(path)
        except Exception:  # 回调异常按未登记处理（渲染不因单个资产中断）
            endpoint = None
    if not endpoint:
        state = "本地图片未登记资产端点" if ctx.asset_src is None else "本地图片未登记"
        return (
            f'<span class="md-asset md-img-missing" data-asset-path="{escape_html(path)}">'
            f"{state}：{escape_html(path)}</span>"
        )
    esc_url = escape_html(endpoint)
    if path.lower().endswith(".svg"):
        open_link = (
            f'<a href="{esc_url}" target="_blank" rel="noopener noreferrer">在资料包中打开</a>'
        )
        return f'<span class="md-asset md-svg">SVG 图片不内联（防内嵌脚本）· {open_link}</span>'
    t_attr = f' title="{escape_html(title)}"' if title else ""
    return f'<img src="{esc_url}" alt="{escape_html(alt)}"{t_attr} loading="lazy">'


def _render_inline(raw: str, ctx: _RenderCtx) -> str:
    """行内渲染 + 反斜杠转义还原 + 硬换行哨兵替换。"""
    escapes: dict[str, str] = {}

    def _stash(m: re.Match[str]) -> str:
        key = f"\x00e{len(escapes)}\x00"
        escapes[key] = m.group(1)
        return key

    parts, pos = [], 0
    for code in _unescaped_codespans(raw):
        parts.extend((_ESCAPE_RE.sub(_stash, raw[pos:code.start()]), code.group()))
        pos = code.end()
    parts.append(_ESCAPE_RE.sub(_stash, raw[pos:]))
    text = ''.join(parts)
    html = _inline_html(text, ctx)
    html = html.replace("\x00br\x00", "<br>")
    for key, ch in escapes.items():
        html = html.replace(key, ch)
    return html


# ---------------------------------------------------------------------------
# 块级解析
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^`\s]*)[ \t]*$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+|$)(.*)$")
_HEADING_TRAIL_RE = re.compile(r"[ \t]+#+[ \t]*$")
_HR_RE = re.compile(r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
_QUOTE_RE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_UL_ITEM_RE = re.compile(r"^( {0,3})([-*+])([ \t]+)(.*)$")
_OL_ITEM_RE = re.compile(r"^( {0,3})(\d{1,9})([.)])([ \t]+)(.*)$")
_SETEXT_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_TABLE_CELL_RE = re.compile(r"^:?-+:?$")
#: 硬换行：行尾 ≥2 空格或反斜杠
_HARD_BREAK_RE = re.compile(r"(?:[ \t]{2,}|\\)$")


def _indent_of(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip())


def _is_block_start(line: str) -> bool:
    """段落收集的终止条件（空行/围栏/标题/分隔线/引用/列表项）。"""
    if not line.strip():
        return True
    return bool(
        _FENCE_RE.match(line)
        or _HEADING_RE.match(line)
        or _HR_RE.match(line)
        or _QUOTE_RE.match(line)
        or _UL_ITEM_RE.match(line)
        or _OL_ITEM_RE.match(line)
    )


def _split_table_row(line: str) -> list[str]:
    """GFM 行切分：剥首尾竖线，``\\|`` 视为字面竖线。"""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("|")
            i += 2
        elif s[i] == "|":
            cells.append("".join(cur))
            cur = []
            i += 1
        else:
            cur.append(s[i])
            i += 1
    cells.append("".join(cur))
    return cells


def _table_aligns(delimiter: str) -> list[str] | None:
    """分隔行 → 每列对齐 class（ta-left 省略）；不是合法分隔行 → None。"""
    aligns: list[str] = []
    for cell in _split_table_row(delimiter):
        c = cell.strip()
        if not _TABLE_CELL_RE.match(c):
            return None
        if c.startswith(":") and c.endswith(":"):
            aligns.append("ta-center")
        elif c.endswith(":"):
            aligns.append("ta-right")
        else:
            aligns.append("")
    return aligns


def _heading_html(level: int, text: str, ctx: _RenderCtx) -> str:
    anchor = f"hd-{len(ctx.headings) + 1}"
    ctx.headings.append((level, text.strip(), anchor))
    return f'<h{level} id="{anchor}">{_render_inline(text, ctx)}</h{level}>'


def _blocks_to_html(lines: list[str], ctx: _RenderCtx) -> str:
    """块级 markdown → HTML 片段（递归处理引用与列表项）。"""
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        m = _FENCE_RE.match(line)
        if m:
            char, lang = m.group(1)[0], m.group(2)
            i += 1
            body: list[str] = []
            while i < n:
                close = _FENCE_CLOSE_RE.match(lines[i])
                if close and close.group(1)[0] == char and len(close.group(1)) >= len(m.group(1)):
                    i += 1
                    break
                body.append(lines[i])
                i += 1
            cls = ""
            if lang and re.fullmatch(r"[A-Za-z0-9_+.-]+", lang):
                cls = f' class="language-{lang}"'
            out.append(f"<pre><code{cls}>{escape_html(chr(10).join(body))}</code></pre>")
            continue
        m = _HEADING_RE.match(line)
        if m:
            text = _HEADING_TRAIL_RE.sub("", m.group(2)).strip()
            out.append(_heading_html(len(m.group(1)), text, ctx))
            i += 1
            continue
        if _HR_RE.match(line):
            out.append("<hr>")
            i += 1
            continue
        m = _QUOTE_RE.match(line)
        if m:
            inner = [m.group(1)]
            i += 1
            while i < n:
                q = _QUOTE_RE.match(lines[i])
                if q is not None:
                    inner.append(q.group(1))
                    i += 1
                elif not lines[i].strip():
                    j = i + 1
                    while j < n and not lines[j].strip():
                        j += 1
                    if j < n and _QUOTE_RE.match(lines[j]):
                        inner.append("")
                        i = j
                    else:
                        break
                else:
                    break
            out.append(f"<blockquote>{_blocks_to_html(inner, ctx)}</blockquote>")
            continue
        m = _UL_ITEM_RE.match(line) or _OL_ITEM_RE.match(line)
        if m:
            html, i = _list_html(lines, i, ctx)
            out.append(html)
            continue
        # GFM 表格：当前行含 | 且下一行是合法分隔行
        if "|" in line and i + 1 < n:
            aligns = _table_aligns(lines[i + 1])
            if aligns and "|" in lines[i + 1]:
                headers = _split_table_row(line)
                i += 2
                rows: list[list[str]] = []
                while i < n and "|" in lines[i] and lines[i].strip():
                    rows.append(_split_table_row(lines[i]))
                    i += 1
                head_cells = "".join(
                    _table_cell_html("th", cell, aligns, idx, ctx)
                    for idx, cell in enumerate(headers)
                )
                body_rows = []
                for row in rows:
                    padded = row + [""] * (len(headers) - len(row))
                    body_rows.append(
                        "<tr>"
                        + "".join(
                            _table_cell_html("td", cell, aligns, idx, ctx)
                            for idx, cell in enumerate(padded[: len(headers)])
                        )
                        + "</tr>"
                    )
                out.append(
                    f"<table><thead><tr>{head_cells}</tr></thead>"
                    f"<tbody>{''.join(body_rows)}</tbody></table>"
                )
                continue
        # 段落（含 setext 标题判定：= / - 下划线把整个段落升级为标题，
        # 优先于空白/块起点判定——CommonMark 里 --- 不打断段落）
        para: list[str] = []
        while i < n:
            ln = lines[i]
            if para and _SETEXT_RE.match(ln):
                level = 1 if ln.strip().startswith("=") else 2
                out.append(_heading_html(level, " ".join(p.strip() for p in para), ctx))
                para = []
                i += 1
                break
            if not ln.strip() or _is_block_start(ln):
                break
            if "|" in ln and i + 1 < n:  # GFM 表格可紧跟段落：让位给表格分支
                aligns = _table_aligns(lines[i + 1])
                if aligns and "|" in lines[i + 1]:
                    break
            para.append(ln)
            i += 1
        if para:
            raw = "\n".join(_mark_hard_breaks(p) for p in para)
            out.append(f"<p>{_render_inline(raw, ctx)}</p>")
    return "".join(out)


def _mark_hard_breaks(line: str) -> str:
    """行尾 ≥2 空格或反斜杠 → 哨兵（渲染后替换为 ``<br>``）。"""
    if _HARD_BREAK_RE.search(line):
        return _HARD_BREAK_RE.sub("", line) + "\x00br\x00"
    return line.rstrip()


def _table_cell_html(tag: str, cell: str, aligns: list[str], idx: int, ctx: _RenderCtx) -> str:
    align = aligns[idx] if idx < len(aligns) else ""
    cls = f' class="{align}"' if align else ""
    return f"<{tag}{cls}>{_render_inline(cell.strip(), ctx)}</{tag}>"


def _item_parts(m: re.Match[str], ordered: bool) -> tuple[int, str]:
    """列表项匹配 → (内容列偏移, 首行内容)。

    _UL_ITEM_RE 组：1 缩进 / 2 标记 / 3 空白 / 4 内容；
    _OL_ITEM_RE 组：1 缩进 / 2 序号 / 3 分隔符 / 4 空白 / 5 内容。
    """
    return (m.end(4), m.group(5)) if ordered else (m.end(3), m.group(4))


def _list_html(lines: list[str], i: int, ctx: _RenderCtx) -> tuple[str, int]:
    """一个列表块（含嵌套子列表，递归块解析）→ (html, 下一行号)。"""
    n = len(lines)
    ordered = _OL_ITEM_RE.match(lines[i]) is not None
    item_re = _OL_ITEM_RE if ordered else _UL_ITEM_RE
    indent = _indent_of(lines[i])
    items: list[str] = []
    while i < n:
        line = lines[i]
        m = item_re.match(line) if _indent_of(line) <= indent + 3 else None
        if m is not None and _indent_of(line) == indent:
            content_off, first = _item_parts(m, ordered)
            body = [first]
            i += 1
            while i < n:
                sub = lines[i]
                if not sub.strip():
                    # 空行：向后找下一个非空行——同层新项=收口本项；
                    # 更深内容=空行留在项内继续收集；否则整个列表结束
                    j = i + 1
                    while j < n and not lines[j].strip():
                        j += 1
                    if j >= n:
                        i = j
                        break
                    nxt = lines[j]
                    nm = item_re.match(nxt) if _indent_of(nxt) <= indent + 3 else None
                    if nm is not None and _indent_of(nxt) == indent:
                        i = j
                        break
                    if _indent_of(nxt) >= content_off:
                        body.append("")
                        i = j
                        continue
                    i = j
                    break
                if _is_block_start(sub) and _indent_of(sub) <= indent:
                    break  # 顶层新块（标题/围栏/引用…）终止列表
                if len(sub) >= content_off and not sub[:content_off].strip():
                    body.append(sub[content_off:])  # 项内容延续/嵌套子块
                elif _is_block_start(sub):
                    break  # 缩进不足的块起点不并入本项
                else:
                    body.append(sub.strip())  # 懒延续：段落文本并入本项
                i += 1
            items.append(_blocks_to_html(body, ctx))
            continue
        if not line.strip():
            i += 1
            continue
        break
    tag = "ol" if ordered else "ul"
    return f"<{tag}>" + "".join(f"<li>{item}</li>" for item in items) + f"</{tag}>", i


# ---------------------------------------------------------------------------
# 白名单清洗（最终安全边界）
# ---------------------------------------------------------------------------

#: 允许出现在产物里的标签（渲染层自产 + 原文内联白名单）
_ALLOWED_TAGS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "br",
        "hr",
        "ul",
        "ol",
        "li",
        "blockquote",
        "pre",
        "code",
        "a",
        "img",
        "table",
        "thead",
        "tbody",
        "tr",
        "th",
        "td",
        "strong",
        "em",
        "del",
        "span",
        "b",
        "i",
        "u",
        "sub",
        "sup",
    }
)
#: 连内容一起整体丢弃的标签（脚本/样式/嵌入容器/SVG 载体）。
#: ``embed`` 是 void 元素（无闭标签），放这里会永久卡住丢弃模式，归入
#: 「未知标签剥壳」路径即可（标签本身也被剥）。
_DROP_WITH_CONTENT = frozenset(
    {
        "script",
        "style",
        "iframe",
        "object",
        "noscript",
        "template",
        "svg",
        "math",
        "title",
        "textarea",
    }
)
#: 每标签允许的属性（其余含 on*/style 全剥）
_ALLOWED_ATTRS: dict[str, frozenset[str]] = {
    "a": frozenset({"href", "title", "rel", "target"}),
    "img": frozenset({"src", "alt", "title", "loading"}),
    "code": frozenset({"class"}),
    "span": frozenset({"class", "data-asset-path"}),
    "th": frozenset({"class"}),
    "td": frozenset({"class"}),
    "h1": frozenset({"id"}),
    "h2": frozenset({"id"}),
    "h3": frozenset({"id"}),
    "h4": frozenset({"id"}),
    "h5": frozenset({"id"}),
    "h6": frozenset({"id"}),
}
_VOID_TAGS = frozenset({"br", "hr", "img"})
_ATTR_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")


def _ok_href(url: str) -> bool:
    """链接 href 白名单：http(s)，或站内资产端点前缀（SVG「打开」链接用）。

    相对路径仅放行 ``/api/assets/`` 前缀——那是本模块自产的内站导航，
    不是原文链接；原文里的相对链接在渲染层就已是纯文本，到不了这里。
    R03-T19：另放行**页内锚** ``#<白名单 id>``（渲染层 anchor-jump 自产
    的同页跳转；字符集 ULIDI 同族，无外发面）。
    """
    if url.startswith("/api/assets/"):
        return True
    if url.startswith("#") and _ANCHOR_RE.fullmatch(url[1:]):
        return True
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def _ok_src(url: str) -> bool:
    """图片 src 白名单：仅站内相对端点（无 scheme、无 netloc、以 / 开头）。"""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    return (
        parts.scheme == ""
        and parts.netloc == ""
        and url.startswith("/")
        and not url.startswith("//")
    )


class _Sanitizer(HTMLParser):
    """白名单清洗器：未知标签剥壳留文；script/style 连内容丢弃。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._open: list[str] = []
        self._drop_depth = 0

    def result(self) -> str:
        while self._open:
            self._out.append(f"</{self._open.pop()}>")
        return "".join(self._out)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROP_WITH_CONTENT:
            self._drop_depth += 1
            return
        if self._drop_depth or tag not in _ALLOWED_TAGS:
            return
        if tag == "img":
            src = next((v for k, v in attrs if k.lower() == "src" and v), "")
            if not _ok_src(src):
                return  # 远程/协议外 src 的 img 整体不输出（不偷偷加载）
            self._emit(tag, [("src", src), *self._filter_attrs(tag, attrs, skip="src")], void=True)
            return
        self._emit(tag, self._filter_attrs(tag, attrs), void=tag in _VOID_TAGS)
        if tag not in _VOID_TAGS:
            self._open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS and tag in _ALLOWED_TAGS and not self._drop_depth:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROP_WITH_CONTENT:
            if self._drop_depth:
                self._drop_depth -= 1
            return
        if self._drop_depth or tag not in _ALLOWED_TAGS or tag in _VOID_TAGS:
            return
        if tag in self._open:  # 只闭已开的标签，多余闭标签丢弃
            while self._open:
                top = self._open.pop()
                self._out.append(f"</{top}>")
                if top == tag:
                    break

    def handle_data(self, data: str) -> None:
        if not self._drop_depth and data:
            self._out.append(escape_html(data, quote=False))

    def handle_comment(self, data: str) -> None:  # 注释整体丢弃
        return

    def handle_decl(self, decl: str) -> None:
        return

    def handle_pi(self, data: str) -> None:
        return

    def unknown_decl(self, data: str) -> None:
        return

    def _filter_attrs(
        self, tag: str, attrs: list[tuple[str, str | None]], *, skip: str = ""
    ) -> list[tuple[str, str]]:
        kept: list[tuple[str, str]] = []
        for name, value in attrs:
            name = name.lower()
            if (
                value is None
                or name == skip
                or name.startswith("on")
                or name == "style"
                or not _ATTR_NAME_RE.fullmatch(name)
                or name not in _ALLOWED_ATTRS.get(tag, frozenset())
            ):
                continue
            if name == "href" and not _ok_href(value):
                continue
            kept.append((name, value))
        return kept

    def _emit(self, tag: str, attrs: list[tuple[str, str]], *, void: bool) -> None:
        parts = [f"<{tag}"]
        for name, value in attrs:
            parts.append(f' {name}="{escape_html(value, quote=True)}"')
        parts.append(">")
        self._out.append("".join(parts))


def sanitize_html(html: str) -> str:
    """白名单清洗（最终安全边界，语义见类 docstring；幂等）。"""
    parser = _Sanitizer()
    parser.feed(html)
    parser.close()
    return parser.result()


# ---------------------------------------------------------------------------
# 公开入口
# ---------------------------------------------------------------------------


def render_markdown_safe(md_text: str, *, asset_src: AssetSrc | None = None) -> str:
    """Markdown → 安全 HTML 片段（阅读页正文渲染入口）。

    ``asset_src``：本地图片路径 → 登记资产端点 URL 的回调（主控接线，
    形如 ``lambda p: f"/api/assets/{rid}/{cid}?path={quote(p)}"``）；
    缺省或返回空 → 未登记占位（不产 ``<img>``）。产物保证：不含
    script/事件属性/javascript: 链接，图片 src 只可能是站内相对端点。
    """
    ctx = _RenderCtx(asset_src=asset_src)
    html = _blocks_to_html(md_text.splitlines(), ctx)
    return sanitize_html(html)


def heading_anchors(md_text: str) -> list[tuple[int, str, str]]:
    """文档顶层与嵌套语境的全部标题 → [(级别, 纯文本, html id)]。

    与 :func:`render_markdown_safe` 同一解析路径产出，id 与渲染输出的
    ``<hN id="hd-…">`` 严格一致（目录跳转用）；围栏代码块里的伪标题
    不会被误收。
    """
    ctx = _RenderCtx()
    _blocks_to_html(md_text.splitlines(), ctx)
    return list(ctx.headings)
