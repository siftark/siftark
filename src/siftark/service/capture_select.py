"""capture 统一选择器与登记路径解析（R02-T05 核心，契约 §1.3/§1.4）。

R01-3 根因：SSR 详情从 artifacts 倒序列表取 ``rows[-1]``（捕获时间最旧的
capture 的同 kind 最晚 artifact），摘要另取全局最新——同一页面混两个版本。
R01-4 根因：旧 backfill 的 source_text 路径相对库根，webui 统一按
objects/<rid>/ 拼绝对路径，旧文章正文读不到。

本模块给所有读取端（SSR/JSON/摘要/字幕/覆盖度）唯一的选择器与路径解析：

- 三层判定（高层优先，同层取 captured_at 最新）：
  1. documents 有 ≥1 个非个人记录的有效 span（text 含非空白）——span 唯一真相，
     不回读 artifact；
  2. 有可解析（§1.4 通过）且盘上存在的 source_text/transcript_readable
     artifact；
  3. 仅元数据（body_available=False）。
- 显式 capture_id 必须属于该资源，否则 :class:`UnknownCapture`。
- 路径双语义（drill/verify.py 先例）：path 以 ``captures/`` 开头 → 相对
  ``objects/<rid>/``；否则相对库根。resolve 后必须仍在库根内；拒绝
  ``..`` 穿越与符号链接越界；绝对路径拒绝。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from siftark.contracts.enums import NON_SOURCE_ORIGINS

__all__ = [
    "SelectedCapture",
    "UnknownCapture",
    "latest_capture_id",
    "resolve_artifact_path",
    "select_capture",
    "select_captures",
]


class UnknownCapture(Exception):
    """capture 不存在，或不属于目标资源。"""


@dataclass(frozen=True, slots=True)
class SelectedCapture:
    """一次选择的结果。

    tier：1=documents span；2=盘上 artifact；3=仅元数据。
    body_available：tier 1/2 为 True。
    """

    capture_id: str
    resource_id: str
    tier: int
    body_available: bool


#: 有效 span 判定 SQL（四种空白全剥后非空才算；SQLite TRIM 只剥空格）
_READABLE_SQL = """
SELECT DISTINCT capture_id FROM documents
WHERE capture_id IN (SELECT value FROM json_each(:versions))
AND coalesce(origin,'') NOT IN (SELECT value FROM json_each(:excluded))
AND (
  REPLACE(REPLACE(REPLACE(REPLACE(text, ' ', ''), CHAR(10), ''),
  CHAR(13), ''), CHAR(9), '') <> ''
)
LIMIT :count
"""

#: 候选正文 artifact kind（与 webui 现行口径一致：source_text 优先）
_BODY_ARTIFACT_SQL = """
SELECT a.path FROM artifacts a
WHERE a.capture_id = ?
  AND a.kind IN ('source_text', 'transcript_readable')
ORDER BY CASE a.kind WHEN 'source_text' THEN 0 ELSE 1 END, a.created_at, a.artifact_id
"""

#: 资源的 capture 候选（倒序=最新在前；adapter/coverage_mode/access_state 供视频分层）
_CAPTURES_SQL = """
SELECT c.capture_id, c.resource_id, c.adapter, c.coverage_mode, c.access_state,
       r.content_type, r.platform
FROM captures c
JOIN resources r ON r.resource_id = c.resource_id
WHERE c.resource_id IN (SELECT value FROM json_each(?))
ORDER BY c.captured_at DESC, c.capture_id DESC
"""

#: 显式归属校验
_BELONGS_SQL = """
SELECT c.capture_id, c.resource_id, c.adapter, c.coverage_mode, c.access_state,
       r.content_type, r.platform
FROM captures c
JOIN resources r ON r.resource_id = c.resource_id
WHERE c.capture_id = ? AND c.resource_id = ?
"""

_LEGACY_BROWSER_ADAPTERS = frozenset({"browser_page", "browser_clip", "social_bookmark"})
_TRANSCRIPT_ARTIFACT_SQL = """
SELECT a.kind, a.path FROM artifacts a
WHERE a.capture_id = ?
  AND a.kind IN ('transcript_readable', 'transcript_raw', 'subtitle_raw')
