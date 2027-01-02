"""Private, line-delimited JSON from the Rust process. No listening socket."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stdout, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal, TextIO
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, validate_call

from siftark.agent import store
from siftark.agent.routing import ChoiceError, bind
from siftark.application import collection, connections, inbox, intake
from siftark.application.appearance import Theme, update_appearance
from siftark.application.experience import (
    ai_wait_reason,
    cached_local_asr_ready,
    count_active_tasks,
    invalidate_local_asr_cache,
)
from siftark.application.exporting import ExportIn, export_payload
from siftark.application.mcp_config import build_mcp_config
from siftark.application.scopes import agent_context
from siftark.application.settings import StaleSettings, set_working_limits
from siftark.application.workspace import Workspace
from siftark.contracts.import_formats import IMPORT_SUFFIXES
from siftark.desktop import browser, study, views
from siftark.desktop.browser_link import RegistrationError
from siftark.i18n import DEFAULT_LOCALE, current_locale, normalize_locale, tr, use_locale
from siftark.identity.types import known_platforms
from siftark.plugins import get_plugins, get_vault_provider, iter_browser_clients
from siftark.policy.chat import Label, ModelSpec, Selection
from siftark.policy.secrets import default_secrets_dir
from siftark.search.embedder_factory import reset_embedder
from siftark.search.embeddings import download_embeddings as _download_embeddings
from siftark.search.embeddings import embedding_cache_status
from siftark.service import ClipService, LibraryConfig, organize, progress, topics
from siftark.service.capture_select import UnknownCapture
from siftark.service.subscriptions import SubscriptionError
from siftark.service.summary_requests import request_manual_summary
from siftark.service.user_config import load_user_config, save_user_config


class Request(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: int = Field(ge=1)
    op: str
    args: dict


class Notice(Exception):
    """A message intended to appear in the window without further details."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        fatal: bool = False,
        sample_partial: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.fatal = fatal
        self.sample_partial = sample_partial


def _en_service_message(raw: str, fallback_en: str) -> str:
    """Translate known Chinese service messages when running in en-US."""
    if current_locale() != "en-US":
        return raw
    if not raw:
        return fallback_en
    if not any("\u4e00" <= ch <= "\u9fff" for ch in raw):
        return raw
    exact = {
        "保存的原文无法完整读取，请重新获取或导入原文。": (
            "Saved source text could not be read cleanly. Please refetch or re-import."
        ),
        "这个版本不存在。": "This snapshot does not exist.",
        "这张图片只保留了原图，尚无可用于文字摘要的正文。": (
            "This image item only stores the original image and has no text to summarize."
        ),
        "尚未取得正文，请先获取内容或导入文件。": (
            "No readable text yet. Fetch content or import a file first."
        ),
        "已经在整理，完成后会自动更新。": (
            "Already summarizing. It will update automatically when finished."
        ),
        "已安排重新整理。已有正文可以继续阅读。": (
            "Summary queued. You can keep reading the saved text."
        ),
        "仍未取得公开文字。你可以打开原帖，用扩展保存可见文字。": (
            "Public text is still unavailable. Open the original post and clip it "
            "with the extension."
        ),
        "已补存原帖文字。": "Saved post text.",
        "转写设置已被其他操作修改，请刷新后重试。": (
            "Transcription settings were changed elsewhere. Refresh and try again."
        ),
        "自动本地转写仅支持本机回环地址，请先检查转写服务配置。": (
            "Automatic local transcription requires a loopback endpoint. Check ASR settings."
        ),
        "开启自动本地转写前，请至少勾选一个平台或允许处理本地导入。": (
            "Select at least one platform or allow local imports before enabling "
            "auto transcription."
        ),
        "允许自动处理在线平台视频时，需要明确确认允许联网获取音频。": (
            "Confirm allowing audio downloads before enabling automatic online "
            "video transcription."
        ),
        "时长上限须在 1 到 360 分钟之间。": "Maximum duration must be between 1 and 360 minutes.",
        "本地转写服务地址仅支持本机回环地址（127.0.0.1 / localhost / ::1）。": (
            "Local transcription endpoint must be a loopback address (127.0.0.1 / localhost / ::1)."
        ),
        "请取消解除绑定后再填写新密钥。": (
            "Uncheck Unbind Key before entering a new API key."
        ),
        "密钥格式无效或无法写入本机凭证目录。": (
            "Invalid API key format or unable to write to the local secrets directory."
        ),
        "体验库目录不能是符号链接。": "The sample library folder cannot be a symbolic link.",
        "体验库需要独立目录。": "The sample library requires a separate folder.",
        "体验库目录已有其他内容。": "The sample library folder already contains other files.",
        "体验库目录已有未完成的内容，可在重试时重置该目录。": (
            "The sample library folder has incomplete files. You can reset it and try again."
        ),
    }
    if raw in exact:
        return exact[raw]
    if "正忙" in raw or "正在" in raw:
        return "This task is already in progress."
    if "已加入" in raw or "已安排" in raw or "已重新" in raw or "重试" in raw:
        return "Retry queued."
    if "完成" in raw or "修复" in raw or "无需" in raw:
        return fallback_en
    return fallback_en


def _is_in_secrets_root(resolved: Path) -> bool:
    for candidate in (Path.home() / ".secrets", default_secrets_dir()):
        try:
            if resolved.is_relative_to(candidate.expanduser().resolve()):
                return True
        except OSError:
            continue
    return False


def capture(
    workspace: Workspace,
    url: str,
    note: str,
    intent: Literal["page", "site_entry", "report"],
    file: str | None,
    platform: str | None = None,
) -> dict:
    service = workspace.service
    if platform is not None and platform not in known_platforms():
        raise Notice(tr("暂不支持指定的平台标识。", "The specified platform is not supported."))
    if workspace.sample and not file and intent != "site_entry":
        raise Notice(
            tr(
                "体验库不获取外部网页。可登记网站入口或导入本地文件。",
                "Sample library does not fetch external webpages. "
                "Save a site entry or import a local file instead.",
            )
        )
    if file:
        path = Path(file).expanduser()
        if not path.is_absolute() or _is_in_secrets_root(path.resolve()):
            raise Notice(tr("无法导入此文件。", "This file cannot be imported."))
        suffix = path.suffix.lower()
        if not path.is_file():
            raise Notice(
                tr("找不到这个文件，请重新选择。", "File not found. Please select another file.")
            )
        if suffix in IMPORT_SUFFIXES["image"]:
            status, receipt = intake.import_image_payload(service, path, url or None, note)
        elif suffix in IMPORT_SUFFIXES["video"]:
            status, receipt = intake.import_video_payload(service, path, url, note, platform)
        else:
            status, receipt = intake.import_file_payload(service, path, url, note)
    else:
        status, receipt = intake.capture_payload(
            service, intake.CaptureIn(url=url, note=note, intent=intent)
        )
    if status >= 400:
        raise Notice(
            _en_service_message(
                str(receipt["error"]["next_action"]),
                "Could not save this item. Please check the input and try again.",
            )
        )
    queued_bg_capture = False
    if not workspace.sample and receipt.get("job_id"):
        from siftark.service.video_intake import is_bg_capture_job

        with service.catalog_connection() as db:
            queued_bg_capture = is_bg_capture_job(db, str(receipt["job_id"]))
    if queued_bg_capture:
        workspace.stages.kick_capture()
    workspace.stages.kick()
    auto_tx = None
    if (
        not workspace.sample
        and not receipt.get("duplicate")
        and receipt.get("state") == "awaiting_deep_read"
    ):
        from siftark.application.capabilities.actions import maybe_enqueue_auto_transcription

        duration_s: float | None = None
        cid = receipt.get("capture_id")
        if cid:
            meta_candidates = [
                service.cfg.library_root / "cache" / "media-meta" / f"{cid}.json",
                service.cfg.library_root
                / "objects"
                / receipt["resource_id"]
                / "captures"
                / cid
                / "provenance.json",
            ]
            for meta_path in meta_candidates:
                if meta_path.is_file():
                    try:
                        prov = json.loads(meta_path.read_text(encoding="utf-8"))
                        if (
                            isinstance(prov.get("duration_s"), (int, float))
                            and not isinstance(prov.get("duration_s"), bool)
                            and prov["duration_s"] > 0
                        ):
                            duration_s = float(prov["duration_s"])
                            break
                    except (OSError, ValueError):
                        pass
        auto_tx = maybe_enqueue_auto_transcription(
            service,
            resource_id=receipt["resource_id"],
            capture_id=cid,
            source_job_id=receipt.get("job_id"),
            is_import=bool(file),
            duration_seconds=duration_s,
        )
        if auto_tx is not None:
            workspace.asr_loop.kick()
    # The reader presents the detailed recovery action for this exact resource.
    # Keep workflow commands and error codes out of a user's confirmation.
    if receipt.get("reused"):
        message = tr("这个网站已在收藏中。", "This site is already in your library.")
    elif receipt.get("duplicate") and not file:
        message = tr("这条链接已在收藏中。", "This link is already in your library.")
    elif receipt.get("save_intent") == "site_entry":
        message = tr("已保存网站入口。", "Site bookmark saved.")
    elif receipt["state"] == "completed":
        message = (
            tr("文件已保存到收藏。", "File saved to your library.")
            if file
            else tr("已保存到收藏。", "Saved to your library.")
        )
    elif queued_bg_capture:
        message = tr(
            "已加入后台解析队列，正在获取视频信息。",
            "Queued in the background to fetch video metadata.",
        )
    elif auto_tx is not None:
        message = tr(
            "已保存媒体，并按自动本地转写设置加入队列。",
            "Media saved and queued for automatic local transcription.",
        )
    elif receipt["state"] == "awaiting_deep_read":
        message = tr(
            "已保存媒体。转写和画面分析需另行授权。",
            "Media saved. Transcription and visual analysis require separate approval.",
        )
    else:
        message = tr(
            "已保留收藏记录，请查看下方的处理结果。",
            "Item recorded. Check the processing status below.",
        )
    out = {
        "id": receipt["resource_id"],
        "capture_id": receipt.get("capture_id"),
        "job_id": receipt.get("job_id"),
        "state": receipt["state"],
        "message": message,
    }
    if queued_bg_capture:
        out["queued_capture"] = True
    return out


def collect_link(workspace: Workspace, url: inbox.Address) -> dict:
    """Check again under the intake lock. A stale selection cannot reclassify a saved page."""
    row = collection.check_links(workspace, [url])[0]
    if row["status"] == "attention":
        return {"id": row["id"], "state": "attention", "message": row["result"]}
    if row["status"] == "saved":
        return {
            "id": row["id"],
            "state": "duplicate",
            "message": tr("已在收藏中。", "Already in your library."),
        }
    if row["status"] in {"invalid", "removed"}:
        raise Notice(
            tr(
                "请检查公开链接或原来的移除状态。",
                "Check that the public URL is valid or restore the removed item.",
            )
        )
    if workspace.sample and row["status"] == "short":
        raise Notice(
            tr(
                "短链接需在完整版中展开。",
                "Short links can only be expanded in your main library.",
            )
        )
    receipt = capture(workspace, url, "", "site_entry" if workspace.sample else "page", None)
    if receipt["state"] != "completed":
        receipt["message"] = collection.capture_notice(receipt["state"])
    elif row["status"] == "file" and not workspace.sample:
        receipt["message"] = tr("已登记文件链接。", "File link registered.")
    return receipt


