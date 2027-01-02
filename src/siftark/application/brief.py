"""Bounded, read-only excerpts of existing summaries; never rewrites source assets."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Brief:
    overview: str
    points: tuple[str, ...]


_LOW_VALUE = re.compile(r"开场问候|开场白|感谢观看|点赞|订阅|下期再见|购买建议|购买.*Pro|推广|赞助")
_CODE_LEAD = re.compile(r"^(?:def\s+\w+\(|class\s+\w+[:(]|(?:const|let|var|return)\s|function\s)")
_POSITION = re.compile(
    r"\[\[(?:(\d+):)?(\d{1,3}):(\d{2})\]\]|\[(?:第)?\s*(\d+)\s*段\]|[（(]段落\s*(\d+)[）)]"
)


def excerpt(text: str, limit: int = 180) -> str:
    clean = re.sub(r"\[来源\s*\d+\](?:\([^)]*\))?", "", text)
    clean = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", clean)
    clean = re.sub(r"\*\*|`|\[\[(?:\d+:)?\d+:\d+\]\]", "", clean).strip()
    if len(clean) <= limit:
        return clean
    end = max(clean.rfind(s, limit // 2, limit) for s in ("。", "；", "，", " "))
    return clean[: end + 1 if end >= 0 else limit].rstrip() + "…"


def summary_brief(text: str | None) -> Brief:
    """Extract overview and up to five substantive key points, in source order.

    Selection is explicitly an excerpt, not a new AI judgement or a replacement
    for the full summary. Quoted evidence and coverage/log sections stay folded.
    """
    if not text:
        return Brief("", ())
    section = ""
    overview: list[str] = []
    candidates: list[tuple[int, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            section = s.lstrip("# ")
            continue
        if not s or s.startswith(">"):
            continue
        bullet = re.match(r"^[-*]\s+(.+)", s)
        if bullet and ("要点" in section or "核心" in section or not section):
            p = bullet[1]
            if not _LOW_VALUE.search(p) and not _CODE_LEAD.match(p):
                candidates.append((len(candidates), p))
        elif "一句话" in section or "概述" in section or section == "摘要":
            overview.append(s)
    if not overview:
        for line in text.splitlines():
            s = line.strip()
            if s and not s.startswith(("#", "-", "*", ">", "|")):
                overview.append(s)
                break
    # Prefer concrete methods, decisions and observations over introductory
    # material. Keep original order among selected excerpts.
    useful = re.compile(r"方法|流程|建议|步骤|可以|需要|避免|区别|设计|改进|优化|原因|适合|通过")
    ranked = sorted(candidates, key=lambda p: (-len(useful.findall(p[1])), p[0]))[:5]
    points = tuple(p for _, p in sorted(ranked))
    return Brief(excerpt(" ".join(overview)), points)


def point_position(text: str) -> tuple[int | None, int | None]:
    m = _POSITION.search(text)
    if not m:
        return None, None
    if m[4] or m[5]:
        return None, int(m[4] or m[5])
    hours = int(m[1] or 0)
    return (hours * 3600 + int(m[2]) * 60 + int(m[3])) * 1000, None


def point_doc_id(text: str) -> str | None:
    """New Agent summaries carry an exact source anchor, independent of numbering."""
    match = re.search(r"\]\(#rd-([A-Za-z0-9_-]{1,128})\)", text)
    return match[1] if match else None


def linkify_summary_positions(
    md: str,
    *,
    ord_map: dict[int | None, str],
    timed_blocks: list[tuple[int, str]],
) -> str:
    """摘要位置标记 → 块锚点链接（R03-T19：要点→出处可跳）。

    形态（render_summary 程序生成）：``（段落 N）``（ord→doc_id 直查）与
    ``[[mm:ss]]``/``[[h:mm:ss]]``（就近时间块）；映射不到的位置原样保留
    （不编造锚点）。锚点形如 ``#rd-<doc_id>``（阅读页块锚）。
    """
    ord_pat = re.compile(r"（段落 (\d+)）")
    time_pat = re.compile(r"\[\[(?:(\d+):)?(\d{1,3}):(\d{2})\]\]")

    def _ord_link(m: re.Match[str]) -> str:
        doc = ord_map.get(int(m.group(1)))
        return f"（[段落 {m.group(1)}](#rd-{doc})）" if doc else m.group(0)

    def _time_link(m: re.Match[str]) -> str:
        h = int(m.group(1) or 0)
        t_ms = (h * 3600 + int(m.group(2)) * 60 + int(m.group(3))) * 1000
        best: tuple[int, str] | None = None
        for start, doc in timed_blocks:
            if best is None or abs(start - t_ms) < abs(best[0] - t_ms):
                best = (start, doc)
        if best is None:
            return m.group(0)
        label = m.group(0)[2:-2]
        return f"[[{label}]](#rd-{best[1]})"

    return time_pat.sub(_time_link, ord_pat.sub(_ord_link, md))
