"""sites.md 解析与幂等回填登记（R02-T14）。

真实格式情报（2026-10-06 依据 ``<library_root>/sites.md`` 实测，187 行）：

- 文件头 ``# 收藏的网站`` + 排序说明行，条目以 ``---`` 分隔；
- 每条：``## 标题`` → ``- **URL**: …`` → ``- **类型**: #tag / 描述`` →
  ``- **收藏日期**: YYYY-MM-DD`` → ``- **标签**: #a #b``（字段顺序可变、
  可缺）→ ``**简介**：段落文本（可多段）`` → ``**页面特征**…`` →
  ``**快照**：![alt](assets/<slug>/xxx.webp)``。

纪律（任务卡字面）：

- **只读 sites.md 与快照文件**（快照 bytes/sha256 现算，不复制不移动，
  既有 markdown 文件、路径与人工分类原样保留）；
- **幂等**：同一规范身份（platform+native_id+part_id）已有资源 → 复用
  报告 reused，不建第二行（二次回填零重复）；
- 失败如实进 :class:`SiteFailure`（脱敏类别 + 条目标题），绝不包装成功；
- 网站入口不抓取站点/作者列表，不要求摘要与全文（capture 一律
  ``metadata_only``；简介进 documents 供检索与阅读视图）。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from siftark.file_hash import sha256_and_size
from siftark.identity import IdentityError
from siftark.identity import parse as parse_url_identity
from siftark.jobs import new_ulid

__all__ = [
    "ADAPTER",
    "ADAPTER_REVISION",
    "CONTENT_TYPE",
    "COVERAGE_MODE",
    "ParsedSite",
    "SiteBackfillReport",
    "SiteFailure",
    "backfill_sites_report",
    "parse_sites_md",
]

ADAPTER = "backfill-sites"
ADAPTER_REVISION = "r02-t14"
CONTENT_TYPE = "site"
COVERAGE_MODE = "metadata_only"

_H2_RE = re.compile(r"^##\s+(.+?)\s*$")
_META_LINE_RE = re.compile(r"^- \*\*(.+?)\*\*\s*[:：]\s*(.*)$")
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_TAG_RE = re.compile(r"#([^\s#]+)")
_SNAPSHOT_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_PARA_FIELD_RE = re.compile(r"^\*\*.+?\*\*[^\n:：]*[:：]", re.MULTILINE)


@dataclass(frozen=True)
class ParsedSite:
    """sites.md 一条网站收藏的解析结果（纯字符串，不读文件系统）。"""

    title: str
    url: str
    tags: tuple[str, ...]
    collected_at: str | None  # YYYY-MM-DD 或 None（缺/坏日期）
    category: str | None  # 「类型」行原始值（如 "#repo / GitHub 开源…"）
    description: str  # 简介全文（多段保留换行；无简介 = ""）
    snapshot_path: str | None  # 快照相对路径（sites.md 内原样；无 = None）


@dataclass(frozen=True)
class SiteFailure:
    """一条无法回填的条目：标题 + 具体未解析原因（脱敏）。"""

    title: str
    reason: str


@dataclass(frozen=True)
class SiteRegistered:
    """一条成功登记：sites.md 标题 + 新建主键 + 是否复用既有资源。"""

    title: str
    resource_id: str
    capture_id: str | None  # reused=True 时为 None（不建第二 capture）
    reused: bool


@dataclass(frozen=True)
class SiteBackfillReport:
    created: tuple[SiteRegistered, ...]
    reused: tuple[SiteRegistered, ...]
    failures: tuple[SiteFailure, ...]

    @property
    def total(self) -> int:
        return len(self.created) + len(self.reused) + len(self.failures)


def _split_entries(text: str) -> list[str]:
    """按 ``## `` 条目头切块（文件头与 ``---`` 分隔线自然留在块外/块尾）。"""
    blocks: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if _H2_RE.match(line):
            if current:
                blocks.append("\n".join(current))
            current = [line]
        elif current:
            current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def _description_of(entry: str) -> str:
    """``**简介**：`` 之后到下一个 ``**字段**：`` 之前的全部段落。"""
    match = re.search(r"\*\*简介\*\*\s*[:：]\s*", entry)
    if match is None:
        return ""
    rest = entry[match.end() :]
    next_field = _PARA_FIELD_RE.search(rest)
    if next_field is not None:
        rest = rest[: next_field.start()]
    return rest.strip()


def parse_sites_md(text: str) -> tuple[tuple[ParsedSite, ...], tuple[SiteFailure, ...]]:
    """解析 sites.md 全文 → (成功条目, 失败条目)。

    失败原因逐条具体：无 URL / URL 非法（identity 解析在登记期做，这里
    只做「有没有」与基础形状；身份错误登记期如实报）。
    """
    sites: list[ParsedSite] = []
    failures: list[SiteFailure] = []
    for block in _split_entries(text):
        title = ""
        url = ""
        tags: list[str] = []
        collected: str | None = None
        category: str | None = None
        for line in block.splitlines():
            h2 = _H2_RE.match(line)
            meta = _META_LINE_RE.match(line)
            if h2 is not None:
                title = h2.group(1).strip()
            elif meta is not None:
                key = meta.group(1).strip()
                value = meta.group(2).strip()
                if key == "URL":
                    url = value
                elif key == "标签":
                    tags = [t for t in _TAG_RE.findall(value)]
                elif key == "收藏日期":
                    date_match = _DATE_RE.search(value)
                    collected = date_match.group(1) if date_match else None
                elif key == "类型":
                    category = value or None
        if not title:
            failures.append(SiteFailure(title=title or "（无标题条目）", reason="条目缺 H2 标题"))
            continue
        if not url:
            failures.append(SiteFailure(title=title, reason="条目缺 **URL** 字段，无处登记"))
            continue
        snap = _SNAPSHOT_RE.search(block)
        sites.append(
            ParsedSite(
                title=title,
                url=url,
                tags=tuple(dict.fromkeys(tags)),  # 去重保序
                collected_at=collected,
                category=category,
                description=_description_of(block),
                snapshot_path=snap.group(1) if snap else None,
            )
        )
    return tuple(sites), tuple(failures)


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _existing_resource(
    conn: sqlite3.Connection, platform: str, native_id: str, part_id: str | None
) -> str | None:
    row = conn.execute(
        "SELECT resource_id FROM resources WHERE platform=? AND native_id=? AND part_id IS ?",
        (platform, native_id, part_id),
    ).fetchone()
    return str(row["resource_id"]) if row is not None else None