def ask(
    workspace: Workspace,
    question: Annotated[str, Field(max_length=4000)],
    request_id: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{8,80}$")],
    web: bool,
    session: str | None,
    capture: str | None,
    topic: str | None,
    restart: bool = False,
    selection: Selection | None = None,
    focus: dict | None = None,
    local_only: bool = False,
) -> dict:
    if restart and not session:
        raise Notice(
            tr(
                "请先选一段对话，再沿用它的资料范围。",
                "Select a conversation first to reuse its scope.",
            )
        )
    if not question.strip():
        raise Notice(tr("请写下你的问题。", "Please enter your question."))
    from siftark.export.public_text import sanitize_urls_in_text

    clean_question = sanitize_urls_in_text(question.strip(), workspace.service.cfg.library_root)
    if not clean_question.strip():
        raise Notice(tr("请写下你的问题。", "Please enter your question."))
    _, scope, label, sid = agent_context(
        workspace.service, {"session_id": session, "topic": topic, "capture": capture}
    )
    from siftark.application.agent_router import route_local_turn

    local_reply = route_local_turn(
        workspace.service,
        question=question.strip(),
        scope=scope,
        focus=focus,
        session_id=None if restart else sid,
        caller="agent",
    )
    if local_reply is not None:
        return workspace.agent.submit_local(
            question=clean_question,
            scope=scope,
            scope_label=label,
            request_id=request_id,
            reply=local_reply,
            session_id=None if restart else sid,
        )
    if local_only:
        raise Notice(
            tr(
                "当前仅支持本机状态问题，请在输入框选择已配置的模型或打开「AI 与用量」查看配置。",
                "Only local status questions are supported without an AI model. "
                "Select a configured model or open AI & Usage.",
            ),
            code="ai_unconfigured",
        )
    bound = bind(workspace.service.policy, selection, web) if selection else None
    if workspace.service.policy.chat and not bound:
        raise Notice(
            tr("请在输入框选择已配置的模型。", "Select a configured model in the input bar."),
            code="ai_unconfigured",
        )
    if not bound and workspace.agent.model is None and ai_wait_reason(workspace.service):
        raise Notice(
            tr(
                "尚未启用 AI，请打开「AI 与用量」查看配置。",
                "AI is not enabled yet. Open AI & Usage to configure a model.",
            ),
            code="ai_unconfigured",
        )
    return workspace.agent.submit(
        question=clean_question,
        scope=scope,
        scope_label=label,
        request_id=request_id,
        session_id=None if restart else sid,
        web_research=web,
        bound=bound,
    )


def cancel(workspace: Workspace, run: str) -> dict:
    with workspace.service.catalog_connection() as db:
        record = store.run(db, run)
    if record["state"] in store.ACTIVE and record["owner"] != workspace.agent.owner:
        raise Notice(
            tr(
                "这次回答由另一个客户端发起，请在那里停止。",
                "This response was started by another client; stop it from there.",
            )
        )
    return workspace.agent.cancel(run)


def mark(workspace: Workspace, rid: str, field: Literal["read", "pin"], enabled: bool) -> dict:
    with workspace.service.catalog_connection() as db:
        if field == "pin":
            organize.set_pinned(db, rid, enabled)
        else:
            organize.set_read_status(db, rid, "read" if enabled else "unread")
    return {"id": rid}


def annotate(
    workspace: Workspace,
    rid: str,
    capture: str,
    doc: str | None,
    text: Annotated[str, Field(max_length=8000)],
) -> dict:
    if not text.strip():
        raise Notice(tr("写点内容再保存。", "Write a note before saving."))
    workspace.service.annotate_resource(rid, text.strip(), capture_id=capture, doc_id=doc)
    return {"id": rid, "message": tr("笔记已保存", "Note saved")}


def bookmark(workspace: Workspace, capture: str, doc: str) -> dict:
    with workspace.service.catalog_connection() as db, db:
        row = db.execute(
            "SELECT ord FROM documents WHERE doc_id=? AND capture_id=?", (doc, capture)
        ).fetchone()
        if not row:
            raise LookupError(doc)
        progress.save_article_progress(db, capture, doc, row[0])
    return {"message": tr("已记下阅读位置", "Reading position saved")}


def topic(
    workspace: Workspace,
    rid: str | None,
    title: Annotated[str, Field(max_length=200)],
    topic: str | None,
) -> dict:
    # Creating a topic and filing an article must either both succeed or neither.
    with workspace.service.catalog_connection() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not topic:
            if not title.strip():
                raise Notice(tr("请填写专题名称。", "Please enter a topic name."))
            topic = topics.create_topic(db, title=title.strip()).topic_id
        if rid:
            topics.add_member(db, topic, rid)
    return {
        "id": topic,
        "message": (
            tr("已加入专题", "Added to topic") if rid else tr("专题已创建", "Topic created")
        ),
    }


def export(workspace: Workspace, capture: str | None, topic: str | None) -> dict:
    if bool(capture) == bool(topic):
        raise Notice(
            tr("请选择一个版本或一个专题。", "Choose either a single snapshot or a topic.")
        )
    status, result = export_payload(
        workspace.service,
        ExportIn(captures=[capture] if capture else None, topic_id=topic, blocks=True, cite=True),
    )
    if status >= 400:
        raise Notice(result["error"]["next_action"])
    message = tr(
        f"已导出 {result['count']} 条收藏",
        f"Exported {result['count']} item(s)",
    )
    if result["missing_n"]:
        message += tr(
            f"，另有 {result['missing_n']} 项缺失，请查看导出说明。",
            f" ({result['missing_n']} item(s) missing; see export report).",
        )
    return {"message": message, "path": str(workspace.service.cfg.library_root / result["md"])}


def organize_article(
    workspace: Workspace,
    rid: str,
    field: Literal["title", "tag"],
    text: Annotated[str, Field(max_length=300)],
) -> dict:
    with workspace.service.catalog_connection() as db:
        if field == "title":
            organize.set_title_override(db, rid, text.strip() or None)
            return {
                "message": (
                    tr("标题已更新", "Title updated")
                    if text.strip()
                    else tr("已恢复原始标题", "Restored original title")
                )
            }
        if not text.strip():
            raise Notice(tr("请输入要添加的标签。", "Please enter a tag to add."))
        organize.add_tag(db, rid, text.strip())
    return {"message": tr("标签已保存", "Tag saved")}


def translate(workspace: Workspace, capture: str, force_retranslate: bool = False) -> dict:
    result = workspace.request_translation(capture, force_retranslate=force_retranslate)
    if not result["ok"]:
        raise Notice(result["message"])
    return {"message": result["message"]}


def remove_tag(workspace: Workspace, rid: str, tag: str) -> dict:
    cleaned = tag.strip()
    if not cleaned:
        raise Notice(tr("标签不能为空。", "Tag cannot be empty."))
    with workspace.service.catalog_connection() as db:
        organize.remove_tag(db, rid, cleaned)
    return {"id": rid, "message": tr("标签已移除", "Tag removed")}


def update_note(
    workspace: Workspace, note_id: str, body: Annotated[str, Field(max_length=8000)]
) -> dict:
    from siftark.service import notes as notes_svc

    cleaned = body.strip()
    if not cleaned:
        raise Notice(tr("笔记内容不能为空。", "Note cannot be empty."))
    with workspace.service.catalog_connection() as db:
        if not notes_svc.update_note(db, note_id, cleaned):
            raise LookupError(note_id)
    return {"id": note_id, "message": tr("笔记已更新", "Note updated")}


def delete_note(workspace: Workspace, note_id: str) -> dict:
    from siftark.service import notes as notes_svc

    with workspace.service.catalog_connection() as db:
        if not notes_svc.delete_note(db, note_id):
            raise LookupError(note_id)
    return {"id": note_id, "message": tr("笔记已删除", "Note deleted")}


def rename_topic(
    workspace: Workspace, topic_id: str, title: Annotated[str, Field(max_length=200)]
) -> dict:
    cleaned = title.strip()
    if not cleaned:
        raise Notice(tr("专题名称不能为空。", "Topic name cannot be empty."))
    with workspace.service.catalog_connection() as db, db:
        topics.rename_topic(db, topic_id, cleaned)
    return {"id": topic_id, "message": tr("专题名称已更新", "Topic renamed")}


def delete_topic(workspace: Workspace, topic_id: str) -> dict:
    with workspace.service.catalog_connection() as db, db:
        topics.delete_topic(db, topic_id)
    return {"id": topic_id, "message": tr("专题已删除", "Topic deleted")}


def remove_topic_member(workspace: Workspace, topic_id: str, rid: str) -> dict:
    with workspace.service.catalog_connection() as db, db:
        topics.remove_member(db, topic_id, rid)
    return {"id": topic_id, "rid": rid, "message": tr("已移出专题", "Removed from topic")}


def remove_resource(workspace: Workspace, rid: str) -> dict:
    with workspace.service.catalog_connection() as db:
        organize.soft_remove(db, rid)
    return {
        "id": rid,
        "message": tr(
            "已移出收藏（可在需要时恢复）",
            "Removed from library (can be restored anytime)",
        ),
    }


def restore_resource(workspace: Workspace, rid: str) -> dict:
    with workspace.service.catalog_connection() as db:
        organize.restore(db, rid)
    return {"id": rid, "message": tr("已恢复收藏", "Item restored")}


def delete_provider(workspace: Workspace, version: str, pid: str) -> dict:
    return connections.delete_provider(workspace.service, version, pid)


def delete_model(workspace: Workspace, version: str, pid: str, mid: str) -> dict:
    return connections.delete_model(workspace.service, version, pid, mid)


def save_model_price(
    workspace: Workspace,
    provider: str,
    model: str,
    currency: Literal["USD", "CNY"],
    input_per_million: str | None = None,
    output_per_million: str | None = None,
    cache_per_million: str | None = None,
) -> dict:
    if workspace.sample:
        raise Notice(
            tr(
                "体验库未接入云端模型，无法保存单价。",
                "Cloud models are disabled in the sample library; pricing cannot be saved.",
            )
        )
    try:
        return connections.save_model_price(
            workspace.service,
            provider=provider,
            model=model,
            currency=currency,
            input_per_million=input_per_million or None,
            output_per_million=output_per_million or None,
            cache_per_million=cache_per_million or None,
        )
    except ValueError as exc:
        raise Notice(_en_service_message(str(exc), "Invalid pricing input.")) from None


