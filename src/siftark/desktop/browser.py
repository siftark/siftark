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
from siftark.service.browser_records import CLIPS as _CLIPS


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
                _CLIPS
                + """SELECT count(*) AS 'all', count(*) FILTER (WHERE bookmarked) AS bookmarks,
                count(*) FILTER (WHERE waiting) AS waiting FROM clips""",
                params,
            ).fetchone()
        )
        total = counts[section]
        pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
        page = min(page, max(1, pages))
        rows = db.execute(
            _CLIPS
            + """SELECT * FROM clips WHERE :section='all'
                OR (:section='bookmarks' AND bookmarked) OR (:section='waiting' AND waiting)
                ORDER BY received DESC, id DESC LIMIT :size OFFSET :offset""",
            {**params, "section": section, "size": PAGE_SIZE, "offset": (page - 1) * PAGE_SIZE},
        ).fetchall()
        cids = list(dict.fromkeys(row["cid"] for row in rows if row["cid"]))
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
            host = source_label(url, row["platform"])
            fallback = x_status_label(url) or host
            missing_labels = capture_missing_labels(row["missing"])
            label = "正文"
            if row["waiting"]:
                label = "待补正文"
            elif row["content_type"] == "file":
                label = "文件链接"
            elif row["link_only"]:
                label = "仅链接"
            elif "x_thread_unverified" in missing_labels:
                label = "已补原件"
            elif "x_browser_detail" in missing_labels or "x_browser_card" in missing_labels:
                if row["cid"] in has_image_cids:
                    label = "已收图文"
                else:
                    label = "已收原帖" if "x_browser_detail" in missing_labels else "已收正文"
            elif BROWSER_SELECTION in missing_labels:
                label = "选段"
            source_kind = classify_source(url, row["platform"])
            handle = extract_x_handle(url) if source_kind == "x" else None
            clips.append(
                {
                    "target": {"id": row["id"], "capture": row["cid"], "doc": None},
                    "title": row["title"] or fallback,
                    "host": host,
                    "source_kind": source_kind,
                    "avatar": resolve_x_avatar(
                        handle,
                        sample=workspace.sample,
                        db=db,
                        root=cfg.library_root,
                        rid=row["id"],
                        cid=row["cid"],
                        avatar_rel_path=avatar_by_cid.get(row["cid"]),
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
        "bookmark_setup": bookmark_setup.status(client) if state == "registered" else None,
        "counts": counts,
        "list": {"total": total, "page": page, "pages": pages, "items": clips},
    }