def _insert_site(
    conn: sqlite3.Connection,
    site: ParsedSite,
    *,
    library_root: Path,
) -> SiteRegistered:
    """单事务登记一条：resources + captures + artifacts(快照可选) +
    documents(简介) + user_notes(标签/简介备注)。

    身份已解析；任何异常整体回滚本条向上抛（调用方按篇捕获进 failures）。
    """
    platform, native_id, part_id = parse_url_identity(site.url).identity.dedup_key()
    resource_id = new_ulid()
    capture_id = new_ulid()
    captured_at = site.collected_at or _utc_now_iso()
    if conn.in_transaction:
        msg = "连接已有未决事务；先 COMMIT/ROLLBACK 再执行 sites 回填"
        raise RuntimeError(msg)
    conn.execute("BEGIN")
    try:
        conn.execute(
            "INSERT INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title, author) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (resource_id, platform, native_id, part_id, CONTENT_TYPE, site.title),
        )
        conn.execute(
            "INSERT INTO captures "
            "(capture_id, resource_id, submitted_url, resolved_page_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, published_at, dir) "
            "VALUES (?, ?, ?, NULL, ?, 'public', ?, ?, ?, 1, '[]', NULL, 'sites.md')",
            (
                capture_id,
                resource_id,
                site.url,
                captured_at,
                ADAPTER,
                ADAPTER_REVISION,
                COVERAGE_MODE,
            ),
        )
        snapshot_file: Path | None = None
        if site.snapshot_path:
            rel = PurePosixPath(site.snapshot_path)
            if not rel.is_absolute() and ".." not in rel.parts:
                candidate = library_root / rel
                snapshot_file = candidate if candidate.is_file() else None
        if snapshot_file is not None:
            digest, size = sha256_and_size(snapshot_file)
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, "
                "bytes, sha256) VALUES (?, ?, 'screenshot', ?, 'image/webp', ?, ?)",
                (new_ulid(), capture_id, site.snapshot_path, size, digest),
            )
        if site.description:
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, 0, NULL, NULL, ?)",
                (new_ulid(), capture_id, site.description),
            )
        for tag in site.tags:
            conn.execute(
                "INSERT INTO user_notes (note_id, resource_id, kind, body) "
                "VALUES (?, ?, 'tag', ?)",
                (new_ulid(), resource_id, tag),
            )
        if site.category:
            conn.execute(
                "INSERT INTO user_notes (note_id, resource_id, kind, body) "
                "VALUES (?, ?, 'note', ?)",
                (new_ulid(), resource_id, f"分类：{site.category}"),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return SiteRegistered(
        title=site.title, resource_id=resource_id, capture_id=capture_id, reused=False
    )


def backfill_sites_report(
    conn: sqlite3.Connection,
    sites_md_text: str,
    *,
    library_root: Path,
    apply: bool = True,
) -> SiteBackfillReport:
    """解析 + 幂等登记 sites.md 全部条目。

    ``apply=False`` = dry-run：只解析 + 身份核对，不写库（created 为
    「将新建」清单，resource_id 占位 "(dry-run)"）。``apply=True`` 逐条
    单事务登记，单条失败只回滚本条（如实进 failures，不停整批）。
    二次执行时既有身份全部落 reused（零重复）。
    """
    sites, parse_failures = parse_sites_md(sites_md_text)
    created: list[SiteRegistered] = []
    reused: list[SiteRegistered] = []
    failures: list[SiteFailure] = list(parse_failures)
    for site in sites:
        try:
            platform, native_id, part_id = parse_url_identity(site.url).identity.dedup_key()
        except IdentityError as exc:
            failures.append(SiteFailure(title=site.title, reason=f"URL 无法解析身份: {exc}"))
            continue
        existing = _existing_resource(conn, platform, native_id, part_id)
        if existing is not None:
            reused.append(
                SiteRegistered(title=site.title, resource_id=existing, capture_id=None, reused=True)
            )
            continue
        if not apply:
            created.append(
                SiteRegistered(
                    title=site.title, resource_id="(dry-run)", capture_id=None, reused=False
                )
            )
            continue
        try:
            created.append(_insert_site(conn, site, library_root=library_root))
        except Exception as exc:  # noqa: BLE001 — 单条失败如实入报告，不停整批
            failures.append(SiteFailure(title=site.title, reason=f"登记失败: {exc}"))
    return SiteBackfillReport(
        created=tuple(created), reused=tuple(reused), failures=tuple(failures)
    )