def search_settings(workspace: Workspace) -> dict:
    return connections.load_search_settings(workspace.service)


def save_search_settings(
    workspace: Workspace,
    provider: str = "",
    searxng_url: str = "",
    api_key: SecretStr | None = None,
    env_var: str = "",
    clear_key: bool = False,
) -> dict:
    if workspace.sample:
        raise Notice(
            tr(
                "体验库无法修改搜索设置。",
                "Search settings cannot be changed in the sample library.",
            )
        )
    return connections.save_search_settings(
        workspace.service,
        provider=provider,
        searxng_url=searxng_url,
        api_key=api_key,
        env_var=env_var,
        clear_key=clear_key,
    )


def save_asr_endpoint(
    workspace: Workspace,
    endpoint: str,
    api_key: SecretStr | None = None,
    unbind_key: bool = False,
    expected_revision: int | None = None,
) -> dict:
    from siftark.application.transcription_settings import save_asr_endpoint as _save_ep

    if workspace.sample:
        raise Notice(
            tr(
                "体验库无法修改转写服务地址。",
                "Transcription endpoint cannot be changed in the sample library.",
            )
        )
    try:
        res = _save_ep(
            workspace.service,
            endpoint=endpoint,
            api_key=api_key,
            unbind_key=unbind_key,
            expected_revision=expected_revision,
        )
        invalidate_local_asr_cache()
        return res
    except ValueError as exc:
        raise Notice(
            _en_service_message(str(exc), "Could not save transcription endpoint.")
        ) from None


def create_backup(workspace: Workspace, dest: str) -> dict:
    from siftark.service.backup import create_backup as _create_backup

    if workspace.sample:
        raise Notice(tr("体验库不需要备份。", "The sample library does not need backups."))
    raw = dest.strip()
    if not raw:
        raise Notice(tr("请选择备份保存位置。", "Choose a backup destination folder."))
    target = Path(raw).expanduser()
    if not target.is_absolute() or target.is_symlink():
        raise Notice(
            tr("备份路径必须为有效绝对路径。", "Backup path must be a valid absolute path.")
        )
    resolved = target.resolve()
    if _is_in_secrets_root(resolved):
        raise Notice(
            tr("不能备份到凭证目录。", "Cannot back up into the secrets directory.")
        )
    if not workspace.intake_lock.acquire(blocking=False):
        raise Notice(
            tr(
                "有一条内容正在获取，请稍后再试。",
                "Another item is currently being captured. Please try backing up shortly.",
            )
        )
    runner_paused = False
    asr_paused = False
    try:
        runner_paused = True
        if not workspace.runner.pause_and_drain():
            raise Notice(
                tr(
                    "当前有后台任务正在执行，请稍后再备份。",
                    "Background tasks are still running. Please try backing up again shortly.",
                )
            )
        asr_paused = True
        if not workspace.asr_loop.pause_and_drain():
            raise Notice(
                tr(
                    "本地转写任务尚未暂停，请稍后再备份。",
                    "Local transcription is still running. Please try backing up again shortly.",
                )
            )
        workspace.reading_index.close()
        close_ro = getattr(workspace.stages, "close_ro", None)
        if callable(close_ro):
            close_ro()
        close_check_updates_connection(workspace)
        workspace.service.close_search_connections()
        result = _create_backup(workspace.service, resolved)
    finally:
        if asr_paused:
            workspace.asr_loop.resume()
        if runner_paused:
            workspace.runner.resume()
        workspace.intake_lock.release()
    if not result.ok:
        detail = (
            _en_service_message(
                str(result.error),
                "Check destination permissions and free disk space.",
            )
            if result.error
            else tr(
                "请检查目标目录权限与空间。",
                "Check destination permissions and free disk space.",
            )
        )
        raise Notice(tr(f"备份未完成：{detail}", f"Backup did not complete: {detail}"))
    return {
        "ok": True,
        "path": str(resolved),
        "backup_id": result.backup_id,
        "message": tr(
            f"已完成本地备份：{resolved.name}",
            f"Local backup completed: {resolved.name}",
        ),
    }


def verify_backup(workspace: Workspace, backup_dir: str) -> dict:
    from siftark.service.backup import restore_check

    del workspace
    raw = backup_dir.strip()
    target = Path(raw).expanduser()
    if not raw or not target.is_absolute() or target.is_symlink():
        raise Notice(tr("请选择有效的备份目录。", "Choose a valid backup directory."))
    resolved = target.resolve()
    if _is_in_secrets_root(resolved):
        raise Notice(tr("不能校验凭证目录。", "Cannot verify the secrets directory."))
    check = restore_check(resolved)
    if check.ok:
        msg = tr(
            "备份校验通过，可安全恢复到新目录。",
            "Backup verified and ready to restore to a new folder.",
        )
    else:
        sep = "; " if current_locale() == "en-US" else "；"
        errs = sep.join(
            _en_service_message(str(e), "Backup files are missing or corrupted.")
            for e in check.errors
        )
        msg = tr(
            f"备份校验未通过：{errs or '文件损坏或不完整。'}",
            f"Backup verification failed: {errs or 'Files are missing or corrupted.'}",
        )
    return {
        "ok": bool(check.ok),
        "counts_match": bool(getattr(check, "counts_match", False)),
        "message": msg,
    }


def restore_backup_cmd(workspace: Workspace, backup_dir: str, target: str) -> dict:
    from siftark.service.backup import restore_backup as _restore_backup

    if workspace.sample:
        raise Notice(
            tr(
                "请先切回正式资料库后再执行恢复。",
                "Switch back to your main library before restoring a backup.",
            )
        )
    src = Path(backup_dir.strip()).expanduser()
    dst = Path(target.strip()).expanduser()
    if not src.is_absolute() or not dst.is_absolute() or src.is_symlink() or dst.is_symlink():
        raise Notice(
            tr(
                "备份目录和恢复目标都必须为有效绝对路径。",
                "Both the backup folder and restore target must be valid absolute paths.",
            )
        )
    src_r, dst_r = src.resolve(), dst.resolve()
    if _is_in_secrets_root(src_r) or _is_in_secrets_root(dst_r):
        raise Notice(tr("不能操作凭证目录。", "Cannot operate on the secrets directory."))
    current_root = workspace.service.cfg.library_root.resolve()
    if dst_r == current_root or dst_r.is_relative_to(current_root):
        raise Notice(
            tr(
                "请恢复到一个全新的空文件夹，不要覆盖当前资料库。",
                "Restore into a new empty folder instead of overwriting the active library.",
            )
        )
    if dst_r == Path.home().resolve() or dst_r == Path(dst_r.anchor):
        raise Notice(
            tr(
                "不能将主目录或磁盘根目录作为恢复目标。",
                "Cannot restore directly into your home folder or disk root.",
            )
        )
    try:
        check = _restore_backup(src_r, dst_r)
    except (OSError, ValueError) as exc:
        detail = _en_service_message(str(exc), "Check the backup and target folder.")
        raise Notice(tr(f"恢复失败：{detail}", f"Restore failed: {detail}")) from None
    if not check.ok:
        sep = "; " if current_locale() == "en-US" else "；"
        errs = sep.join(
            _en_service_message(str(e), "Check the backup and target folder.")
            for e in check.errors
        )
        raise Notice(
            tr(
                f"恢复失败：{errs or '请检查备份与目标目录。'}",
                f"Restore failed: {errs or 'Check the backup and target folder.'}",
            )
        )
    return {
        "ok": True,
        "path": str(dst_r),
        "message": tr(
            "已恢复到新目录。可以在「资料库目录」中选择它并切换过去。",
            "Restored into the new folder. Select it under Library Folder to switch.",
        ),
    }


def summarize(workspace: Workspace, capture: str, fresh: bool) -> dict:
    if ai_wait_reason(workspace.service):
        raise Notice(
            tr(
                "请打开「AI 与用量」查看文本处理设置。",
                "Open AI & Usage to review your text processing settings.",
            )
        )
    with workspace.service.catalog_connection() as db:
        result = request_manual_summary(
            db, workspace.service.cfg.library_root, capture, fresh=fresh
        )
    if not result.job_id:
        raise Notice(
            _en_service_message(result.message, "Could not start summary for this snapshot.")
        )
    workspace.stages.kick()
    return {
        "message": _en_service_message(
            result.message, "Summary queued. You can keep reading the saved text."
        )
    }


def preview_image_repair(workspace: Workspace, rid: str, capture: str | None = None) -> dict:
    from siftark.service.article_repair import preview_image_repair as _preview

    with workspace.service.catalog_connection() as db:
        res = _preview(db, workspace.service.cfg.library_root, rid, capture)
    return {
        "resource_id": res.resource_id,
        "capture_id": res.capture_id,
        "platform": res.platform,
        "discovered_images": res.discovered_images,
        "saved_images": res.saved_images,
        "missing_images": res.missing_images,
        "can_repair": res.can_repair,
        "reason": res.reason,
    }


def repair_images(workspace: Workspace, rid: str, capture: str | None = None) -> dict:
    from siftark.service.article_repair import repair_article_images

    outcome = repair_article_images(workspace.service, rid, expected_capture_id=capture)
    if outcome.status == "repaired":
        workspace.stages.kick()
    elif outcome.status in ("rejected", "skipped"):
        raise Notice(
            _en_service_message(
                outcome.message, "Images could not be repaired for this snapshot."
            )
        )
    return {
        "id": rid,
        "status": outcome.status,
        "capture": outcome.new_capture_id,
        "saved_images": outcome.saved_images,
        "failed_images": outcome.failed_images,
        "message": _en_service_message(
            outcome.message,
            f"Image repair finished ({outcome.saved_images} saved).",
        ),
    }


def retry(workspace: Workspace, rid: str, *, refetch: bool = False) -> dict:
    if refetch:
        if not workspace.prepare_refetch(rid):
            raise Notice(
                tr("正在获取内容，请稍候。", "Content is already being fetched. Please wait.")
            )
        result = workspace.service.refetch(rid)
    else:
        result = workspace.service.retry_resource(rid)
    if not result.ok:
        raise Notice(_en_service_message(result.message, "Could not retry this item."))
    workspace.stages.kick()
    return {
        "id": rid,
        "message": _en_service_message(result.message, "Retry queued."),
    }


def set_theme(workspace: Workspace, theme: Theme) -> dict:
    try:
        update_appearance(workspace.service.cfg.library_root, theme=theme, timeout=0)
    except OSError:
        raise Notice(
            tr(
                "外观设置未保存，请稍后再试。",
                "Appearance setting could not be saved. Please try again.",
            )
        ) from None
    return {"theme": theme}


def set_language(workspace: Workspace, language: str) -> dict:
    norm = normalize_locale(language)
    try:
        save_user_config({"ui_language": norm})
    except (OSError, ValueError) as exc:
        raise Notice(
            tr(
                f"语言设置未保存：{exc}",
                f"Language setting could not be saved: {exc}",
            )
        ) from None
    workspace.locale = norm
    return {"ui_language": norm}


