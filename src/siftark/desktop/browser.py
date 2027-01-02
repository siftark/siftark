"""Private desktop operations for browser registration and the local clip inbox."""

from __future__ import annotations

import json
from typing import Literal

from siftark.application.workspace import Workspace
from siftark.contracts.records import BROWSER_SELECTION, capture_missing_labels
from siftark.desktop import bookmark_setup
from siftark.desktop.bookmark_setup import Client
from siftark.desktop.browser_link import (
    available_browser_options,
    installed_link,
    preferred_client,
    register_local,
)
from siftark.desktop.media_preview import resolve_x_avatar
from siftark.desktop.sources import classify_source, extract_x_handle
from siftark.desktop.views import PAGE_SIZE, PageNumber, source_label
from siftark.identity.parsers import x_status_label, x_status_url
from siftark.service.browser_clips import BOOKMARK_TAG, CLIP_TAG, Clip, save_clip
from siftark.service.capture_select import select_captures
from siftark.service.resource_state import is_video_resource

# Anchor `received` to the original browser clip receipt timestamp when an old
# clip is later re-parsed into a standard non-browser video capture.
_BROWSER_CLIPS = """
WITH tagged AS (
    SELECT n.resource_id AS rid, max(n.created_at) AS added, max(n.body=:x) AS bookmarked
    FROM user_notes n WHERE n.kind='tag' AND n.author='user' AND n.status='active'
        AND n.body IN (:x,:browser) GROUP BY n.resource_id
), recent AS (
    SELECT r.resource_id AS id, coalesce(s.title_override,r.title) AS title, r.native_id,
           r.platform, r.content_type, t.bookmarked, t.added,
           (SELECT capture_id FROM captures WHERE resource_id=r.resource_id
            ORDER BY coalesce(coverage_mode='metadata_only',1), captured_at DESC,
                     capture_id DESC LIMIT 1) AS cid
    FROM tagged t JOIN resources r ON r.resource_id=t.rid
    LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id WHERE s.removed_at IS NULL
), clips AS (
    SELECT recent.*, c.missing, c.adapter, c.coverage_mode,
           CASE
               WHEN coalesce(c.adapter, '') IN ('browser_page', 'browser_clip', 'social_bookmark')
                    OR coalesce(c.adapter, '') LIKE '%_bookmark'
               THEN max(added, coalesce(c.captured_at, ''))
               ELSE added
           END AS received,
           coalesce(c.coverage_mode='metadata_only',1) AS link_only,
           coalesce(c.coverage_mode='metadata_only' AND c.access_state='client_required'
                    AND (coalesce(c.adapter, '') IN ('browser_clip','social_bookmark')
                         OR coalesce(c.adapter, '') LIKE '%_bookmark'),0)
               AS waiting
    FROM recent LEFT JOIN captures c ON c.capture_id=recent.cid
)
"""

CLIPS = _BROWSER_CLIPS
_CLIPS = _BROWSER_CLIPS


def register_browser(workspace: Workspace, client: Client, reconnect: bool = False) -> dict:
    return register_local(
        workspace.service.cfg, sample=workspace.sample, reconnect=reconnect, client=client
    )


def register_chrome(workspace: Workspace, reconnect: bool = False) -> dict:
    return register_browser(workspace, "chrome", reconnect)


def retry_public_post(workspace: Workspace, rid: str) -> dict:
    """Try the same anonymous embed, without scheduling a model or a generic fetch."""
    service = workspace.service
    with service.catalog_connection() as db:
        row = db.execute(
            """SELECT c.submitted_url,c.access_state,c.adapter,c.coverage_mode FROM captures c
               LEFT JOIN resource_user_state s USING(resource_id)
               WHERE c.resource_id=? AND s.removed_at IS NULL
               ORDER BY c.captured_at DESC,c.capture_id DESC LIMIT 1""",
            (rid,),
        ).fetchone()
    if not row or row[1:] != ("client_required", "browser_clip", "metadata_only"):
        raise LookupError(rid)
    url = x_status_url(row[0])
    if not url:
        raise LookupError(rid)
    result = save_clip(
        service.cfg, Clip(v=1, op="save", mode="post", url=url), transport=service.transport
    )
    if result == "needs_content":
        return {"message": "仍未取得公开文字。你可以打开原帖，用扩展保存可见文字。"}
    if result not in ("saved", "updated", "exists"):
        raise LookupError(rid)
    workspace.stages.kick()
    return {"id": rid, "message": "已补存原帖文字。"}


