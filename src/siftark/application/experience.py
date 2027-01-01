"""One honest user-facing result per resource, separate from raw job history.

Read-only projection using the common capture selector. A duplicate, stale job
or optional vision failure cannot turn saved content into a failure or an empty
resource into a success. No schema migration and no media permission mutation.
"""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from siftark.application.brief import point_doc_id, point_position, summary_brief
from siftark.contracts import effective_save_intent
from siftark.contracts.records import (
    BROWSER_PAGE,
    BROWSER_POST,
    BROWSER_SELECTION,
    X_TEXT_NOTICE,
    X_TEXT_ONLY,
    capture_missing_labels,
)
from siftark.identity.parsers import x_status_label
from siftark.service.capture_select import (
    SelectedCapture,
    UnknownCapture,
    resolve_artifact_path,
    select_capture,
    select_captures,
)

CAPTURE_CONNECT_SECONDS = 10


def ai_wait_reason(service: Any) -> tuple[str, str] | None:
    llm = service.policy.llm
    if llm is None:
        return "needs_ai", "正文已保存。设置 AI 后，会自动生成摘要。"
    from siftark.policy.chat import valid_model_id
    from siftark.policy.secrets import secret_is_available
    from siftark.summarize.llm import is_local_loopback_llm

    is_local = is_local_loopback_llm(service.policy)
    key_ok = (is_local and not llm.key_ref) or secret_is_available(llm.key_ref)
    if not valid_model_id(llm.model) or not key_ok:
        return "needs_ai", "正文已保存。请先完善 AI 设置，摘要会自动继续。"
    if not is_local and not service.policy.permissions_default.cloud_processing:
        return "needs_ai", "正文已保存。请在 AI 设置中允许云端处理，摘要会自动继续。"
    return None


def _live_lease(job: dict[str, Any]) -> bool:
    if not job.get("owner") or not job.get("lease_expires_at"):
        return False
    try:
        return datetime.fromisoformat(
            job["lease_expires_at"].replace("Z", "+00:00")
        ) > datetime.now(UTC)
    except (ValueError, TypeError):
        return False


def _capture_status(result: dict[str, Any], latest: dict[str, Any], platform: str) -> None:
    from siftark.plugins import get_platform_plugin

    plugin = get_platform_plugin(platform)
    state = latest["state"]
    if state == "needs_login":
        result.update(
            status="needs_login",
            label="需要登录",
            message="请在原网页完成登录，再导入已保存的 HTML 或 Markdown 文件，即可继续整理。",
            action="import",
            action_label="导入 HTML / Markdown 文件",
            tone="amber",
        )
    elif state == "awaiting_deep_read":
        result.update(
            status="needs_asr",
            label="等待你的决定",
            message="没有取得可用字幕。允许这条视频转写后，才能整理内容；也可以导入字幕或文字。",
            action="approve",
            action_label="选择转写方式",
            tone="amber",
        )
    elif state in ("processing", "probing", "metadata_saved", "content_saved"):
        result.update(
            status="working",
            label="正在获取内容",
            message="正在从来源读取内容。完成后会自动更新结果。",
            tone="blue",
        )
    elif state == "queued":
        try:
            age = (
                datetime.now(UTC)
                - datetime.fromisoformat(latest["updated_at"].replace("Z", "+00:00"))
            ).total_seconds()
        except (ValueError, TypeError, KeyError):
            age = CAPTURE_CONNECT_SECONDS
        if _live_lease(latest) or age < CAPTURE_CONNECT_SECONDS:
            result.update(
                status="working",
                label="正在连接来源",
                message="正在开始获取内容，结果会自动更新。",
                tone="blue",
            )
            return
        result.update(
            status="needs_retry",
            label="尚未开始获取",
            message="链接已保存，但还没有取得正文。点击重新获取，或导入已有文件。",
            action="refetch",
            action_label="重新获取",
            tone="amber",
        )
    else:
        result.update(
            status="unavailable",
            label="暂未取得正文",
            message="本次未取得可阅读的内容。可以重新获取，或导入已有文件。",
            action="refetch",
            action_label="重新获取",
            tone="amber",
        )
        if state == "needs_client" and plugin is not None and plugin.client_required_bookmark:
            result.update(
                message="请在浏览器打开原页，用浏览器扩展保存可见正文与配图，或导入本地文件。",
                action="",
                action_label="",
            )
        elif state in ("needs_client", "needs_file"):
            result.update(
                message="这个来源需要从客户端导入。拖入已保存的视频、网页或文字文件即可继续。",
                action="import",
                action_label="选择文件",
            )