def save_provider(
    workspace: Workspace,
    version: str,
    pid: str,
    name: Label,
    url: str,
    key: SecretStr,
    enabled: bool,
    unbind: bool = False,
    allow_local_http: bool = False,
) -> dict:
    return connections.save_provider(
        workspace.service,
        version,
        pid,
        name,
        url,
        key,
        enabled,
        unbind,
        allow_local_http=allow_local_http,
    )


def save_model(workspace: Workspace, version: str, pid: str, mid: str, spec: ModelSpec) -> dict:
    return connections.save_model(workspace.service, version, pid, mid, spec)


def select_default(workspace: Workspace, version: str, mid: str, background: bool) -> dict:
    result = connections.select_default(workspace.service, version, mid, background)
    if background:
        workspace.stages.kick()
    return result


def save_rules(
    workspace: Workspace, version: str, cloud: bool, web: bool, notes: bool, calc: bool
) -> dict:
    result = connections.save_rules(workspace.service, version, cloud, web, notes, calc)
    workspace.stages.kick()
    return result


def test_connection(workspace: Workspace, version: str, mid: str, confirmed: bool) -> dict:
    return connections.test_connection(workspace.service, version, mid, confirmed)


def save_limits(
    workspace: Workspace, max_model_calls: int, max_tool_calls: int, request_timeout_s: int
) -> dict:
    if workspace.sample:
        raise Notice(
            tr(
                "体验库未接入云端模型，无法修改设置。",
                "Cloud models are disabled in the sample library; limits cannot be changed.",
            )
        )
    set_working_limits(
        workspace.service,
        max_model_calls=max_model_calls,
        max_tool_calls=max_tool_calls,
        request_timeout_s=request_timeout_s,
    )
    return {
        "message": tr(
            "额度已保存，从下一轮提问开始生效。",
            "Working limits saved. Changes take effect on the next question.",
        )
    }


def capabilities(workspace: Workspace, domain: str | None = None, probe_asr: bool = False) -> dict:
    from siftark.application.capabilities import InteractionContext, build_registry

    return build_registry().invoke(
        "system.capabilities",
        workspace.service,
        InteractionContext(caller="desktop"),
        {"domain": domain, "probe_asr": probe_asr},
    )


def inspect_resource(
    workspace: Workspace,
    rid: str | None = None,
    capture: str | None = None,
    native_id: str | None = None,
    probe_provider: bool = False,
) -> dict:
    from siftark.application.capabilities import InteractionContext, build_registry

    return build_registry().invoke(
        "resources.inspect",
        workspace.service,
        InteractionContext(caller="desktop"),
        {
            "resource_id": rid,
            "capture_id": capture,
            "native_id": native_id,
            "probe_provider": probe_provider,
        },
    )


def transcription_status(
    workspace: Workspace,
    rid: str | None = None,
    capture: str | None = None,
    native_id: str | None = None,
    probe_provider: bool = False,
) -> dict:
    from siftark.application.capabilities import InteractionContext, build_registry

    return build_registry().invoke(
        "video.transcription.status",
        workspace.service,
        InteractionContext(caller="desktop"),
        {
            "resource_id": rid,
            "capture_id": capture,
            "native_id": native_id,
            "probe_provider": probe_provider,
        },
    )


def request_transcription(
    workspace: Workspace,
    rid: str,
    capture: str | None = None,
    keep_audio: bool = False,
    session: str | None = None,
) -> dict:
    from siftark.application.capabilities import (
        InteractionContext,
        request_transcription_action,
    )

    return request_transcription_action(
        workspace.service,
        InteractionContext(caller="desktop", session_id=session),
        resource_id=rid,
        capture_id=capture,
        keep_audio=keep_audio,
    )


def confirm_action(
    workspace: Workspace,
    action_id: str,
    rid: str | None = None,
    capture: str | None = None,
    keep_audio: bool | None = None,
) -> dict:
    from siftark.application.capabilities import InteractionContext
    from siftark.application.capabilities import confirm_action as _confirm

    try:
        result = _confirm(
            workspace.service,
            InteractionContext(caller="desktop_human"),
            action_id=action_id,
            expected_resource_id=rid,
            expected_capture_id=capture,
            keep_audio=keep_audio,
        )
    except (PermissionError, ValueError) as exc:
        raise Notice(str(exc)) from None
    workspace.asr_loop.kick()
    return result


def reject_action(workspace: Workspace, action_id: str) -> dict:
    from siftark.application.capabilities import InteractionContext
    from siftark.application.capabilities import reject_action as _reject

    try:
        return _reject(
            workspace.service,
            InteractionContext(caller="desktop_human"),
            action_id=action_id,
        )
    except (PermissionError, ValueError) as exc:
        raise Notice(str(exc)) from None


def cancel_action(workspace: Workspace, action_id: str) -> dict:
    from siftark.application.capabilities import InteractionContext
    from siftark.application.capabilities import cancel_action as _cancel

    try:
        return _cancel(
            workspace.service,
            InteractionContext(caller="desktop_human"),
            action_id=action_id,
        )
    except (PermissionError, ValueError) as exc:
        raise Notice(str(exc)) from None


def get_action(workspace: Workspace, action_id: str) -> dict:
    from siftark.application.capabilities import get_action as _get

    with workspace.service.catalog_connection() as db:
        return _get(db, action_id)


def pending_actions(workspace: Workspace) -> dict:
    with workspace.service.catalog_connection() as db:
        return {"items": views._pending_action_views(db, workspace)}


def transcription_settings(workspace: Workspace) -> dict:
    from siftark.application.transcription_settings import load_transcription_settings

    return load_transcription_settings(workspace.service)


def save_transcription_settings(
    workspace: Workspace,
    enabled: bool,
    platforms: list[str],
    allow_audio_fetch: bool,
    include_imports: bool,
    keep_audio: bool,
    max_duration_minutes: int | None = None,
    expected_revision: int | None = None,
) -> dict:
    from siftark.application.transcription_settings import save_transcription_settings as _save

    try:
        return _save(
            workspace.service,
            enabled=enabled,
            platforms=platforms,
            allow_audio_fetch=allow_audio_fetch,
            include_imports=include_imports,
            keep_audio=keep_audio,
            max_duration_minutes=max_duration_minutes,
            expected_revision=expected_revision,
        )
    except ValueError as exc:
        raise Notice(
            _en_service_message(str(exc), "Could not save transcription settings.")
        ) from None


def probe_local_asr(workspace: Workspace) -> dict:
    from siftark.application.transcription_settings import probe_transcription_service
    from siftark.service.resource_state import _localized_probe_message

    invalidate_local_asr_cache()
    res = probe_transcription_service(workspace.service)
    if current_locale() == "en-US" and isinstance(res, dict):
        res = {**res, "message": _localized_probe_message(res)}
    return res


def start_local_transcription(
    workspace: Workspace,
    rid: str,
    capture: str | None = None,
) -> dict:
    from siftark.application.capabilities import InteractionContext
    from siftark.application.capabilities.actions import (
        start_local_transcription as _start_local_tx,
    )

    if workspace.sample:
        raise Notice(
            tr(
                "体验库不执行本地转写。",
                "Local transcription is not available in the sample library.",
            )
        )
    result = _start_local_tx(
        workspace.service,
        rid,
        capture,
        ctx=InteractionContext(caller="desktop_human"),
        on_kick=workspace.asr_loop.kick,
    )
    invalidate_local_asr_cache()
    if not result.get("ok"):
        return {
            "ok": False,
            "state": result.get("status") or "not_ready",
            "status_label": "",
            "requires_confirmation": bool(result.get("requires_confirmation")),
            "reason": result.get("reason") or "",
            "message": result.get("message")
            or tr("本地转写服务尚未就绪。", "Local transcription service is not ready yet."),
            "action": None,
            "provider_readiness": result.get("provider_readiness"),
        }
    action_view = None
    aid = result.get("action_id")
    if aid:
        local_ready = cached_local_asr_ready(
            workspace.service.policy, sample=workspace.sample
        )
        with workspace.service.catalog_connection() as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_requests'"
            ).fetchone():
                arow = db.execute(
                    "SELECT * FROM action_requests WHERE action_id=?", (aid,)
                ).fetchone()
                if arow is not None:
                    action_view = views._action_card_view(  # noqa: SLF001
                        db, arow, local_ready=local_ready
                    )
    state = str(result.get("state") or "queued")
    status_label = (
        tr("转写中", "Transcribing")
        if state == "running"
        else tr("待转写", "Queued")
        if state in ("queued", "confirmed")
        else ""
    )
    return {
        "ok": True,
        "state": state,
        "status_label": status_label,
        "action": action_view,
        "action_id": aid,
        "execution_job_id": result.get("execution_job_id"),
        "capture_id": result.get("capture_id"),
    }


def reparse_video(workspace: Workspace, rid: str) -> dict:
    from siftark.service.video_intake import enqueue_video_reparse

    if workspace.sample:
        raise Notice(
            tr("体验库不获取外部网页。", "The sample library does not fetch external webpages.")
        )
    result = enqueue_video_reparse(
        workspace.service, rid, kick=workspace.stages.kick_capture
    )
    state = str(result.get("status") or "")
    queued = bool(result.get("queued_capture"))
    message = (
        tr(
            "已加入后台解析队列，完成后会自动更新内容。",
            "Queued for background re-fetch. Content will update automatically.",
        )
        if state == "queued"
        else tr(
            "该视频已在解析队列中，请稍候。",
            "This video is already queued for re-fetch. Please wait.",
        )
        if state == "already_queued"
        else tr(
            "未能加入解析队列，请确认这条收藏仍存在且为视频。",
            "Could not queue re-fetch. Confirm the item still exists and is a video.",
        )
    )
    return {
        "ok": bool(result.get("ok")),
        "id": rid,
        "queued": queued,
        "queued_capture": queued,
        "job_id": result.get("job_id"),
        "state": state,
        "message": message,
    }


def retry_stage(
    workspace: Workspace,
    rid: str,
    stage: Literal["index", "summarize", "translate", "capture", "asr"],
    capture: str | None = None,
) -> dict:
    from siftark.service.actions import retry_stage as _retry_stage

    if workspace.sample:
        raise Notice(
            tr(
                "体验库不支持重试后台任务。",
                "Background task retries are not supported in the sample library.",
            )
        )
    result = _retry_stage(workspace.service, rid, stage, capture_id=capture)
    ok = bool(result.get("ok") if isinstance(result, dict) else result.ok)
    message = str(result.get("message") if isinstance(result, dict) else result.message)
    if not ok:
        raise Notice(
            _en_service_message(
                message,
                tr("当前阶段暂不能重试。", "This stage cannot be retried right now."),
            )
            or tr("当前阶段暂不能重试。", "This stage cannot be retried right now.")
        )
    if stage == "asr":
        workspace.asr_loop.kick()
    else:
        workspace.stages.kick()
    return {
        "id": rid,
        "stage": stage,
        "capture": capture,
        "message": _en_service_message(message, "Retry queued."),
    }