ORDER BY CASE a.kind
    WHEN 'transcript_readable' THEN 0
    WHEN 'transcript_raw' THEN 1
    ELSE 2 END, a.created_at, a.artifact_id
"""


def latest_capture_id(conn: sqlite3.Connection, resource_id: str) -> str | None:
    """按抓取时间选最新版本，同一时间取较大的 ID。每次调用读取当前事务可见的数据。"""
    row = conn.execute(
        "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1",  # noqa: E501
        (resource_id,),
    ).fetchone()
    return row[0] if row is not None else None


def resolve_artifact_path(library_root: Path, resource_id: str, rel_path: str) -> Path:
    """登记路径 → 库内绝对路径（双语义 + 越界/符号链接防护）。

    返回 resolve 后的绝对路径（不要求文件存在——存在性由调用方语境决定，
    选择器 tier2 会另行探测）。分支基线：``captures/`` 开头 → 必须落在
    ``objects/<rid>/`` 内；其余 → 必须落在库根内。
    """
    root = Path(library_root).resolve()
    if not rel_path or rel_path.startswith("/"):
        raise ValueError(f"非法登记路径（空或绝对路径）: {rel_path!r}")
    rel = Path(rel_path)
    if rel_path.startswith("captures/"):
        allowed = root / "objects" / resource_id
        base = allowed / rel
    else:
        allowed = root
        base = root / rel
    resolved = base.resolve()
    if resolved != allowed and allowed not in resolved.parents:
        raise ValueError(f"登记路径越界（穿越或符号链接逃出许可目录）: {rel_path!r}")
    return resolved


def _video_platform_ids() -> frozenset[str]:
    from siftark.plugins import iter_platform_plugins

    return frozenset({"youtube"}) | frozenset(
        p.id for p in iter_platform_plugins() if p.is_video
    )


def _is_video_row(row: sqlite3.Row, video_platforms: frozenset[str]) -> bool:
    ctype = row["content_type"] if "content_type" in row.keys() else None  # noqa: SIM118
    platform = row["platform"] if "platform" in row.keys() else None  # noqa: SIM118
    if ctype == "video":
        return True
    return ctype in (None, "", "unknown") and platform in video_platforms


def _has_verified_artifact(
    conn: sqlite3.Connection, library_root: Path, rid: str, cid: str, sql: str
) -> bool:
    for artifact in conn.execute(sql, (cid,)):
        try:
            path = resolve_artifact_path(library_root, rid, artifact["path"])
        except ValueError:
            continue
        if path.is_file():
            return True
    return False


_TRANSCRIPT_SPAN_SQL = """
SELECT DISTINCT capture_id FROM documents
WHERE capture_id IN (SELECT value FROM json_each(:versions))
AND origin IN ('manual_subtitle', 'ai_subtitle', 'asr')
AND (
  REPLACE(REPLACE(REPLACE(REPLACE(text, ' ', ''), CHAR(10), ''),
  CHAR(13), ''), CHAR(9), '') <> ''
)
LIMIT :count
"""


def _choose(
    conn: sqlite3.Connection, rows: list[sqlite3.Row], library_root: Path
) -> dict[str, SelectedCapture]:
    if not rows:
        return {}
    # Evaluate body presence once per page. No persistent cache or schema changes.
    versions_json = json.dumps([r["capture_id"] for r in rows])
    spans = {
        row["capture_id"]
        for row in conn.execute(
            _READABLE_SQL,
            {
                "versions": versions_json,
                "excluded": json.dumps(sorted(NON_SOURCE_ORIGINS)),
                "count": len(rows),
            },
        )
    }
    video_platforms = _video_platform_ids()
    has_video_rows = any(_is_video_row(r, video_platforms) for r in rows)
    tx_spans: set[str] = (
        {
            row["capture_id"]
            for row in conn.execute(
                _TRANSCRIPT_SPAN_SQL,
                {"versions": versions_json, "count": len(rows)},
            )
        }
        if has_video_rows
        else set()
    )
    selected: dict[str, SelectedCapture] = {}
    selected_rank: dict[str, int] = {}

    for row in rows:  # Newest first within each rank.
        rid, cid = row["resource_id"], row["capture_id"]
        keys = row.keys()
        adapter = str(row["adapter"] or "") if "adapter" in keys else ""
        coverage_mode = str(row["coverage_mode"] or "") if "coverage_mode" in keys else ""
        access_state = str(row["access_state"] or "") if "access_state" in keys else ""
        if _is_video_row(row, video_platforms):
            is_legacy = (
                adapter in _LEGACY_BROWSER_ADAPTERS
                or adapter.endswith("_bookmark")
                or (coverage_mode == "metadata_only" and access_state == "client_required")
            )
            # S3: Real subtitle/ASR transcript evidence always outranks metadata_only
            # regardless of adapter. Rank:
            # 1=standard video + spans OR verified subtitle/ASR transcript spans,
            # 2=verified transcript artifact,
            # 3=standard video metadata_only (incl. cover-only),
            # 4=legacy browser text/selection (non-transcript),
            # 5=legacy browser / social bookmark link stub.
            best_rank = selected_rank.get(rid, 99)
            if best_rank == 1:
                continue
            if cid in tx_spans:
                rank, sel = 1, SelectedCapture(cid, rid, 1, True)
            elif not is_legacy:
                if cid in spans:
                    rank, sel = 1, SelectedCapture(cid, rid, 1, True)
                elif best_rank > 2 and _has_verified_artifact(
                    conn, library_root, rid, cid, _TRANSCRIPT_ARTIFACT_SQL
                ):
                    rank, sel = 2, SelectedCapture(cid, rid, 2, True)
                elif best_rank > 3:
                    rank, sel = 3, SelectedCapture(cid, rid, 3, False)
                else:
                    continue
            else:
                if best_rank > 2 and _has_verified_artifact(
                    conn, library_root, rid, cid, _TRANSCRIPT_ARTIFACT_SQL
                ):
                    rank, sel = 2, SelectedCapture(cid, rid, 2, True)
                elif best_rank <= 4:
                    continue
                elif cid in spans:
                    rank, sel = 4, SelectedCapture(cid, rid, 1, True)
                elif _has_verified_artifact(conn, library_root, rid, cid, _BODY_ARTIFACT_SQL):
                    rank, sel = 4, SelectedCapture(cid, rid, 2, True)
                else:
                    rank, sel = 5, SelectedCapture(cid, rid, 3, False)
            if rank < best_rank:
                selected[rid] = sel
                selected_rank[rid] = rank
            continue

        best = selected.get(rid)
        if best and best.tier == 1:
            continue
        if cid in spans:
            selected[rid] = SelectedCapture(cid, rid, 1, True)
            continue
        if best and best.tier == 2:
            continue
        if _has_verified_artifact(conn, library_root, rid, cid, _BODY_ARTIFACT_SQL):
            selected[rid] = SelectedCapture(cid, rid, 2, True)
        elif not best:
            selected[rid] = SelectedCapture(cid, rid, 3, False)
    return selected


def select_captures(
    conn: sqlite3.Connection, resource_ids: Sequence[str], *, library_root: Path
) -> dict[str, SelectedCapture]:
    """Return only resources having a capture, with the same tiers as an explicit read."""
    rows = conn.execute(_CAPTURES_SQL, (json.dumps(list(resource_ids)),)).fetchall()
    return _choose(conn, rows, library_root)


def select_capture(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str | None = None,
    *,
    library_root: Path,
) -> SelectedCapture:
    """选展示 capture（契约 §1.3）。library_root 必传（tier2 文件探测用）。"""
    if capture_id is not None:
        rows = conn.execute(_BELONGS_SQL, (capture_id, resource_id)).fetchall()
        if not rows:
            raise UnknownCapture(f"capture {capture_id} 不属于资源 {resource_id} 或不存在")
        return _choose(conn, rows, library_root)[resource_id]
    selected = select_captures(conn, [resource_id], library_root=library_root)
    if resource_id not in selected:
        raise UnknownCapture(f"资源 {resource_id} 无 capture")
    return selected[resource_id]