def resource_experience(
    conn: sqlite3.Connection,
    service: Any,
    rid: str,
    *,
    capture_id: str | None = None,
    page_selections: dict[str, SelectedCapture] | None = None,
    include_summary: bool = False,
    include_image: bool = True,
    worker_running: bool = False,
    paused: bool = False,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT r.*, COALESCE(s.title_override, r.title) AS effective_title FROM resources r "
        "LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id WHERE r.resource_id=?",
        (rid,),
    ).fetchone()
    if row is None:
        raise LookupError(rid)
    r = dict(row)
    # R2-02：图片资源清单缺失/滞后（发布失败残留）在读侧触发本地补发布，
    # 使状态/动作即时准确（不等重开）；恢复幂等、纯本地、不重取原件。
    if r.get("platform") == "image" and hasattr(service, "repair_image_manifest"):
        with contextlib.suppress(Exception):  # 读侧展示不被恢复失败阻断
            service.repair_image_manifest(conn, rid)
    jobs = [
        dict(j)
        for j in conn.execute(
            "SELECT job_id, capture_id, kind, state, last_error, created_at, updated_at, owner, "
            "lease_expires_at, cost_calls, cost_budget, idempotency_key FROM jobs "
            "WHERE resource_id=? "
            "ORDER BY created_at DESC, job_id DESC LIMIT 100",
            (rid,),
        )
    ]
    real = [j for j in jobs if j["last_error"] != "duplicate"]
    latest = next((j for j in real if j["kind"] == "capture"), None)
    if page_selections is not None and capture_id is None:
        selected = page_selections.get(rid)
    else:
        try:
            selected = select_capture(conn, rid, capture_id, library_root=service.cfg.library_root)
        except UnknownCapture:
            if capture_id:
                raise
            selected = None
    cid = selected.capture_id if selected else None
    readable = bool(selected and selected.body_available)
    summary = None
    clipped = False
    summary_version = ""
    if cid:
        artifact = conn.execute(
            "SELECT path, artifact_id FROM artifacts WHERE capture_id=? AND kind='summary' "
            "ORDER BY created_at DESC, artifact_id DESC LIMIT 1",
            (cid,),
        ).fetchone()
        if artifact:
            try:
                path = resolve_artifact_path(service.cfg.library_root, rid, artifact["path"])
                with path.open("rb") as fh:
                    summary = fh.read(262144).decode("utf-8", errors="replace").strip() or None
                    clipped = bool(fh.read(1))
                if summary:
                    summary_version = artifact["artifact_id"]
            except (OSError, ValueError):
                pass
    brief = summary_brief(summary)
    title = r["effective_title"] or ""
    if not title:
        from siftark.plugins import get_platform_plugin

        plugin = get_platform_plugin(r["platform"])
        fallback_label = (
            "YouTube 视频"
            if r["platform"] == "youtube"
            else (f"{plugin.label}内容" if plugin is not None else None)
        )
        title = (
            fallback_label
            or x_status_label(r.get("native_id") or "")
            or urlparse(r.get("native_id") or "").hostname
            or "已收藏的链接"
        )
    result: dict[str, Any] = {
        "resource_id": rid,
        "title": title,
        "platform": r["platform"],
        "capture_id": cid,
        "readable": readable,
        "has_summary": bool(summary),
        "summary_version": summary_version,
        "overview": brief.overview,
        "status": "saved",
        "label": "链接已保存",
        "message": "可以打开原链接，或导入已有文件。",
        "tone": "gray",
        "action": "open",
        "action_label": "查看收藏",
        "history": jobs,
        "updated_at": (latest or {}).get("updated_at") or r["created_at"],
        "steps": [],
        "points": [],
    }
    if include_summary:
        result.update(summary_text=summary, summary_clipped=clipped)
    # R14-T01：选定 capture 的首张可显示图片（卡片缩略图共用准入规则）。
    # T01r1 REV03：卡片缩略图只取**可内联显示的栅格图**——SVG 属"可安全
    # 打开资产"（attachment 策略），跳过后继续找下一张有效栅格图；只有
    # SVG 时卡片不带缩略图（详情页画廊/hero 仍保留 SVG 打开入口）。
    if cid and include_image:
        from siftark.service.image_admission import capture_display_images

        images = capture_display_images(
            conn, service.cfg.library_root, rid, cid, limit=6
        )
        raster = next((img for img in images if not img.is_svg), None)
        if raster is not None:
            result["image"] = {
                "capture_id": cid,
                "path": raster.rel_path,
                "is_svg": False,
            }
    from siftark.service.video import source_link

    try:
        result["source_url"] = source_link(conn, rid).url
    except ValueError:
        result["source_url"] = ""
    if r.get("content_type") == "image":
        # R14-T01：图片来源标注——仅 http(s) 提供外链；本地导入如实标注，
        # 内部身份串（local-image:…）绝不渲染为可点 URL
        if result["source_url"]:
            result["source_href"] = result["source_url"]
            result["source_label"] = "来源链接"
        else:
            result["source_label"] = "本地导入"
    intent = effective_save_intent(r.get("save_intent"), r.get("content_type"))
    if intent in ("site_entry", "file_register"):
        result.update(
            status="registered",
            label="网站入口已保存" if intent == "site_entry" else "文件链接已登记",
            message="打开网站后，可以单独收藏想保留的文章。"
            if intent == "site_entry"
            else "文件链接已保存，尚未下载文件内容。",
            action="source",
            action_label="打开网站" if intent == "site_entry" else "打开文件链接",
        )
    elif readable:
        if r.get("content_type") == "image":
            # R14-T01：图片收藏——图片本体即内容，无摘要预期。
            # R4-03：当前图片本体/清单缺件或恢复未完成时给准确的局部提示
            # （amber，区别于正常绿色 ready），阅读入口保留（元数据/历史
            # 仍可读）；不改历史 job、不触发下载或原件改写。
            availability = "ok"
            if hasattr(service, "image_availability"):
                with contextlib.suppress(Exception):  # 诊断失败不阻断展示
                    availability = service.image_availability(conn, rid, cid)
            if availability == "missing_original":
                result.update(
                    status="needs_content",
                    label="图片本体缺失",
                    tone="amber",
                    message="原图文件当前缺失，本地恢复无法补齐；收藏记录与元数据仍可阅读。",
                    action="read",
                    action_label="阅读元数据",
                )
            elif availability == "recovery_incomplete":
                result.update(
                    status="needs_content",
                    label="图片清单未恢复",
                    tone="amber",
                    message="图片本体仍在，资源清单恢复未完成；重开或重试会再次尝试本地恢复。",
                    action="read",
                    action_label="查看图片",
                )
            else:
                result.update(
                    status="ready",
                    label="图片已保存",
                    tone="green",
                    message="图片已保存，可打开原图、加入专题或搜索标题找回。",
                    action="read",
                    action_label="查看图片",
                )
        else:
            result.update(
                status="ready",
                label="整理好了" if summary else "已可阅读",
                tone="green",
                message="正文与摘要已保存，可以阅读、提问或加入专题。"
                if summary
                else "正文已保存，可以先阅读。",
                action="read",
                action_label="阅读要点" if summary else "开始阅读",
            )
        stage = next((j for j in real if j["capture_id"] == cid and j["kind"] == "summarize"), None)
        if stage:
            if stage["state"] == "queued":
                wait = ai_wait_reason(service)
                if wait:
                    result.update(
                        status=wait[0], message=wait[1], action="settings", action_label="设置 AI"
                    )
                elif _live_lease(stage):
                    result.update(
                        status="working",
                        label="正在提炼要点",
                        message="正在提炼要点。正文已保存，你可以先阅读。",
                        tone="blue",
                    )
                elif paused:
                    result.update(
                        status="waiting",
                        message="备份期间暂停整理，完成后会自动继续。",
                        tone="gray",
                    )
                elif worker_running:
                    result.update(
                        status="waiting",
                        label="等待自动整理",
                        message="等待前面的内容整理完成，随后自动生成要点。",
                        tone="blue",
                    )
                else:
                    result.update(
                        status="needs_worker",
                        message="自动整理尚未启动，点击继续整理即可恢复。",
                        action="resume",
                        action_label="继续整理",
                        tone="amber",
                    )
            elif stage["state"] in ("retryable_failure", "unavailable"):
                from siftark.agent.failures import summary_failure_guide

                guide = summary_failure_guide(stage["last_error"])
                if stage["last_error"] == "citation_failed":
                    guide = "摘要未通过原文引用检查，未发布新摘要。可以重新整理。"
                result.update(
                    status="summary_failed",
                    label="摘要更新失败" if summary else "摘要未生成",
                    message=(guide or "本次 AI 整理未完成，没有生成可用的新摘要。")
                    + (f" 本次已尝试 {stage['cost_calls']} 次 AI 请求。"
                       if stage["cost_calls"] else "")
                    + (" 已有摘要与原文仍保留。" if summary else " 已保存的原文仍可阅读。"),
                    action="summary",
                    action_label="重试摘要",
                    tone="amber",
                )
        quality = conn.execute(
            "SELECT q.extract,q.fetch,c.missing FROM captures c "
            "LEFT JOIN capture_quality q USING(capture_id) WHERE c.capture_id=?", (cid,),
        ).fetchone()
        missing = capture_missing_labels(quality["missing"]) if quality else []
        if X_TEXT_ONLY in missing:
            result["coverage_note"] = X_TEXT_NOTICE
            result["post_author"] = r["author"]
        elif BROWSER_SELECTION in missing:
            result["coverage_note"] = "仅收录了你选中的文字。完整上下文请打开原网页。"
        elif "x_thread_unverified" in missing:
            result["coverage_note"] = "已保存归档原文和附件。作者回复单列，串帖完整性未核实。"
            result["post_author"] = r["author"]
        elif "x_browser_detail" in missing or "x_browser_card" in missing:
            import json

            from siftark.service.image_admission import safe_registered_artifact_path

            snap: dict[str, Any] = {}
            if cid:
                snap_row = conn.execute(
                    "SELECT path FROM artifacts WHERE capture_id=? AND kind='x_snapshot' LIMIT 1",
                    (cid,),
                ).fetchone()
                if snap_row:
                    target = safe_registered_artifact_path(
                        service.cfg.library_root,
                        rid,
                        cid,
                        snap_row["path"],
                        require_capture_subtree=True,
                    )
                    if target is not None:
                        with contextlib.suppress(OSError, ValueError):
                            if target.stat().st_size <= 1_048_576:
                                parsed = json.loads(target.read_text(encoding="utf-8"))
                                if isinstance(parsed, dict):
                                    snap = parsed
            notes: list[str] = []
            if snap:
                saved_parts: list[str] = []
                if int(snap.get("main_chars", 0)) > 0:
                    saved_parts.append("正文")
                if snap.get("has_quote") or int(snap.get("quote_chars", 0)) > 0:
                    saved_parts.append("引用帖")
                img_saved = int(snap.get("image_saved", 0))
                poster_saved = int(snap.get("video_poster_saved", 0))
                if img_saved > poster_saved:
                    saved_parts.append("配图")
                if poster_saved > 0:
                    saved_parts.append("视频封面")
                if snap.get("reply_ids"):
                    saved_parts.append("作者回复")
                if int(snap.get("comment_count", 0)) > 0:
                    saved_parts.append("可见评论（独立展示）")
                if saved_parts:
                    notes.append(f"已保存{'、'.join(saved_parts)}。")
                else:
                    notes.append("已保存帖子快照。")
                if "x_browser_card" in missing:
                    notes.append("未打开详情页，暂未采集评论和后续回复。")
            else:
                notes.append(
                    "已保存帖子快照。"
                    if "x_browser_detail" in missing
                    else "已保存卡片快照；未打开详情页，暂未采集评论和后续回复。"
                )
            if "x_main_truncated" in missing:
                notes.append("主帖可能尚未完全展开。")
            if "x_video_not_downloaded" in missing:
                if int(snap.get("video_poster_saved", 0)) > 0:
                    notes.append("视频仅保存封面，原视频请打开原帖观看。")
                else:
                    notes.append("原视频未下载，请打开原帖观看。")
            if "x_images_partial" in missing:
                notes.append("部分配图暂未取得。")
            if "x_payload_truncated" in missing:
                notes.append("内容超出单包上限，部分内容已裁剪。")
            result["coverage_note"] = " ".join(notes)
            result["post_author"] = r["author"]
        elif BROWSER_POST in missing:
            result["coverage_note"] = "仅保存当时已展开的帖子文字。引用帖、评论和媒体请看原帖。"
            result["post_author"] = r["author"]
        elif BROWSER_PAGE in missing:
            result["coverage_note"] = "已剪藏浏览时可见的正文。图片、附件和未加载内容请看原网页。"
        if quality and (quality[0] in ("partial", "failed") or quality[1] in ("partial", "failed")):
            result.update(
                status="needs_content", label="正文获取不完整", tone="amber",
                message="当前保存的内容有缺口。可以重新获取原文；取得完整正文后再整理摘要。",
                action="refetch", action_label="重新获取原文",
            )
        if latest and (latest.get("idempotency_key") or "").startswith("acquisition-pending:"):
            result.update(
                status="working", label="正在检查获取结果", tone="blue",
                message="正文已保存，获取助手正在检查内容；完成后会自动整理要点。",
                action="read", action_label="先阅读原文",
            )
        if (
            not capture_id
            and latest
            and latest["state"] in ("processing", "probing", "metadata_saved", "content_saved")
        ):
            result.update(
                status="working",
                label="来源更新中",
                tone="blue",
                action="read",
                message="本次获取尚未结束。已经保存的版本可以继续阅读，更新结果会自动显示。",
            )
    elif latest:
        _capture_status(result, latest, r["platform"])
    elif cid and conn.execute(
        "SELECT 1 FROM captures WHERE capture_id=? AND adapter='browser_clip' "
        "AND coverage_mode='metadata_only' AND access_state='client_required'", (cid,)
    ).fetchone():
        result.update(
            status="needs_content", label="已收链接 · 待补正文", tone="amber",
            message="打开原帖并展开全文，再用扩展保存可见文字。也可以在这里尝试获取公开文字。",
            action="retry_public_post", action_label="重新获取公开文字",
        )
    if readable and latest and not capture_id:
        cap = conn.execute("SELECT captured_at FROM captures WHERE capture_id=?", (cid,)).fetchone()
        try:
            started = datetime.fromisoformat(latest["created_at"].replace("Z", "+00:00"))
            saved = datetime.fromisoformat(cap[0].replace("Z", "+00:00"))
            newer = started > saved
        except (ValueError, TypeError):
            newer = False
        if newer and latest["state"] not in ("completed", "cancelled", "queued"):
            _capture_status(result, latest, r["platform"])
            result["message"] = "已经保存的版本可以继续阅读。" + result["message"]
            result["label"] = "更新中 · " + result["label"]
    if result["status"] in ("needs_ai", "needs_worker"):
        result["label"] = "摘要等待 AI 设置" if result["status"] == "needs_ai" else "摘要等待启动"
        result["tone"] = "amber"
    if result.get("coverage_note"):
        result["message"] += result["coverage_note"]
    result["steps"] = [
        {"label": "保存链接", "state": "done"},
        {"label": "获取正文", "state": "done" if readable else "current"},
        {"label": "提炼要点", "state": "done" if summary else "current" if readable else "pending"},
    ]
    for p in brief.points:
        ms, ord_ = point_position(p)
        doc = None
        source_doc_id = point_doc_id(p)
        if cid and source_doc_id:
            doc = conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id=? AND doc_id=? "
                "AND (derivation_id IS NULL OR derivation_id IN "
                "(SELECT derivation_id FROM derived_sets WHERE capture_id=? "
                "AND kind='extraction' AND is_current=1)) LIMIT 1",
                (cid, source_doc_id, cid),
            ).fetchone()
        elif cid and ms is not None:
            doc = conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id=? AND start_ms IS NOT NULL "
                "AND start_ms<=? AND (derivation_id IS NULL OR derivation_id IN "
                "(SELECT derivation_id FROM derived_sets WHERE capture_id=? "
                "AND kind='extraction' AND is_current=1)) "
                "ORDER BY start_ms DESC, ord DESC LIMIT 1",
                (cid, ms, cid),
            ).fetchone()
        elif cid and ord_ is not None:
            doc = conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id=? AND ord=? "
                "AND (derivation_id IS NULL OR derivation_id IN "
                "(SELECT derivation_id FROM derived_sets WHERE capture_id=? "
                "AND kind='extraction' AND is_current=1)) LIMIT 1",
                (cid, ord_, cid),
            ).fetchone()
        href = f"/read/{rid}?capture={cid}" if cid else f"/resource/{rid}"
        if doc:
            href += f"&focus={doc['doc_id']}#rd-{doc['doc_id']}"
        result["points"].append({"text": p, "href": href, "located": doc is not None})
    return result


def list_experiences(
    conn: sqlite3.Connection,
    service: Any,
    *,
    limit: int = 50,
    offset: int = 0,
    include_image: bool = True,
    worker_running: bool = False,
    paused: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    from siftark.catalog.visibility import visible_where

    vis = visible_where("r")
    total = int(
        conn.execute(
            "SELECT COUNT(*) FROM resources r LEFT JOIN resource_user_state s "
            f"ON s.resource_id=r.resource_id WHERE s.removed_at IS NULL AND {vis}"
        ).fetchone()[0]
    )
    rows = conn.execute(
        "SELECT r.resource_id FROM resources r LEFT JOIN resource_user_state s "
        f"ON s.resource_id=r.resource_id WHERE s.removed_at IS NULL AND {vis} "
        "ORDER BY r.created_at DESC, r.resource_id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    page = [row["resource_id"] for row in rows]
    selections = select_captures(conn, page, library_root=service.cfg.library_root)
    return [
        resource_experience(
            conn,
            service,
            rid,
            page_selections=selections,
            include_image=include_image,
            worker_running=worker_running,
            paused=paused,
        )
        for rid in page
    ], total