_BROWSER_CLIP_LABELS_EN: dict[str, str] = {
    "待补正文": "Needs Text",
    "视频": "Video",
    "文件链接": "File Link",
    "链接": "Link",
    "已补原件": "Archived",
    "图文": "Post with Images",
    "帖子": "Post",
    "选段": "Selection",
    "网页正文": "Web Article",
}


def browser_inbox(
    workspace: Workspace,
    section: Literal["all", "bookmarks", "waiting"] = "all",
    page: views.PageNumber = 1,
    client: str | None = None,
) -> dict:
    res = browser.browser_inbox(workspace, section=section, page=page, client=client)
    if current_locale() != "en-US":
        return res
    locale = current_locale()
    plugin_browsers = {b.id: b.localized_display_name(locale) for b in iter_browser_clients()}
    clients = [
        {**c, "name": plugin_browsers.get(c["id"], c.get("name", ""))}
        for c in res.get("clients") or ()
    ]
    listing = dict(res.get("list") or {})
    listing["items"] = [
        {**item, "label": _BROWSER_CLIP_LABELS_EN.get(item.get("label", ""), item.get("label", ""))}
        for item in listing.get("items") or ()
    ]
    return {**res, "clients": clients, "list": listing}


def register_browser(workspace: Workspace, client: str, reconnect: bool = False) -> dict:
    try:
        res = browser.register_browser(workspace, client, reconnect=reconnect)
    except RegistrationError as exc:
        raise Notice(
            _en_service_message(
                str(exc),
                f"Could not register browser extension host for {client}.",
            )
        ) from None
    if current_locale() == "en-US" and isinstance(res, dict) and "message" in res:
        return {
            **res,
            "message": f"Native host registered. Load the Siftark extension in {client}.",
        }
    return res


def register_chrome(workspace: Workspace, reconnect: bool = False) -> dict:
    return register_browser(workspace, "chrome", reconnect)


def retry_public_post(workspace: Workspace, rid: str) -> dict:
    res = browser.retry_public_post(workspace, rid)
    if current_locale() == "en-US" and isinstance(res, dict) and "message" in res:
        return {
            **res,
            "message": _en_service_message(
                str(res["message"]), "Updated post text from public embed."
            ),
        }
    return res


@dataclass
class _CheckUpdatesState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    conn: sqlite3.Connection | None = None
    file_identity: tuple[int, int] | None = None
    last_data_version: int | None = None
    cached_digest: str | None = None
    cached_active_tasks: int = 0
    cached_pending_actions: int = 0
    cached_sample: bool | None = None

    def close(self) -> None:
        with self.lock:
            conn = self.conn
            self.conn = None
            self.file_identity = None
            self.last_data_version = None
        if conn is not None:
            with suppress(sqlite3.Error):
                conn.close()


_UPDATES_STATES_LOCK = threading.Lock()
_UPDATES_STATES: weakref.WeakKeyDictionary[object, _CheckUpdatesState] = (
    weakref.WeakKeyDictionary()
)


def _get_updates_state(workspace: Any) -> tuple[_CheckUpdatesState, bool]:
    """Return ``(state, persistent)``. Falls back cleanly for non-weakrefable test mocks."""
    try:
        weakref.ref(workspace)
    except TypeError:
        return _CheckUpdatesState(), False
    with _UPDATES_STATES_LOCK:
        state = _UPDATES_STATES.get(workspace)
        if state is None:
            state = _CheckUpdatesState()
            _UPDATES_STATES[workspace] = state
            reg = getattr(workspace, "register_close_hook", None)
            if callable(reg):
                reg(state.close)
        return state, True


def close_check_updates_connection(workspace: Any) -> None:
    """Close the persistent read-only ``check_updates`` connection (used before backups/close)."""
    try:
        weakref.ref(workspace)
    except TypeError:
        return
    with _UPDATES_STATES_LOCK:
        state = _UPDATES_STATES.get(workspace)
    if state is not None:
        state.close()


def check_updates(workspace: Workspace, cursor: str | None = None) -> dict:
    """Strictly read-only lightweight change detector with PRAGMA data_version fast-path."""
    catalog_path = workspace.service.cfg.catalog_path
    if not catalog_path.is_file():
        close_check_updates_connection(workspace)
        return {
            "cursor": "empty",
            "changed": bool(cursor is not None and cursor != "" and cursor != "empty"),
            "active_tasks_count": 0,
            "pending_actions_count": 0,
        }

    state, persistent = _get_updates_state(workspace)
    coord = getattr(workspace.service, "_write_coord", None)
    guard_ctx = coord.session_guard() if coord is not None else nullcontext()
    should_kick = False
    is_sample = bool(workspace.sample)
    try:
        with guard_ctx, state.lock:
            try:
                st = catalog_path.stat()
            except OSError:
                old = state.conn
                state.conn = None
                state.file_identity = None
                state.last_data_version = None
                if old is not None:
                    with suppress(sqlite3.Error):
                        old.close()
                return {
                    "cursor": "empty",
                    "changed": bool(cursor is not None and cursor != "" and cursor != "empty"),
                    "active_tasks_count": 0,
                    "pending_actions_count": 0,
                }
            identity = (st.st_dev, st.st_ino)
            if state.conn is None or state.file_identity != identity:
                old = state.conn
                state.conn = None
                state.file_identity = None
                state.last_data_version = None
                if old is not None:
                    with suppress(sqlite3.Error):
                        old.close()
                uri = catalog_path.resolve().as_uri() + "?mode=ro"
                db = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=1.0)
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                state.conn = db
                state.file_identity = identity
            db = state.conn
            assert db is not None
            data_ver = int(db.execute("PRAGMA data_version").fetchone()[0])
            if (
                persistent
                and state.last_data_version == data_ver
                and state.cached_digest is not None
                and state.cached_sample == is_sample
            ):
                digest = state.cached_digest
                changed = bool(cursor is not None and cursor != "" and cursor != digest)
                return {
                    "cursor": digest,
                    "changed": changed,
                    "active_tasks_count": state.cached_active_tasks,
                    "pending_actions_count": state.cached_pending_actions,
                }

            parts: list[object] = []
            for sql in (
                "SELECT count(*), coalesce(max(updated_at), '') FROM jobs",
                "SELECT count(*), coalesce(max(captured_at), ''), coalesce(max(capture_id), '') "
                "FROM captures",
                "SELECT count(*), coalesce(max(created_at), ''), coalesce(max(resource_id), '') "
                "FROM resources",
                "SELECT count(*), coalesce(max(created_at), '') FROM artifacts",
                "SELECT count(*), coalesce(max(coalesce(updated_at, created_at)), ''), "
                "count(*) FILTER (WHERE status='active') FROM user_notes",
                "SELECT count(*), coalesce(max(updated_at), ''), "
                "count(*) FILTER (WHERE removed_at IS NOT NULL), "
                "count(*) FILTER (WHERE title_override IS NOT NULL), "
                "coalesce(sum(length(coalesce(title_override, ''))), 0) FROM resource_user_state",
                "SELECT count(*), coalesce(max(key), '') FROM catalog_meta "
                "WHERE key LIKE 'bg_capture_job:%' OR key LIKE 'browser_delivery:%'",
            ):
                parts.extend(db.execute(sql).fetchone())
            has_actions = (
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_requests'"
                ).fetchone()
                is not None
            )
            pending_actions_count = 0
            if has_actions and not is_sample:
                parts.extend(
                    db.execute(
                        "SELECT count(*), coalesce(max(updated_at), '') FROM action_requests"
                    ).fetchone()
                )
                pending_actions_count = int(
                    db.execute(
                        "SELECT count(*) FROM action_requests WHERE state='pending_confirmation'"
                    ).fetchone()[0]
                )
            if (
                not is_sample
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_events'"
                ).fetchone()
                is not None
            ):
                parts.extend(
                    db.execute(
                        "SELECT count(*), coalesce(max(created_at), '') FROM action_events"
                    ).fetchone()
                )
            active_tasks_count = count_active_tasks(db, sample=is_sample)
            parts.extend((active_tasks_count, pending_actions_count))
            digest = hashlib.sha256(
                json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:24]
            prev_ver = state.last_data_version
            changed = bool(cursor is not None and cursor != "" and cursor != digest)
            should_kick = bool(
                not is_sample and ((prev_ver is not None and data_ver != prev_ver) or changed)
            )
            state.last_data_version = data_ver
            state.cached_digest = digest
            state.cached_active_tasks = active_tasks_count
            state.cached_pending_actions = pending_actions_count
            state.cached_sample = is_sample
    except sqlite3.OperationalError:
        state.close()
        return {
            "cursor": cursor or "unavailable",
            "changed": False,
            "active_tasks_count": 0,
            "pending_actions_count": 0,
        }
    finally:
        if not persistent:
            state.close()
    if should_kick:
        stages = getattr(workspace, "stages", None)
        if stages is not None and hasattr(stages, "kick"):
            stages.kick()
    return {
        "cursor": digest,
        "changed": changed,
        "active_tasks_count": active_tasks_count,
        "pending_actions_count": pending_actions_count,
    }


def vault_page(
    workspace: Workspace,
    rid: str | None = None,
    capture: str | None = None,
    kind: str = "all",
    cursor: str | None = None,
    focus: str | None = None,
) -> dict:
    provider = get_vault_provider()
    if provider is None or provider.vault_page is None:
        raise Notice(tr("未安装外部归档插件。", "External archive plugin is not installed."))
    return provider.vault_page(
        workspace, rid=rid, capture=capture, kind=kind, cursor=cursor, focus=focus
    )


def open_sample_vault(workspace: Workspace, reset_partial: bool = False) -> dict:
    del workspace
    from siftark.desktop.sample import SAMPLE_ROOT, prepare_sample

    target = SAMPLE_ROOT.expanduser().resolve()
    try:
        prepare_sample(target, reset_partial=reset_partial)
    except ValueError as exc:
        raw = str(exc)
        is_partial = "未完成" in raw or "已有其他内容" in raw
        raise Notice(
            _en_service_message(raw, "Could not prepare the sample library folder."),
            sample_partial=is_partial,
        ) from None
    return {
        "root": str(target),
        "sample": True,
        "message": tr("内置示例库已就绪。", "Sample library is ready."),
    }


def _read_catalog_version(catalog_path: Path) -> int:
    uri = catalog_path.resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        db.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
    finally:
        db.close()
    return int(version)


