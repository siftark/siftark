"""Resolve proposed links without a DNS lookup, task, automatic refetch or site edit."""

from __future__ import annotations

import json
import re
from typing import Annotated

from pydantic import Field

from siftark.application.workspace import Workspace
from siftark.i18n import tr
from siftark.identity import (
    IdentityError,
    ShortLinkUnresolved,
    extract_first_url,
    is_file_link_url,
    parse,
)
from siftark.identity.parsers import _strip_xsec_params
from siftark.identity.public import public_link
from siftark.service.browser_records import canonicalize_clip_url


class CollectionError(Exception):
    """Short user-facing recovery instructions. Never include the submitted text."""


def capture_notice(state: str) -> str:
    """A saved row can still need attention. Never present it as a readable article."""
    return {
        "needs_login": tr(
            "需要登录。打开记录查看补充原文的方法。",
            "Login required. Open the item to see how to add its text.",
        ),
        "needs_file": tr(
            "需要补充文件。打开记录继续导入。",
            "File import needed. Open the item to continue.",
        ),
        "needs_client": tr(
            "还没有取得正文。打开记录查看补充方式。",
            "Content not retrieved yet. Open the item to see import options.",
        ),
        "awaiting_deep_read": tr(
            "已登记媒体。转写和画面分析需另行授权。",
            "Media saved. Transcription and visual analysis require separate approval.",
        ),
        "partial": tr(
            "只取得部分内容。打开记录查看详情。",
            "Only partial content was retrieved. Open the item for details.",
        ),
        "retryable_failure": tr(
            "获取失败。打开记录后可以重试。",
            "Capture failed. Open the item to retry.",
        ),
        "unavailable": tr(
            "来源暂不可用。打开记录查看详情。",
            "Source is currently unavailable. Open the item for details.",
        ),
        "cancelled": tr("上次获取已取消。", "Previous capture was cancelled."),
    }.get(
        state,
        tr(
            "尚未完成获取。打开记录查看进度。",
            "Capture has not finished yet. Open the item to check progress.",
        ),
    )


def check_links(workspace: Workspace, urls: list[str]) -> list[dict]:
    """Use the same canonical key and nullable part ID as the intake pipeline."""
    rows = []
    seen = set()
    with workspace.service.catalog_connection() as db:
        for url in urls:
            row = {"url": "", "identity": "", "status": "invalid", "id": None}
            rows.append(row)
            norm_url = canonicalize_clip_url(url)
            if not public_link(norm_url):
                continue
            try:
                key = parse(norm_url).identity.dedup_key()
            except ShortLinkUnresolved:
                # Never expand a short URL just to show a preview.
                norm_url = _strip_xsec_params(norm_url)
                key = None
            except (IdentityError, ValueError):
                continue
            row["url"] = norm_url
            # Carry the same identity across separately previewed feeds. Never
            # dereference a short URL merely to group previews.
            row["identity"] = json.dumps(key, ensure_ascii=False) if key else norm_url
            if (key or norm_url) in seen:
                row["status"] = "duplicate"
                continue
            seen.add(key or norm_url)
            if key is None:
                row["status"] = "short"
                continue
            match = db.execute(
                """SELECT resource_id, platform, content_type, removed_at,
                          (SELECT COUNT(*) FROM captures c
                            WHERE c.resource_id=resources.resource_id) AS cap_n,
                          EXISTS (SELECT 1 FROM captures c
                            WHERE c.resource_id=resources.resource_id
                              AND coalesce(c.adapter,'') NOT IN ('browser_page','browser_clip'))
                            AS has_standard_cap,
                          EXISTS (SELECT 1 FROM relations e
                            WHERE e.src_resource_id=resources.resource_id
                              AND e.type='embedded_in') AS is_embedded,
                          (SELECT state FROM jobs j WHERE j.resource_id=resources.resource_id
                            AND kind='capture' AND last_error IS NOT 'duplicate'
                            ORDER BY created_at DESC,job_id DESC LIMIT 1) AS last_capture
                   FROM resources
                   LEFT JOIN resource_user_state USING(resource_id)
                   WHERE platform=? AND native_id=? AND part_id IS ?""",
                key,
            ).fetchone()
            if match and match["removed_at"]:
                row["status"] = "removed"
            elif match and not (match["is_embedded"] and match["cap_n"] == 0):
                from siftark.service.resource_state import is_video_resource

                is_legacy_video_upgrade = (
                    (
                        is_video_resource(match["content_type"], match["platform"])
                        or (
                            match["content_type"] == "article"
                            and is_video_resource(None, match["platform"])
                        )
                    )
                    and match["cap_n"] > 0
                    and not match["has_standard_cap"]
                    and match["last_capture"]
                    not in ("queued", "probing", "metadata_saved", "content_saved", "processing")
                )
                if is_legacy_video_upgrade:
                    row.update(status="new", id=match["resource_id"], upgrade=True)
                else:
                    row.update(status="saved", id=match["resource_id"])
                    if match["last_capture"] not in (None, "completed"):
                        row.update(status="attention", result=capture_notice(match["last_capture"]))
            else:
                row["status"] = "file" if is_file_link_url(url) else "new"
    return rows


def plan_links(workspace: Workspace, text: Annotated[str, Field(max_length=90_000)]) -> dict:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not 1 <= len(lines) <= 20:
        raise CollectionError(
            tr(
                "请每行放一条链接，每批最多 20 条。",
                "Put one link per line, up to 20 links per batch.",
            )
        )
    urls = []
    for line in lines:
        try:
            value = extract_first_url(line)
        except IdentityError:
            value = ""
        if len(re.findall(r"https?://", line, re.I)) > 1:
            value = ""
        urls.append(value)
    return {"items": check_links(workspace, urls)}