def browser_inbox(
    workspace: Workspace,
    section: Literal["all", "bookmarks", "waiting"] = "all",
    page: PageNumber = 1,
    client: Client | None = None,
) -> dict:
    cfg = workspace.service.cfg
    client = client or ("chrome" if workspace.sample else preferred_client())
    if client not in bookmark_setup.browser_clients():
        raise ValueError(f"Unsupported browser client: {client!r}")
    clients = available_browser_options()
    link = installed_link(cfg, sample=workspace.sample, client=client)
    state = link.state() if link else ("sample" if workspace.sample else "development")
    params = {"x": BOOKMARK_TAG, "browser": CLIP_TAG}
    with workspace.service.catalog_connection() as db:
        db.execute("BEGIN")
        counts = dict(
            db.execute(
                _BROWSER_CLIPS
                + """SELECT count(*) AS 'all', count(*) FILTER (WHERE bookmarked) AS bookmarks,
                count(*) FILTER (WHERE waiting) AS waiting FROM clips""",
                params,
            ).fetchone()
        )
        total = counts[section]
        pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
        page = min(page, max(1, pages))
        rows = db.execute(
            _BROWSER_CLIPS
            + """SELECT * FROM clips WHERE :section='all'
                OR (:section='bookmarks' AND bookmarked) OR (:section='waiting' AND waiting)
                ORDER BY received DESC, id DESC LIMIT :size OFFSET :offset""",
            {**params, "section": section, "size": PAGE_SIZE, "offset": (page - 1) * PAGE_SIZE},
        ).fetchall()
        video_rids = [
            row["id"]
            for row in rows
            if is_video_resource(row["content_type"], row["platform"])
        ]
        selected_map = (
            select_captures(db, video_rids, library_root=cfg.library_root)
            if video_rids
            else {}
        )
        cids = list(
            dict.fromkeys(
                (selected_map[row["id"]].capture_id if row["id"] in selected_map else row["cid"])
                for row in rows
                if (row["id"] in selected_map or row["cid"])
            )
        )
        adapter_by_cid: dict[str, str] = {
            row["cid"]: str(row["adapter"] or "") for row in rows if row["cid"]
        }
        coverage_by_cid: dict[str, str] = {
            row["cid"]: str(row["coverage_mode"] or "") for row in rows if row["cid"]
        }
        missing_by_cid: dict[str, str] = {
            row["cid"]: str(row["missing"] or "") for row in rows if row["cid"]
        }
        extra_cids = [cid for cid in cids if cid not in adapter_by_cid]
        if extra_cids:
            for crow in db.execute(
                "SELECT capture_id, adapter, coverage_mode, missing FROM captures "
                "WHERE capture_id IN (SELECT value FROM json_each(?))",
                (json.dumps(extra_cids),),
            ):
                adapter_by_cid[crow["capture_id"]] = str(crow["adapter"] or "")
                coverage_by_cid[crow["capture_id"]] = str(crow["coverage_mode"] or "")
                missing_by_cid[crow["capture_id"]] = str(crow["missing"] or "")
        has_image_cids: set[str] = set()
        avatar_by_cid: dict[str, str] = {}
        if cids:
            for art in db.execute(
                """SELECT capture_id, kind, path FROM artifacts
                   WHERE capture_id IN (SELECT value FROM json_each(?))
                     AND kind IN ('image', 'x_avatar')""",
                (json.dumps(cids),),
            ):
                if art["kind"] == "image":
                    has_image_cids.add(art["capture_id"])
                elif art["kind"] == "x_avatar":
                    avatar_by_cid.setdefault(art["capture_id"], art["path"])
        clips = []
        for row in rows:
            url = row["native_id"]
            cid = selected_map[row["id"]].capture_id if row["id"] in selected_map else row["cid"]
            host = source_label(url, row["platform"])
            fallback = x_status_label(url) or host
            missing_labels = capture_missing_labels(
                missing_by_cid.get(cid, row["missing"]) if cid else row["missing"]
            )
            adapter = adapter_by_cid.get(cid, "") if cid else str(row["adapter"] or "")
            coverage_mode = (
                coverage_by_cid.get(cid, "") if cid else str(row["coverage_mode"] or "")
            )
            is_video = is_video_resource(row["content_type"], row["platform"])
            if row["waiting"]:
                label = "待补正文"
            elif is_video:
                label = "视频"
            elif row["content_type"] == "file":
                label = "文件链接"
            elif row["link_only"]:
                label = "链接"
            elif "x_thread_unverified" in missing_labels:
                label = "已补原件"
            elif "x_browser_detail" in missing_labels or "x_browser_card" in missing_labels:
                label = "图文" if cid in has_image_cids else "帖子"
            elif BROWSER_SELECTION in missing_labels:
                label = "选段"
            elif adapter == "browser_clip" and coverage_mode == "metadata_only":
                label = "链接"
            else:
                label = "网页正文"
            source_kind = classify_source(url, row["platform"], row["content_type"])
            handle = extract_x_handle(url) if source_kind == "x" else None
            clips.append(
                {
                    "target": {"id": row["id"], "capture": cid, "doc": None},
                    "title": row["title"] or fallback,
                    "host": host,
                    "source_kind": source_kind,
                    "avatar": resolve_x_avatar(
                        handle,
                        sample=workspace.sample,
                        db=db,
                        root=cfg.library_root,
                        rid=row["id"],
                        cid=cid,
                        avatar_rel_path=avatar_by_cid.get(cid),
                    )
                    if source_kind == "x"
                    else None,
                    "bookmark": bool(row["bookmarked"]),
                    "date": row["received"][:10],
                    "label": label,
                    "waiting": bool(row["waiting"]),
                }
            )
    return {
        "client": client,
        "clients": clients,
        "state": state,
        "extension": str(link.extension) if link else None,
        "bookmark_setup": (
            bookmark_setup.status(client, host_name=link.host_name)
            if (link and state == "registered")
            else None
        ),
        "counts": counts,
        "list": {"total": total, "page": page, "pages": pages, "items": clips},
    }