def _looks_like_sample_vault(resolved: Path) -> bool:
    from siftark.desktop.sample import _LEGACY_SAMPLE_MARKER, SAMPLE_MARKER, SAMPLE_ROOT

    try:
        if resolved == SAMPLE_ROOT.expanduser().resolve():
            return True
    except OSError:
        pass
    return (resolved / SAMPLE_MARKER).is_file() or (resolved / _LEGACY_SAMPLE_MARKER).is_file()


def backup_and_upgrade_vault(
    root: Path,
    *,
    persist_config: bool = False,
    is_sample: bool = False,
) -> dict:
    """Create and verify a full snapshot backup BEFORE migrating an older vault."""
    import datetime

    from siftark.catalog.db import migrate
    from siftark.catalog.schema import MIGRATIONS
    from siftark.service.backup import restore_check, snapshot_library

    raw = str(root).strip()
    target = Path(raw).expanduser()
    if not raw or not target.is_absolute() or target.is_symlink():
        raise Notice(
            tr(
                "资料库路径无效，无法执行备份升级。",
                "Library path is invalid; cannot back up and upgrade.",
            )
        )
    resolved = target.resolve()
    home = Path.home().resolve()
    if resolved == home or resolved == Path(resolved.anchor) or _is_in_secrets_root(resolved):
        raise Notice(
            tr(
                "不能对主目录、磁盘根目录或凭证目录执行升级。",
                "Cannot upgrade the home directory, disk root, or secrets directory.",
            )
        )
    catalog_path = resolved / "catalog.sqlite"
    if not catalog_path.exists() or catalog_path.is_symlink() or not catalog_path.is_file():
        raise Notice(
            tr("未找到有效的 catalog.sqlite。", "No valid catalog.sqlite found.")
        )
    effective_sample = bool(is_sample or _looks_like_sample_vault(resolved))
    required = max(MIGRATIONS)
    try:
        version = _read_catalog_version(catalog_path)
    except sqlite3.Error:
        raise Notice(
            tr(
                "资料库已损坏或无法读取，请手动检查后再升级。",
                "The library database is corrupted or unreadable. "
                "Inspect it manually before upgrading.",
            )
        ) from None
    if version == required:
        persisted = False
        if persist_config and not effective_sample:
            try:
                save_user_config({"library_root": str(resolved)})
                persisted = True
            except (OSError, ValueError) as exc:
                raise Notice(
                    tr(f"保存资料库路径失败：{exc}", f"Failed to save library path: {exc}")
                ) from None
        return {
            "ok": True,
            "library_root": str(resolved),
            "from_version": version,
            "to_version": required,
            "backup_dir": "",
            "sample": effective_sample,
            "persisted": persisted,
            "message": tr(
                f"资料库已是最新版本（v{required}）。",
                f"Library is already up to date (v{required}).",
            ),
        }
    if version <= 0 or version > required:
        raise Notice(
            tr(
                f"资料库版本 v{version} 不支持自动升级（需要 1..{required - 1}）。",
                f"Library version v{version} cannot be auto-upgraded (expected 1..{required - 1}).",
            )
        )
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = resolved.parent / f"{resolved.name}-backup-v{version}-{stamp}"
    seq = 1
    while backup_dir.exists():
        backup_dir = resolved.parent / f"{resolved.name}-backup-v{version}-{stamp}-{seq}"
        seq += 1
    if backup_dir.is_relative_to(resolved) or _is_in_secrets_root(backup_dir.resolve()):
        raise Notice(
            tr(
                "无法在安全位置创建升级前备份。",
                "Could not choose a safe location for the pre-upgrade backup.",
            )
        )
    try:
        snap = snapshot_library(resolved, backup_dir)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise Notice(
            tr(
                f"创建升级前备份失败，原资料库未作任何修改：{exc}",
                f"Failed to create pre-upgrade backup; original library was not modified: {exc}",
            )
        ) from None
    if not snap.ok:
        detail = snap.error or tr("快照未完成", "snapshot incomplete")
        raise Notice(
            tr(
                f"创建升级前备份失败，原资料库未作任何修改：{detail}",
                f"Failed to create pre-upgrade backup; original library was not modified: {detail}",
            )
        )
    check = restore_check(backup_dir)
    if not check.ok:
        sep = "; " if current_locale() == "en-US" else "；"
        detail = sep.join(check.errors) or tr("文件损坏或不完整", "files missing or corrupted")
        raise Notice(
            tr(
                f"升级前备份校验未通过（{detail}），原资料库未作任何修改。",
                f"Pre-upgrade backup verification failed ({detail}); "
                "original library was not modified.",
            )
        )
    conn = sqlite3.connect(catalog_path)
    try:
        migrate(conn)
        conn.commit()
        after = int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        conn.rollback()
        raise Notice(
            tr(
                f"升级失败，可用备份恢复（{backup_dir}）：{exc}",
                f"Upgrade failed; restore from backup ({backup_dir}): {exc}",
            )
        ) from None
    finally:
        conn.close()
    if after != required:
        raise Notice(
            tr(
                f"升级后版本异常（v{after}），备份保留在：{backup_dir}",
                f"Unexpected schema version after upgrade (v{after}); backup kept at: {backup_dir}",
            )
        )
    persisted = False
    if persist_config and not effective_sample:
        try:
            save_user_config({"library_root": str(resolved)})
            persisted = True
        except (OSError, ValueError) as exc:
            raise Notice(
                tr(
                    f"已备份至 {backup_dir.name} 并升级到 v{required}，"
                    f"但保存默认资料库路径失败：{exc}",
                    f"Backed up to {backup_dir.name} and upgraded to v{required}, "
                    f"but saving default path failed: {exc}",
                )
            ) from None
    return {
        "ok": True,
        "library_root": str(resolved),
        "from_version": version,
        "to_version": required,
        "backup_dir": str(backup_dir),
        "sample": effective_sample,
        "persisted": persisted,
        "message": tr(
            f"已备份至 {backup_dir.name} 并升级到 v{required}。",
            f"Backed up to {backup_dir.name} and upgraded to v{required}.",
        ),
    }


def _validate_target_vault_schema(resolved: Path) -> dict | None:
    catalog_path = resolved / "catalog.sqlite"
    if not catalog_path.exists():
        return None
    if catalog_path.is_symlink() or not catalog_path.is_file():
        raise Notice(
            tr(
                "目标目录中的 catalog.sqlite 无效，已保留当前资料库。",
                "catalog.sqlite in the target folder is invalid; kept the current library.",
            )
        )
    from siftark.catalog.schema import MIGRATIONS

    required = max(MIGRATIONS)
    try:
        version = _read_catalog_version(catalog_path)
    except sqlite3.Error:
        raise Notice(
            tr(
                "目标资料库已损坏或无法读取，已保留当前资料库。",
                "Target library is corrupted or unreadable; kept the current library.",
            )
        ) from None
    if 0 < version < required:
        is_sample = _looks_like_sample_vault(resolved)
        return {
            "upgrade_required": True,
            "library_root": str(resolved),
            "from_version": version,
            "to_version": required,
            "sample": is_sample,
            "persist_config": not is_sample,
            "message": tr(
                f"目标资料库为版本 v{version}，当前客户端需要 v{required}。"
                "可点击「备份并升级」先生成已校验备份再安全升级。",
                f"Target library uses schema v{version}, while this app requires v{required}. "
                "Click Back Up & Upgrade to create a verified backup first.",
            ),
        }
    if version != required:
        raise Notice(
            tr(
                f"目标资料库为版本 v{version}，当前客户端需要版本 v{required}。"
                "请先备份并核对版本。",
                f"Target library uses schema v{version}, while this app requires v{required}. "
                "Back up and check the app version first.",
            )
        )
    return None


def set_library_root(workspace: Workspace, path: str) -> dict:
    del workspace
    raw = path.strip()
    if not raw:
        raise Notice(tr("请填写有效的资料库路径。", "Please enter a valid library path."))
    target = Path(raw).expanduser()
    if not target.is_absolute():
        raise Notice(
            tr("资料库路径必须为绝对路径。", "Library path must be an absolute path.")
        )
    if target.is_symlink():
        raise Notice(
            tr("资料库路径不能是符号链接。", "Library path cannot be a symbolic link.")
        )
    resolved = target.resolve()
    home = Path.home().resolve()
    if resolved == home or resolved == Path(resolved.anchor):
        raise Notice(
            tr(
                "不能将主目录或磁盘根目录设为资料库，请选择单独的文件夹。",
                "Cannot use your home folder or disk root as a library. Choose a dedicated folder.",
            )
        )
    if _is_in_secrets_root(resolved):
        raise Notice(
            tr("不能将凭证目录设为资料库。", "Cannot use the secrets directory as a library.")
        )
    if resolved.exists() and not resolved.is_dir():
        raise Notice(
            tr("目标路径已存在且不是文件夹。", "Target path already exists and is not a folder.")
        )
    upgrade = _validate_target_vault_schema(resolved)
    if upgrade is not None:
        return upgrade
    try:
        save_user_config({"library_root": str(resolved)})
    except (OSError, ValueError) as exc:
        raise Notice(
            tr(f"保存资料库路径失败：{exc}", f"Failed to save library path: {exc}")
        ) from None
    return {
        "library_root": str(resolved),
        "restart_required": False,
        "message": tr(
            "已切换到新资料库。如路径有变，请到「资料库与 MCP」更新客户端配置。",
            "Switched to the new library. "
            "Update client configs under Library & MCP if the path changed.",
        ),
    }


def mcp_config(workspace: Workspace) -> dict:
    return build_mcp_config(workspace.service.cfg.library_root)


