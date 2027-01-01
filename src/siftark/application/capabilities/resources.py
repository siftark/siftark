"""Resource discovery, deterministic referent resolution, search, and bounded reads."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from siftark.application.capabilities.context import InteractionContext
from siftark.catalog.evidence import SOURCE_TITLE_SQL
from siftark.service.read_api import (
    list_resources as api_list_resources,
)
from siftark.service.read_api import (
    read_documents as api_read_documents,
)
from siftark.service.resource_state import (
    inspect_resource_state,
    is_video_resource,
    sanitize_external_native_id,
    sanitize_resource_state,
    sanitize_text_urls,
)

__all__ = [
    "BV_RE",
    "documents_read",
    "inspect_resource",
    "list_resources",
    "resolve_resource",
    "search_library",
    "sources_read",
]

BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b", re.IGNORECASE)
YOUTUBE_RE = re.compile(r"(?:youtu\.be/|v=)([0-9A-Za-z_-]{11})")
URL_RE = re.compile(r"https?://\S+")


def _candidate_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "resource_id": row["resource_id"],
        "capture_id": row["capture_id"],
        "platform": row["platform"],
        "native_id": sanitize_external_native_id(row["native_id"]),
        "title": sanitize_text_urls(row["safe_title"] or "未命名视频"),
        "author": sanitize_text_urls(row["author"] or ""),
        "captured_at": row["captured_at"],
        "coverage_mode": row["coverage_mode"],
    }


def _in_scope_and_not_removed(
    conn: sqlite3.Connection, ctx: InteractionContext, row: sqlite3.Row
) -> bool:
    rid = row["resource_id"]
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_user_state'"
        ).fetchone()
        and conn.execute(
            "SELECT 1 FROM resource_user_state WHERE resource_id=? AND removed_at IS NOT NULL",
            (rid,),
        ).fetchone()
    ):
        return False
    if ctx.capture_id and row["capture_id"] != ctx.capture_id:
        return False
    return not (
        ctx.topic_id
        and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='topic_members'"
        ).fetchone()
        and not conn.execute(
            "SELECT 1 FROM topic_members WHERE topic_id=? AND resource_id=?",
            (ctx.topic_id, rid),
        ).fetchone()
    )


def _extract_native_ids(text: str) -> list[str]:
    found: list[str] = []
    for m in BV_RE.finditer(text):
        found.append(m.group(1))
    for m in YOUTUBE_RE.finditer(text):
        found.append(m.group(1))
    return list(dict.fromkeys(found))


def _by_capture(conn: sqlite3.Connection, capture_id: str) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT r.resource_id, c.capture_id, r.platform, r.native_id, "
        f"({SOURCE_TITLE_SQL}) AS safe_title, r.author, "
        "c.captured_at, c.coverage_mode, r.content_type "
        "FROM captures c JOIN resources r ON r.resource_id=c.resource_id "
        "WHERE c.capture_id=?",
        (capture_id,),
    ).fetchone()


def _by_resource(
    conn: sqlite3.Connection, resource_id: str, capture_id: str | None = None
) -> sqlite3.Row | None:
    if capture_id:
        row = _by_capture(conn, capture_id)
        if row is not None and row["resource_id"] == resource_id:
            return row
    return conn.execute(
        f"SELECT r.resource_id, c.capture_id, r.platform, r.native_id, "
        f"({SOURCE_TITLE_SQL}) AS safe_title, r.author, "
        "c.captured_at, c.coverage_mode, r.content_type "
        "FROM resources r LEFT JOIN captures c ON c.capture_id=("
        "  SELECT capture_id FROM captures WHERE resource_id=r.resource_id "
        "  ORDER BY captured_at DESC, capture_id DESC LIMIT 1"
        ") WHERE r.resource_id=?",
        (resource_id,),
    ).fetchone()


def _by_native_id(conn: sqlite3.Connection, native_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"SELECT r.resource_id, c.capture_id, r.platform, r.native_id, "
        f"({SOURCE_TITLE_SQL}) AS safe_title, r.author, "
        "c.captured_at, c.coverage_mode, r.content_type "
        "FROM resources r LEFT JOIN captures c ON c.capture_id=("
        "  SELECT capture_id FROM captures WHERE resource_id=r.resource_id "
        "  ORDER BY captured_at DESC, capture_id DESC LIMIT 1"
        ") WHERE lower(r.native_id)=lower(?) "
        "ORDER BY c.captured_at DESC, r.created_at DESC LIMIT 10",
        (native_id,),
    ).fetchall()


def _recent_video_candidates(
    conn: sqlite3.Connection,
    *,
    platform: str | None = None,
    topic_id: str | None = None,
    limit: int = 5,
) -> list[sqlite3.Row]:
    from siftark.service.resource_state import video_platforms

    if platform:
        where = (
            "WHERE r.platform=? AND "
            "(r.content_type='video' OR COALESCE(r.content_type, 'unknown') IN ('', 'unknown'))"
        )
        params: list[object] = [platform]
    else:
        vplats = sorted(video_platforms())
        placeholders = ",".join("?" for _ in vplats)
        where = (
            "WHERE (r.content_type='video' OR "
            "(COALESCE(r.content_type, 'unknown') IN ('', 'unknown') "
            f"AND r.platform IN ({placeholders})))"
        )
        params = list(vplats)
    if (
        topic_id
        and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='topic_members'"
        ).fetchone()
    ):
        where += (
            " AND EXISTS (SELECT 1 FROM topic_members ti "
            "WHERE ti.topic_id=? AND ti.resource_id=r.resource_id)"
        )
        params.append(topic_id)
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_user_state'"
    ).fetchone():
        where += (
            " AND NOT EXISTS (SELECT 1 FROM resource_user_state s "
            "WHERE s.resource_id=r.resource_id AND s.removed_at IS NOT NULL)"
        )
    params.append(limit)
    return conn.execute(
        f"SELECT r.resource_id, c.capture_id, r.platform, r.native_id, "
        f"({SOURCE_TITLE_SQL}) AS safe_title, r.author, "
        "c.captured_at, c.coverage_mode, r.content_type "
        "FROM resources r LEFT JOIN captures c ON c.capture_id=("
        "  SELECT capture_id FROM captures WHERE resource_id=r.resource_id "
        "  ORDER BY captured_at DESC, capture_id DESC LIMIT 1"
        f") {where} "
        "ORDER BY COALESCE(c.captured_at, r.created_at) DESC, r.resource_id DESC LIMIT ?",
        params,
    ).fetchall()


def _scope_filter_result(
    conn: sqlite3.Connection,
    ctx: InteractionContext,
    rows: list[sqlite3.Row],
    *,
    source: str,
    video_only: bool = False,
) -> dict[str, Any]:
    if not rows:
        return {"status": "not_found", "source": source, "match": None, "candidates": []}
    scoped = [r for r in rows if _in_scope_and_not_removed(conn, ctx, r)]
    if not scoped:
        return {"status": "outside_scope", "source": source, "match": None, "candidates": []}
    if video_only:
        scoped = [r for r in scoped if is_video_resource(r["content_type"], r["platform"])]
        if not scoped:
            return {"status": "not_found", "source": source, "match": None, "candidates": []}
    if len(scoped) == 1:
        return {
            "status": "resolved",
            "source": source,
            "match": _candidate_dict(scoped[0]),
            "candidates": [],
        }
    return {
        "status": "ambiguous",
        "source": source,
        "match": None,
        "candidates": [_candidate_dict(r) for r in scoped],
    }


def resolve_resource(
    conn: sqlite3.Connection,
    ctx: InteractionContext,
    *,
    query: str = "",
    resource_id: str | None = None,
    capture_id: str | None = None,
    native_id: str | None = None,
    video_only: bool = False,
) -> dict[str, Any]:
    """Deterministically resolve target resource/capture strictly within ``ctx`` scope."""
    # 1. Explicit arguments or IDs inside query text
    if resource_id:
        row = _by_resource(conn, resource_id, capture_id)
        return _scope_filter_result(
            conn,
            ctx,
            [row] if row is not None else [],
            source="explicit_id",
            video_only=video_only,
        )
    if capture_id:
        row = _by_capture(conn, capture_id)
        return _scope_filter_result(
            conn,
            ctx,
            [row] if row is not None else [],
            source="explicit_capture",
            video_only=video_only,
        )
    if native_id:
        rows = _by_native_id(conn, native_id)
        return _scope_filter_result(
            conn, ctx, rows, source="explicit_native_id", video_only=video_only
        )

    if query:
        for extracted in _extract_native_ids(query):
            rows = _by_native_id(conn, extracted)
            if rows:
                return _scope_filter_result(
                    conn, ctx, rows, source="query_native_id", video_only=video_only
                )
        for url_match in URL_RE.finditer(query):
            url = url_match.group(0).rstrip(".,;!?，。！？）】」")
            rows = conn.execute(
                f"SELECT r.resource_id, c.capture_id, r.platform, r.native_id, "
                f"({SOURCE_TITLE_SQL}) AS safe_title, r.author, "
                "c.captured_at, c.coverage_mode, r.content_type "
                "FROM captures c JOIN resources r ON r.resource_id=c.resource_id "
                "WHERE c.submitted_url=? OR c.resolved_page_url=? "
                "ORDER BY c.captured_at DESC LIMIT 5",
                (url, url),
            ).fetchall()
            if rows:
                unique = list({r["resource_id"]: r for r in rows}.values())
                return _scope_filter_result(
                    conn, ctx, unique, source="query_url", video_only=video_only
                )

    # 2. Current pinned capture in scope
    if ctx.capture_id:
        row = _by_capture(conn, ctx.capture_id)
        if (
            row is not None
            and _in_scope_and_not_removed(conn, ctx, row)
            and (not video_only or is_video_resource(row["content_type"], row["platform"]))
        ):
            return {
                "status": "resolved",
                "source": "scope_capture",
                "match": _candidate_dict(row),
                "candidates": [],
            }
        return {"status": "not_found", "source": "scope_capture", "match": None, "candidates": []}

    # 3. Focus reference (ignored if outside current topic/capture or soft-removed!)
    if ctx.focus and (ctx.focus.capture_id or ctx.focus.resource_id):
        row = (
            _by_capture(conn, ctx.focus.capture_id)
            if ctx.focus.capture_id
            else _by_resource(conn, ctx.focus.resource_id or "")
        )
        if (
            row is not None
            and _in_scope_and_not_removed(conn, ctx, row)
            and (not video_only or is_video_resource(row["content_type"], row["platform"]))
        ):
            return {
                "status": "resolved",
                "source": ctx.focus.source or "focus",
                "match": _candidate_dict(row),
                "candidates": [],
            }

    # 4. Recent matching candidates in library (strictly scoped)
    from siftark.plugins import iter_platform_plugins

    q_lower = query.lower()
    platform_hint: str | None = "youtube" if "youtube" in q_lower else None
    if platform_hint is None:
        for plugin in iter_platform_plugins():
            if plugin.id.lower() in q_lower or (plugin.label and plugin.label.lower() in q_lower):
                platform_hint = plugin.id
                break
    candidates = _recent_video_candidates(
        conn, platform=platform_hint, topic_id=ctx.topic_id, limit=5
    )
    if not candidates and platform_hint is None and not video_only:
        raw_fallback = conn.execute(
            f"SELECT r.resource_id, c.capture_id, r.platform, r.native_id, "
            f"({SOURCE_TITLE_SQL}) AS safe_title, r.author, "
            "c.captured_at, c.coverage_mode, r.content_type "
            "FROM resources r LEFT JOIN captures c ON c.capture_id=("
            "  SELECT capture_id FROM captures WHERE resource_id=r.resource_id "
            "  ORDER BY captured_at DESC, capture_id DESC LIMIT 1"
            ") ORDER BY COALESCE(c.captured_at, r.created_at) DESC LIMIT 20"
        ).fetchall()
        candidates = [r for r in raw_fallback if _in_scope_and_not_removed(conn, ctx, r)][:5]
    if len(candidates) == 1:
        return {
            "status": "resolved",
            "source": "sole_candidate",
            "match": _candidate_dict(candidates[0]),
            "candidates": [],
        }
    if len(candidates) > 1:
        return {
            "status": "ambiguous",
            "source": "recent_candidates",
            "match": None,
            "candidates": [_candidate_dict(r) for r in candidates],
        }
    return {"status": "not_found", "source": "library", "match": None, "candidates": []}


def list_resources(
    conn: sqlite3.Connection,
    *,
    limit: int = 20,
    cursor: str | None = None,
    filters: dict[str, str] | None = None,
    library_root: Path | None = None,
) -> dict[str, Any]:
    import dataclasses

    page = api_list_resources(conn, cursor=cursor, limit=limit, filters=filters, safe_titles=True)

    def _san_item(raw_item: dict[str, Any]) -> dict[str, Any]:
        cleaned = dict(raw_item)
        if "native_id" in cleaned:
            cleaned["native_id"] = sanitize_external_native_id(cleaned["native_id"])
        for field in ("title", "source_title", "title_override", "author"):
            val = cleaned.get(field)
            if isinstance(val, str) and val:
                cleaned[field] = sanitize_text_urls(val, library_root)
        return cleaned

    out: dict[str, Any] = {
        "items": [_san_item(dataclasses.asdict(item)) for item in page.items],
        "total": page.total,
    }
    if page.next_cursor:
        out["next_cursor"] = page.next_cursor
    if page.consistency:
        out["consistency"] = page.consistency
    return out


def inspect_resource(
    conn: sqlite3.Connection,
    library_root: Path | None,
    policy: Any,
    *,
    resource_id: str | None = None,
    capture_id: str | None = None,
    native_id: str | None = None,
    probe_provider: bool = False,
) -> dict[str, Any]:
    raw = inspect_resource_state(
        conn,
        library_root,
        policy,
        resource_id=resource_id,
        capture_id=capture_id,
        native_id=native_id,
        probe_provider=probe_provider,
    )
    return sanitize_resource_state(raw, library_root)


def search_library(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit: int = 10,
    filters: dict[str, str] | None = None,
) -> dict[str, Any]:
    from siftark.search.retrieval import search_scoped
    from siftark.search.scope import SearchScope, scope_from_legacy

    q = query.strip()
    if not q:
        raise ValueError("检索词不能为空。")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ValueError("limit 必须是 1 到 50 之间的整数。")
    scope = scope_from_legacy(filters) if filters else SearchScope()
    result = search_scoped(conn, q, scope, limit=limit)
    return {
        "query": sanitize_text_urls(q),
        "mode": result.mode,
        "total": result.total,
        "hits": [
            {
                "resource_id": hit.resource_id,
                "capture_id": hit.capture_id,
                "doc_id": hit.doc_id,
                "title": (
                    sanitize_text_urls(hit.title) if isinstance(hit.title, str) else hit.title
                ),
                "snippet": (
                    sanitize_text_urls(hit.snippet)[:200]
                    if isinstance(hit.snippet, str)
                    else hit.snippet[:200]
                ),
                "score": hit.score,
                "origin": hit.origin,
            }
            for hit in result.hits
        ],
    }


def documents_read(
    conn: sqlite3.Connection,
    library_root: Path,
    *,
    resource_id: str | None = None,
    capture_id: str | None = None,
    cursor: str | None = None,
    limit: int = 20,
    section: str | None = None,
    around_doc_id: str | None = None,
    before: int = 0,
    after: int = 0,
) -> dict[str, Any]:
    import dataclasses

    if not resource_id and capture_id:
        row = conn.execute(
            "SELECT resource_id FROM captures WHERE capture_id=?", (capture_id,)
        ).fetchone()
        if row is None:
            raise LookupError("版本不存在。")
        resource_id = row["resource_id"]
    if not resource_id:
        raise ValueError("需要指定 resource_id 或 capture_id。")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("limit 必须是 1 到 100 之间的整数。")
    page = api_read_documents(
        conn,
        resource_id,
        capture_id,
        library_root=library_root,
        cursor=cursor,
        limit=limit,
        section=section,
        around_doc_id=around_doc_id,
        before=before,
        after=after,
    )

    def _clean_block(block: Any) -> dict[str, Any]:
        d = dataclasses.asdict(block)
        if "submitted_url" in d:
            d["submitted_url"] = sanitize_external_native_id(d["submitted_url"]) or ""
        return d

    return {
        "resource_id": resource_id,
        "capture_id": page.capture_id,
        "blocks": [_clean_block(block) for block in page.blocks],
        "next_cursor": page.next_cursor,
        "total_blocks": page.total,
    }


def sources_read(
    conn: sqlite3.Connection,
    *,
    resource_id: str | None = None,
    capture_id: str | None = None,
) -> dict[str, Any]:
    if not capture_id and resource_id:
        row = conn.execute(
            "SELECT capture_id FROM captures WHERE resource_id=? "
            "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
            (resource_id,),
        ).fetchone()
        if row is None:
            raise LookupError("版本不存在。")
        capture_id = row["capture_id"]
    if not capture_id:
        raise ValueError("需要指定 resource_id 或 capture_id。")
    cap = conn.execute(
        "SELECT capture_id, resource_id, submitted_url, resolved_page_url, captured_at, "
        "adapter, coverage_mode, coverage_complete, missing FROM captures WHERE capture_id=?",
        (capture_id,),
    ).fetchone()
    if cap is None:
        raise LookupError("版本不存在。")
    arts = [
        dict(r)
        for r in conn.execute(
            "SELECT artifact_id, kind, mime, bytes, sha256, model_revision, created_at "
            "FROM artifacts WHERE capture_id=? ORDER BY created_at, artifact_id",
            (capture_id,),
        ).fetchall()
    ]
    capture_dict = dict(cap)
    for url_key in ("submitted_url", "resolved_page_url"):
        if url_key in capture_dict:
            capture_dict[url_key] = sanitize_external_native_id(capture_dict[url_key])
    return {"capture": capture_dict, "artifacts": arts}
