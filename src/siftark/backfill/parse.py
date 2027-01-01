"""既有 web-clips 文章解析（任务卡 P1-T8）。

真实格式情报（2026-10-04 全量实测，库极年轻 n=1，本解析器必须宽容）：
第 1 行 H1 标题；无 YAML frontmatter；元数据是紧跟的 ``- **键**: 值``
无序列表（键序可变、字段可选）；元数据 H2 结构节（归档时状态/要点摘录/
关键段落原文/全文归档，顺序可变、可有可无）只出现在 ``## 全文归档`` 节内
首条 ``---`` 分隔线之前——全文正文内嵌原文自己的 H1/H2 与代码块内 ``#``
注释，解析时跳过 code fence，绝不把正文标题当结构节。文件结尾无哨兵行，
EOF 即结束；文件名 ``YYYY-MM-DD-slug.md``（由调用方持有，本模块不校验）。

纯字符串函数：不读文件系统、不打日志、零网络；失败以 ParseFailure
脱敏类别返回（铁律 6：不把失败包装成成功，也不把原文内容泄进错误对象）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "ArticleMeta",
    "ParseFailure",
    "STRUCTURAL_SECTIONS",
    "parse_article",
]

#: 元数据 H2 结构节白名单。「归档时状态」是模板外合法附加节，同样终止
#: 元数据区。匹配只认这个白名单——正文里原文自己的 H1/H2 不撞名、且只
#: 出现在全文归档首条 ``---`` 之后（逐字收进正文，不再当结构节解释）。
STRUCTURAL_SECTIONS: frozenset[str] = frozenset(
    {"归档时状态", "要点摘录", "关键段落原文", "全文归档"}
)

_H1_RE = re.compile(r"^#\s+(.+?)\s*$")
_H2_RE = re.compile(r"^##\s+(.+?)\s*$")
_META_LINE_RE = re.compile(r"^- \*\*(.+?)\*\*\s*[:：]\s*(.*)$")
_IMAGE_PATH_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_LIST_ITEM_RE = re.compile(r"^(?:[-*+]\s+|\d{1,3}[.、)]\s+)(.*)$")


@dataclass(frozen=True)
class ParseFailure:
    """单篇解析失败（脱敏类别；绝不携带 URL/正文等载荷）。

    reason 取值：``no_url``（无 URL，无法定身份）、``empty``（空文件）、
    ``unparseable``（首行非 H1 等，登记器另用于非 UTF-8 / URL 解析不出
    身份的情形）。
    """

    filename: str
    reason: str


@dataclass(frozen=True)
class ArticleMeta:
    """从一篇文章提取的结构化元数据（除 title/full_text/paragraphs 外全部宽容可缺）。"""

    title: str
    url: str | None
    tags: tuple[str, ...]
    author: str | None
    published_raw: str | None
    archived_date: str | None
    snapshot_path: str | None
    summary_bullets: tuple[str, ...]
    full_text: str
    paragraphs: tuple[str, ...]


def _is_fence_line(line: str) -> bool:
    """code fence 开关行（``` 或 ~~~ 开头，容许行首空白）。"""
    stripped = line.lstrip()
    return stripped.startswith("```") or stripped.startswith("~~~")


def _tags_from(raw: str) -> tuple[str, ...]:
    """``#post #教程 #登录墙`` → ("post", "教程", "登录墙")。

    首标签是规范类型词表值、其余自由标签——词表校验属登记器/上层职责，
    本模块只做无破坏切分。
    """
    tags: list[str] = []
    for token in raw.split():
        tag = token.lstrip("#")
        if tag:
            tags.append(tag)
    return tuple(tags)


def _snapshot_from(raw: str) -> str | None:
    """从 ``![快照](../assets/<slug>/….webp)`` 提取括号内路径；裸路径原样返回。"""
    if not raw:
        return None
    matched = _IMAGE_PATH_RE.search(raw)
    return matched.group(1) if matched else raw


def _split_paragraphs(full_text: str) -> tuple[str, ...]:
    """full_text 按空行分段；code fence（含内容与开关行）整段剔除后逐段。"""
    paragraphs: list[str] = []
    current: list[str] = []
    in_fence = False
    for line in full_text.splitlines():
        if _is_fence_line(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.strip():
            current.append(line)
        elif current:
            paragraphs.append("\n".join(current).strip())
            current = []
    if current:
        paragraphs.append("\n".join(current).strip())
    return tuple(paragraphs)


def parse_article(text: str, filename: str) -> ArticleMeta | ParseFailure:
    """解析一篇文章文本 → ArticleMeta；无法解析/无 URL → ParseFailure。

    宽容口径（n=1 风险）：字段可选、键序不敏感、缺字段不报错、结构节
    顺序可变且可整节省略；发布日期保留原始串（含括号注记，日期语义由
    登记器另行提取）；全文归档节缺 ``---`` 分隔线时整节内容视为正文
    （说明段无法剥离——宁多存不丢正文）。
    """
    text = text.removeprefix("\ufeff")
    lines = text.splitlines()

    first = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first is None:
        return ParseFailure(filename, "empty")
    h1 = _H1_RE.match(lines[first])
    if h1 is None:
        return ParseFailure(filename, "unparseable")
    title = h1.group(1).strip()

    meta: dict[str, str] = {}
    summary_items: list[str] = []
    summary_plain: list[str] = []  # 无任何列表标记时的宽容回退
    section: str | None = None  # None = 元数据区（H1 后到第一个结构 H2 前）
    in_fence = False
    archive_entered = False
    separator_seen = False
    body: list[str] = []

    for line in lines[first + 1 :]:
        if separator_seen:
            # 全文正文：逐字保留（含 code fence 与原文自己的 H1/H2），
            # 不再当结构解释——结构节匹配天然止于首条 --- 分隔线。
            body.append(line)
            continue
        if _is_fence_line(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue  # fence 内的 # / ## / --- 一律不是结构
        h2 = _H2_RE.match(line)
        if h2 is not None and h2.group(1) in STRUCTURAL_SECTIONS:
            section = h2.group(1)
            archive_entered = section == "全文归档"
            continue
        if archive_entered and line.strip() == "---":
            # 全文归档首条分隔线：其前的节首说明段整体丢弃
            separator_seen = True
            body.clear()
            continue
        if section is None:
            matched = _META_LINE_RE.match(line)
            if matched is not None:
                meta[matched.group(1).strip()] = matched.group(2).strip()
        elif section == "要点摘录":
            item = _LIST_ITEM_RE.match(line)
            if item is not None:
                summary_items.append(item.group(1).strip())
            elif line.strip():
                summary_plain.append(line.strip())
        elif section == "全文归档":
            # 容错：到 EOF 都没有 --- 分隔线 → 整节内容视为正文（保留空行
            # 以维持分段；一旦后文出现分隔线，上面的 body.clear() 会剥离
            # 这段说明段）。
            body.append(line)

    url = meta.get("URL", "").strip() or None
    if url is None:
        # 缺 URL 的文章无法定身份 → 脱敏 failure，不中断整批（登记器处理）
        return ParseFailure(filename, "no_url")

    full_text = "\n".join(body).strip()
    summary = tuple(summary_items) if summary_items else tuple(summary_plain)
    return ArticleMeta(
        title=title,
        url=url,
        tags=_tags_from(meta.get("类型", "")),
        author=meta.get("作者") or None,
        published_raw=meta.get("发布日期") or None,
        archived_date=meta.get("归档日期") or None,
        snapshot_path=_snapshot_from(meta.get("快照", "")),
        summary_bullets=summary,
        full_text=full_text,
        paragraphs=_split_paragraphs(full_text),
    )