class _EmbeddingJobManager:
    """Dedicated background download/reindex runner isolated from the 2-worker slow pool."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict = {
            "active": False,
            "kind": "",
            "stage": "idle",
            "percent": 0,
            "count": None,
            "error_type": None,
            "cancelled": False,
            "from_download": False,
        }

    @staticmethod
    def _render(raw: dict) -> dict:
        stage = str(raw.get("stage") or "idle")
        kind = str(raw.get("kind") or "")
        count = raw.get("count")
        error_type = raw.get("error_type")
        from_download = bool(raw.get("from_download"))
        error: str | None = None
        if stage == "idle":
            message = ""
        elif stage == "cancelling":
            message = tr("正在取消…", "Cancelling…")
        elif stage == "starting":
            message = tr(
                "正在准备下载本地语义模型（约 1.2 GB）…",
                "Preparing to download local semantic model (~1.2 GB)…",
            )
        elif stage == "downloading":
            message = tr("正在下载模型权重…", "Downloading model weights…")
        elif stage == "finalizing":
            message = tr("正在校验并整理模型文件…", "Verifying and finalizing model files…")
        elif stage == "reindexing":
            message = (
                tr(
                    "模型已下载，正在后台重建语义索引…",
                    "Model downloaded. Rebuilding semantic index in the background…",
                )
                if from_download
                else tr("正在重建本地语义索引…", "Rebuilding local semantic index…")
            )
        elif stage == "done":
            n = int(count or 0)
            message = (
                tr(
                    f"语义模型已就绪，已索引 {n} 段内容。",
                    f"Semantic model ready ({n} segments indexed).",
                )
                if from_download
                else tr(
                    f"语义索引已重建（{n} 段内容）。",
                    f"Semantic index rebuilt ({n} segments).",
                )
            )
        elif stage == "cancelled":
            message = tr("已取消下载语义模型。", "Semantic model download cancelled.")
        elif stage == "error":
            err_tag = str(error_type or "Error")
            if kind == "download" or from_download:
                error = tr(
                    f"下载失败（{err_tag}），当前仍可使用关键词检索。",
                    f"Download failed ({err_tag}). Keyword search remains available.",
                )
            else:
                error = tr(
                    f"重建索引失败（{err_tag}）。",
                    f"Reindexing failed ({err_tag}).",
                )
            message = error
        else:
            message = tr("正在处理本地语义模型…", "Processing local semantic model…")
        return {
            "active": bool(raw.get("active")),
            "kind": kind,
            "stage": stage,
            "percent": int(raw.get("percent") or 0),
            "message": message,
            "error": error,
            "cancelled": bool(raw.get("cancelled")),
            "count": count,
            "error_type": error_type,
        }

    def snapshot(self) -> dict:
        with self._lock:
            raw = dict(self._state)
        return self._render(raw)

    def _update(self, **fields) -> None:
        with self._lock:
            self._state.update(fields)

    def cancel(self) -> dict:
        with self._lock:
            if self._state["active"]:
                self._cancel.set()
                self._state["stage"] = "cancelling"
            raw = dict(self._state)
        return self._render(raw)

    def start_download(self, workspace: Workspace, hf_endpoint: str) -> dict:
        cleaned_ep = _validate_hf_endpoint(hf_endpoint, policy=workspace.service.policy)
        with self._lock:
            if self._state["active"]:
                raw = dict(self._state)
                return self._render(raw)
            self._cancel = threading.Event()
            cancel_ev = self._cancel
            self._state = {
                "active": True,
                "kind": "download",
                "stage": "starting",
                "percent": 5,
                "count": None,
                "error_type": None,
                "cancelled": False,
                "from_download": True,
            }

        def _worker() -> None:
            try:

                def _on_progress(ev: dict) -> None:
                    stage = str(ev.get("stage") or "downloading")
                    pct = {
                        "starting": 10,
                        "downloading": 45,
                        "finalizing": 85,
                        "done": 95,
                        "cancelled": 0,
                    }.get(stage, 50)
                    self._update(stage=stage, percent=pct)

                dl_kwargs: dict[str, Any] = {
                    "progress_callback": _on_progress,
                    "cancel_event": cancel_ev,
                }
                if cleaned_ep:
                    dl_kwargs["hf_endpoint"] = cleaned_ep
                _download_embeddings(**dl_kwargs)
                if cancel_ev.is_set():
                    self._update(
                        active=False,
                        stage="cancelled",
                        percent=0,
                        cancelled=True,
                    )
                    return
                reset_embedder(close_previous=False)
                self._update(
                    kind="reindex",
                    stage="reindexing",
                    percent=96,
                )
                count = _run_reindex_internal(workspace)
                self._update(
                    active=False,
                    stage="done",
                    percent=100,
                    count=count,
                )
            except Exception as exc:  # noqa: BLE001
                if cancel_ev.is_set() or str(exc) == "download_cancelled":
                    self._update(
                        active=False,
                        stage="cancelled",
                        percent=0,
                        cancelled=True,
                    )
                else:
                    self._update(
                        active=False,
                        stage="error",
                        percent=0,
                        error_type=type(exc).__name__,
                    )

        t = threading.Thread(target=_worker, name="siftark-embedding-dl", daemon=True)
        self._thread = t
        t.start()
        return self.snapshot()

    def start_reindex(self, workspace: Workspace) -> dict:
        with self._lock:
            if self._state["active"]:
                raw = dict(self._state)
                return self._render(raw)
            self._cancel = threading.Event()
            self._state = {
                "active": True,
                "kind": "reindex",
                "stage": "reindexing",
                "percent": 20,
                "count": None,
                "error_type": None,
                "cancelled": False,
                "from_download": False,
            }

        def _worker() -> None:
            try:
                count = _run_reindex_internal(workspace)
                self._update(
                    active=False,
                    stage="done",
                    percent=100,
                    count=count,
                )
            except Exception as exc:  # noqa: BLE001
                self._update(
                    active=False,
                    stage="error",
                    percent=0,
                    error_type=type(exc).__name__,
                )

        t = threading.Thread(target=_worker, name="siftark-embedding-idx", daemon=True)
        self._thread = t
        t.start()
        return self.snapshot()


_EMBEDDING_JOBS = _EmbeddingJobManager()


def _validate_hf_endpoint(raw: str, *, policy: Any = None, resolver: Any = None) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise Notice(
            tr(
                "镜像地址必须为公开 https:// 域名（不可包含账号或参数）。",
                "Mirror URL must be a public https:// host without credentials.",
            )
        )
    if parsed.query or parsed.fragment:
        raise Notice(
            tr(
                "镜像地址不可包含查询参数或片段。",
                "Mirror URL cannot include query parameters or fragments.",
            )
        )
    normalized = f"https://{parsed.netloc}{parsed.path.rstrip('/')}"
    from siftark.policy.default import DEFAULT_POLICY_DICT
    from siftark.policy.engine import Policy
    from siftark.policy.network import FETCH_EXTERNAL, NetworkForbidden, NetworkGuard

    effective_policy = policy if policy is not None else Policy.from_dict(DEFAULT_POLICY_DICT)
    try:
        NetworkGuard(effective_policy, resolver=resolver).check_url(normalized, FETCH_EXTERNAL)
    except NetworkForbidden:
        raise Notice(
            tr(
                "镜像地址必须为公开 https:// 域名（禁止内网、本机与保留地址）。",
                "Mirror URL must be a public https:// host "
                "(private, local, and reserved addresses are blocked).",
            )
        ) from None
    except OSError:
        raise Notice(
            tr(
                "无法解析镜像域名，请检查地址与网络。",
                "Could not resolve mirror hostname. Check the URL and network.",
            )
        ) from None
    return normalized


def _run_reindex_internal(workspace: Workspace) -> int:
    from siftark.search.embedder_factory import lazy_embedder
    from siftark.search.vecindex import index_all

    embedder = workspace.service.embedder or lazy_embedder()
    if embedder is None:
        raise RuntimeError("embedding_unavailable")
    workspace.service.embedder = embedder
    with workspace.service.catalog_connection() as db:
        return int(index_all(db, embedder, rebuild=False))


def _with_job_status(status: dict) -> dict:
    installed = bool(status.get("installed"))
    size_mb = float(status.get("size_mb") or 0.0)
    message = (
        tr(
            f"本地语义检索模型已就绪（{size_mb:.1f} MB，混合检索模式）。",
            f"Local semantic search model ready ({size_mb:.1f} MB, hybrid search).",
        )
        if installed
        else tr(
            "语义检索模型尚未下载，当前使用 FTS5 关键词检索"
            "（运行 siftark embeddings download 启用语义检索）。",
            "Semantic search model not downloaded yet. Currently using FTS5 keyword search "
            "(run `siftark embeddings download` to enable hybrid search).",
        )
    )
    return {
        **status,
        "message": message,
        "approx_size_label": "~1.2 GB",
        "job": _EMBEDDING_JOBS.snapshot(),
    }


def embedding_status(workspace: Workspace) -> dict:
    del workspace
    return _with_job_status(embedding_cache_status())


def download_embeddings(workspace: Workspace, hf_endpoint: str = "") -> dict:
    if workspace.sample:
        raise Notice(
            tr(
                "体验库不下载本地模型。",
                "The sample library does not download local models.",
            )
        )
    _EMBEDDING_JOBS.start_download(workspace, hf_endpoint)
    return _with_job_status(embedding_cache_status())


def cancel_embedding_download(workspace: Workspace) -> dict:
    del workspace
    _EMBEDDING_JOBS.cancel()
    return _with_job_status(embedding_cache_status())


def reindex_embeddings(workspace: Workspace) -> dict:
    if workspace.sample:
        raise Notice(
            tr(
                "体验库不重建语义索引。",
                "The sample library does not rebuild the semantic index.",
            )
        )
    st = embedding_cache_status()
    if not st.get("installed"):
        raise Notice(
            tr(
                "请先下载本地语义模型，再重建索引。",
                "Download the local semantic model before rebuilding the index.",
            )
        )
    _EMBEDDING_JOBS.start_reindex(workspace)
    return _with_job_status(st)


# Closed command set. There is no SQL, generic HTTP, process or approval command.
# Compile pydantic validate_call wrappers lazily on first invocation per command.
_RAW_COMMANDS = {
    fn.__name__: fn
    for fn in (
        views.navigation,
        browser_inbox,
        vault_page,
        open_sample_vault,
        set_library_root,
        mcp_config,
        embedding_status,
        download_embeddings,
        cancel_embedding_download,
        reindex_embeddings,
        create_backup,
        verify_backup,
        restore_backup_cmd,
        remove_tag,
        update_note,
        delete_note,
        rename_topic,
        delete_topic,
        remove_topic_member,
        remove_resource,
        restore_resource,
        delete_provider,
        delete_model,
        save_model_price,
        search_settings,
        save_search_settings,
        save_asr_endpoint,
        register_chrome,
        register_browser,
        retry_public_post,
        collection.plan_links,
        collect_link,
        inbox.subscriptions,
        inbox.preview_feed,
        inbox.follow_feed,
        inbox.import_feeds,
        study.today,
        study.notebook,
        study.review,
        study.save_reflection,
        study.collect_passage,
        study.compare_passages,
        views.shelf,
        views.article,
        views.search,
        views.activity,
        views.usage,
        save_limits,
        save_provider,
        save_model,
        select_default,
        save_rules,
        test_connection,
        set_theme,
        set_language,
        views.history,
        views.conversation,
        capture,
        ask,
        cancel,
        mark,
        export,
        organize_article,
        annotate,
        topic,
        bookmark,
        translate,
        summarize,
        retry,
        preview_image_repair,
        repair_images,
        capabilities,
        inspect_resource,
        transcription_status,
        request_transcription,
        confirm_action,
        reject_action,
        cancel_action,
        get_action,
        pending_actions,
        transcription_settings,
        save_transcription_settings,
        probe_local_asr,
        start_local_transcription,
        reparse_video,
        retry_stage,
        check_updates,
    )
}


_COMMANDS_LOCK = threading.Lock()
_COMMANDS: dict[str, object] = {}


def _get_command(op: str) -> object | None:
    cmd = _COMMANDS.get(op)
    if cmd is not None:
        return cmd
    fn = _RAW_COMMANDS.get(op)
    if fn is None:
        return None
    with _COMMANDS_LOCK:
        cmd = _COMMANDS.get(op)
        if cmd is None:
            cmd = validate_call(
                config=ConfigDict(arbitrary_types_allowed=True, strict=True)
            )(fn)
            _COMMANDS[op] = cmd
        return cmd


def _resolve_command(op: str) -> tuple[object | None, bool, bool]:
    """Return ``(handler, is_plugin, is_readonly)``."""
    cmd = _get_command(op)
    if cmd is not None:
        return cmd, False, False
    for plugin in get_plugins():
        if op in plugin.bridge_commands:
            handler = plugin.bridge_commands[op]
            is_readonly = bool(
                op in plugin.readonly_bridge_commands
                or getattr(handler, "siftark_readonly", False)
            )
            return handler, True, is_readonly
    return None, False, False


def respond(workspace: Workspace, request: Request) -> dict:
    locale = getattr(workspace, "locale", DEFAULT_LOCALE)
    with use_locale(locale):
        command, is_plugin, is_readonly = _resolve_command(request.op)
        if not command:
            return {
                "id": request.id,
                "error": tr(
                    "客户端版本不匹配，请重新构建。",
                    "Client version mismatch. Please rebuild the application.",
                ),
            }
        extra_meta: dict[str, Any] = {}
        try:
            mutating_ops = {
                "save_provider",
                "save_model",
                "delete_provider",
                "delete_model",
                "save_model_price",
                "save_search_settings",
                "save_asr_endpoint",
                "select_default",
                "save_rules",
                "test_connection",
                "ask",
                "summarize",
                "translate",
                "retry",
                "retry_public_post",
                "repair_images",
                "request_transcription",
                "confirm_action",
                "reject_action",
                "cancel_action",
                "save_transcription_settings",
                "probe_local_asr",
                "start_local_transcription",
                "reparse_video",
                "retry_stage",
                "create_backup",
                "restore_backup_cmd",
                "download_embeddings",
                "reindex_embeddings",
            }
            if workspace.sample and (request.op in mutating_ops or (is_plugin and not is_readonly)):
                raise Notice(
                    tr(
                        "体验库仅在本机运行。可以搜索原文，或从最近对话查看带出处的示例。",
                        "The sample library runs offline only. "
                        "Search saved passages or explore example conversations.",
                    )
                )
            needs_intake_lock = request.op in {
                "capture",
                "retry",
                "retry_public_post",
                "collect_link",
                "repair_images",
            } or (is_plugin and not is_readonly)
            if needs_intake_lock:
                # The second intake worker can answer searches while the first fetches.
                # Never let a delayed duplicate refetch displace the in-flight capture.
                if not workspace.intake_lock.acquire(blocking=False):
                    raise Notice(
                        tr(
                            "有一条内容正在获取，请稍后再试。",
                            "Another item is currently being captured. Please try again shortly.",
                        )
                    )
                try:
                    result = command(workspace, **request.args)
                finally:
                    workspace.intake_lock.release()
            else:
                result = command(workspace, **request.args)
            return {"id": request.id, "data": result}
        except Notice as exc:
            message = str(exc)
            if exc.code:
                extra_meta["code"] = exc.code
            if exc.fatal:
                extra_meta["fatal"] = True
            if exc.sample_partial:
                extra_meta["sample_partial"] = True
        except (
            RegistrationError,
            collection.CollectionError,
            SubscriptionError,
            store.ConversationBusy,
            StaleSettings,
            ChoiceError,
        ) as exc:
            message = _en_service_message(str(exc), "Operation could not be completed.")
        except (LookupError, UnknownCapture):
            message = tr(
                "这份资料、版本或对话已不可用，请刷新后重试。",
                "This item, snapshot, or conversation is no longer available. "
                "Refresh and try again.",
            )
        except (ValidationError, ValueError):
            message = tr(
                "输入或选择的范围有误，请检查后重试。",
                "Invalid input or selection. Please check and try again.",
            )
        except Exception as exc:
            # Never echo raw exceptions, prompts, paths or input data to the UI/log.
            print(f"native {command.__name__}: {type(exc).__name__}", file=sys.stderr)
            message = tr(
                "操作未完成，请检查本机资料库。",
                "Operation did not complete. Please check your local library.",
            )
        reply: dict[str, Any] = {"id": request.id, "error": message}
        if extra_meta:
            reply.update(extra_meta)
        return reply


_SLOW_OPS = frozenset(
    {
        "capture",
        "collect_link",
        "preview_feed",
        "import_feeds",
        "search",
        "test_connection",
        "history",
        "retry",
        "retry_public_post",
        "export",
        "translate",
        "repair_images",
        "open_sample_vault",
        "create_backup",
        "verify_backup",
        "restore_backup_cmd",
        "start_local_transcription",
        "retry_stage",
    }
)

_READ_VIEW_OPS = frozenset(
    {
        "navigation",
        "shelf",
        "article",
        "today",
        "notebook",
        "browser_inbox",
        "activity",
        "vault_page",
        "check_updates",
    }
)


def serve(workspace: Workspace, incoming: TextIO, outgoing: TextIO) -> None:
    write_lock = threading.Lock()
    search_gen_lock = threading.Lock()
    search_gen = 0

    def send(reply: dict) -> None:
        line = json.dumps(reply, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with write_lock:
            outgoing.write(line + "\n")
            outgoing.flush()

    def process(request: Request) -> None:
        send(respond(workspace, request))

    def process_search(request: Request, gen: int) -> None:
        with search_gen_lock:
            stale = gen != search_gen
        if stale:
            send(
                {
                    "id": request.id,
                    "data": {
                        "total": 0,
                        "next": None,
                        "mode": "cancelled",
                        "shifted": False,
                        "items": [],
                    },
                }
            )
            return
        send(respond(workspace, request))

    # Long fetches and vector searches must not keep a stop or a read behind them.
    # Read views run on their own bounded pool to eliminate stdin head-of-line blocking.
    with (
        ThreadPoolExecutor(max_workers=2, thread_name_prefix="intake") as slow,
        ThreadPoolExecutor(max_workers=4, thread_name_prefix="views") as reads,
    ):
        for line in incoming:
            try:
                request = Request.model_validate_json(line)
            except ValidationError:
                with use_locale(getattr(workspace, "locale", DEFAULT_LOCALE)):
                    send(
                        {
                            "id": 0,
                            "error": tr("无法读取本次操作。", "Unable to parse this request."),
                        }
                    )
                continue
            if request.op == "search":
                with search_gen_lock:
                    search_gen += 1
                    my_gen = search_gen
                slow.submit(process_search, request, my_gen)
            elif request.op in _SLOW_OPS:
                slow.submit(process, request)
            elif request.op in _READ_VIEW_OPS:
                reads.submit(process, request)
            else:
                process(request)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path)
    parser.add_argument("--sample", action="store_true")
    parser.add_argument("--upgrade-vault", type=Path)
    parser.add_argument("--persist-config", action="store_true")
    parser.add_argument("--sample-vault", action="store_true")
    args = parser.parse_args()
    boot_locale = load_user_config().ui_language
    if args.upgrade_vault is not None:
        with use_locale(boot_locale):
            try:
                result = backup_and_upgrade_vault(
                    args.upgrade_vault,
                    persist_config=args.persist_config,
                    is_sample=args.sample_vault,
                )
                print(json.dumps(result, ensure_ascii=False), flush=True)
            except Notice as exc:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), flush=True)
                raise SystemExit(1) from None
        return
    # Reserve real OS fd 1 strictly for the JSON-RPC channel and redirect fd 1 -> fd 2
    # so C extensions/subprocesses emitting stray stdout bytes cannot corrupt the pipe.
    raw_channel_fd = os.dup(1)
    os.dup2(2, 1)
    channel = os.fdopen(raw_channel_fd, "w", encoding="utf-8", buffering=1)
    try:
        with redirect_stdout(sys.stderr), use_locale(boot_locale):
            from siftark.catalog.schema import MIGRATIONS
            from siftark.search.embedder_factory import lazy_embedder
            from siftark.service.config import default_config

            if args.sample:
                from siftark.desktop.sample import SAMPLE_ROOT, prepare_sample

                cfg = LibraryConfig((args.root or SAMPLE_ROOT).expanduser().resolve())
                try:
                    prepare_sample(cfg.library_root)
                except ValueError as exc:
                    raw_msg = str(exc)
                    is_partial = "未完成" in raw_msg or "已有其他内容" in raw_msg
                    boot_err: dict[str, Any] = {
                        "id": 0,
                        "error": _en_service_message(
                            raw_msg,
                            tr(
                                "体验库需要一个独立的空目录。",
                                "The sample library requires a separate empty folder.",
                            ),
                        ),
                        "fatal": True,
                    }
                    if is_partial:
                        boot_err["sample_partial"] = True
                    print(json.dumps(boot_err, ensure_ascii=False), file=channel, flush=True)
                    return
            else:
                cfg = default_config(args.root)
            if cfg.catalog_path.is_file():
                # Never auto-upgrade a user's old catalog just by opening the new window.
                uri = cfg.catalog_path.resolve().as_uri() + "?mode=ro"
                db = sqlite3.connect(uri, uri=True)
                try:
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    db.close()
                if version != max(MIGRATIONS):
                    required = max(MIGRATIONS)
                    if 0 < version < required:
                        effective_sample = bool(
                            args.sample or _looks_like_sample_vault(cfg.library_root)
                        )
                        message = tr(
                            f"此资料库为版本 {version}，客户端需要版本 {required}。"
                            "不会自动改动原库；点击「备份并升级」将先生成已校验备份再升级。",
                            f"This library uses schema v{version}, "
                            f"while this app requires v{required}. "
                            "Your original library will not be modified automatically; "
                            "click Back Up & Upgrade to create a verified backup first.",
                        )
                        payload = {
                            "id": 0,
                            "error": message,
                            "fatal": True,
                            "data": {
                                "upgrade_required": True,
                                "library_root": str(cfg.library_root),
                                "from_version": version,
                                "to_version": required,
                                "sample": effective_sample,
                                "persist_config": False,
                            },
                        }
                    else:
                        message = tr(
                            f"此资料库为版本 {version}，客户端需要版本 {required}。"
                            "请先备份并核对版本。",
                            f"This library uses schema v{version}, "
                            f"while this app requires v{required}. "
                            "Back up your data and check the app version first.",
                        )
                        payload = {"id": 0, "error": message, "fatal": True}
                    print(json.dumps(payload, ensure_ascii=False), file=channel, flush=True)
                    return
            service = ClipService(cfg, embedder=None if args.sample else lazy_embedder())
            workspace = Workspace(service, sample=args.sample)
            try:
                workspace.start()
                serve(workspace, sys.stdin, channel)
            finally:
                _EMBEDDING_JOBS.cancel()
                workspace.close()
    finally:
        channel.close()


if __name__ == "__main__":
    main()
