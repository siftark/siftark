"""Private, line-delimited JSON from the Rust process. No listening socket."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from typing import Annotated, Literal, TextIO

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, validate_call

from siftark.agent import store
from siftark.agent.routing import ChoiceError, bind
from siftark.application import collection, connections, inbox, intake
from siftark.application.appearance import Theme, update_appearance
from siftark.application.experience import ai_wait_reason
from siftark.application.exporting import ExportIn, export_payload
from siftark.application.mcp_config import build_mcp_config
from siftark.application.scopes import agent_context
from siftark.application.settings import StaleSettings, set_working_limits
from siftark.application.workspace import Workspace
from siftark.contracts.import_formats import IMPORT_SUFFIXES
from siftark.desktop import browser, study, views
from siftark.desktop.browser_link import RegistrationError
from siftark.identity.types import known_platforms
from siftark.plugins import get_plugins, get_vault_provider
from siftark.policy.chat import Label, ModelSpec, Selection
from siftark.policy.secrets import default_secrets_dir
from siftark.search.embedder_factory import reset_embedder
from siftark.search.embeddings import download_embeddings as _download_embeddings
from siftark.search.embeddings import embedding_cache_status
from siftark.service import ClipService, LibraryConfig, organize, progress, topics
from siftark.service.capture_select import UnknownCapture
from siftark.service.subscriptions import SubscriptionError
from siftark.service.summary_requests import request_manual_summary
from siftark.service.user_config import save_user_config


class Request(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: int = Field(ge=1)
    op: str
    args: dict


class Notice(Exception):
    """A message intended to appear in the window without further details."""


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
        raise Notice("暂不支持指定的平台标识。")
    if workspace.sample and not file and intent != "site_entry":
        raise Notice("体验库不获取外部网页。可登记网站入口或导入本地文件。")
    if file:
        path = Path(file).expanduser()
        if not path.is_absolute() or _is_in_secrets_root(path.resolve()):
            raise Notice("无法导入此文件。")
        suffix = path.suffix.lower()
        if not path.is_file():
            raise Notice("找不到这个文件，请重新选择。")
        if not url.strip() and suffix in (*IMPORT_SUFFIXES["file"], *IMPORT_SUFFIXES["video"]):
            raise Notice("请补充来源链接，用来识别这份内容。")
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
        raise Notice(receipt["error"]["next_action"])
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
        message = "这个网站已在收藏中。"
    elif receipt.get("duplicate") and not file:
        message = "这条链接已在收藏中。"
    elif receipt.get("save_intent") == "site_entry":
        message = "已保存网站入口。"
    elif receipt["state"] == "completed":
        message = "文件已保存到收藏。" if file else "已保存到收藏。"
    elif auto_tx is not None:
        message = "已保存媒体，并按自动本地转写设置加入队列。"
    elif receipt["state"] == "awaiting_deep_read":
        message = "已保存媒体。转写和画面分析需另行授权。"
    else:
        message = "已保留收藏记录，请查看下方的处理结果。"
    return {
        "id": receipt["resource_id"],
        "capture_id": receipt.get("capture_id"),
        "job_id": receipt.get("job_id"),
        "state": receipt["state"],
        "message": message,
    }


def collect_link(workspace: Workspace, url: inbox.Address) -> dict:
    """Check again under the intake lock. A stale selection cannot reclassify a saved page."""
    row = collection.check_links(workspace, [url])[0]
    if row["status"] == "attention":
        return {"id": row["id"], "state": "attention", "message": row["result"]}
    if row["status"] == "saved":
        return {"id": row["id"], "state": "duplicate", "message": "已在收藏中。"}
    if row["status"] in {"invalid", "removed"}:
        raise Notice("请检查公开链接或原来的移除状态。")
    if workspace.sample and row["status"] == "short":
        raise Notice("短链接需在完整版中展开。")
    receipt = capture(workspace, url, "", "site_entry" if workspace.sample else "page", None)
    if receipt["state"] != "completed":
        receipt["message"] = collection.capture_notice(receipt["state"])
    elif row["status"] == "file" and not workspace.sample:
        receipt["message"] = "已登记文件链接。"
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
        raise Notice("请先选一段对话，再沿用它的资料范围。")
    if not question.strip():
        raise Notice("请写下你的问题。")
    from siftark.export.public_text import sanitize_urls_in_text

    clean_question = sanitize_urls_in_text(question.strip(), workspace.service.cfg.library_root)
    if not clean_question.strip():
        raise Notice("请写下你的问题。")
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
            "当前仅支持本机状态问题，请在输入框选择已配置的模型或打开「AI 与用量」查看配置。"
        )
    bound = bind(workspace.service.policy, selection, web) if selection else None
    if workspace.service.policy.chat and not bound:
        raise Notice("请在输入框选择已配置的模型。")
    if not bound and workspace.agent.model is None and ai_wait_reason(workspace.service):
        raise Notice("尚未启用 AI，请打开「AI 与用量」查看配置。")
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
        raise Notice("这次回答由另一个客户端发起，请在那里停止。")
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
        raise Notice("写点内容再保存。")
    workspace.service.annotate_resource(rid, text.strip(), capture_id=capture, doc_id=doc)
    return {"id": rid, "message": "笔记已保存"}


def bookmark(workspace: Workspace, capture: str, doc: str) -> dict:
    with workspace.service.catalog_connection() as db, db:
        row = db.execute(
            "SELECT ord FROM documents WHERE doc_id=? AND capture_id=?", (doc, capture)
        ).fetchone()
        if not row:
            raise LookupError(doc)
        progress.save_article_progress(db, capture, doc, row[0])
    return {"message": "已记下阅读位置"}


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
                raise Notice("请填写专题名称。")
            topic = topics.create_topic(db, title=title.strip()).topic_id
        if rid:
            topics.add_member(db, topic, rid)
    return {"id": topic, "message": "已加入专题" if rid else "专题已创建"}


def export(workspace: Workspace, capture: str | None, topic: str | None) -> dict:
    if bool(capture) == bool(topic):
        raise Notice("请选择一个版本或一个专题。")
    status, result = export_payload(
        workspace.service,
        ExportIn(captures=[capture] if capture else None, topic_id=topic, blocks=True, cite=True),
    )
    if status >= 400:
        raise Notice(result["error"]["next_action"])
    message = f"已导出 {result['count']} 条收藏"
    if result["missing_n"]:
        message += f"，另有 {result['missing_n']} 项缺失，请查看导出说明。"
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
            return {"message": "标题已更新" if text.strip() else "已恢复原始标题"}
        if not text.strip():
            raise Notice("请输入要添加的标签。")
        organize.add_tag(db, rid, text.strip())
    return {"message": "标签已保存"}


def translate(workspace: Workspace, capture: str) -> dict:
    result = workspace.request_translation(capture)
    if not result["ok"]:
        raise Notice(result["message"])
    return {"message": result["message"]}


def summarize(workspace: Workspace, capture: str, fresh: bool) -> dict:
    if ai_wait_reason(workspace.service):
        raise Notice("请打开「AI 与用量」查看文本处理设置。")
    with workspace.service.catalog_connection() as db:
        result = request_manual_summary(
            db, workspace.service.cfg.library_root, capture, fresh=fresh
        )
    if not result.job_id:
        raise Notice(result.message)
    workspace.stages.kick()
    return {"message": result.message}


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
        raise Notice(outcome.message)
    return {
        "id": rid,
        "status": outcome.status,
        "capture": outcome.new_capture_id,
        "saved_images": outcome.saved_images,
        "failed_images": outcome.failed_images,
        "message": outcome.message,
    }


def retry(workspace: Workspace, rid: str, *, refetch: bool = False) -> dict:
    if refetch:
        if not workspace.prepare_refetch(rid):
            raise Notice("正在获取内容，请稍候。")
        result = workspace.service.refetch(rid)
    else:
        result = workspace.service.retry_resource(rid)
    if not result.ok:
        raise Notice(result.message)
    workspace.stages.kick()
    return {"id": rid, "message": result.message}


def set_theme(workspace: Workspace, theme: Theme) -> dict:
    try:
        update_appearance(workspace.service.cfg.library_root, theme=theme, timeout=0)
    except OSError:
        raise Notice("外观设置未保存，请稍后再试。") from None
    return {"theme": theme}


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
        raise Notice("体验库未接入云端模型，无法修改设置。")
    set_working_limits(
        workspace.service,
        max_model_calls=max_model_calls,
        max_tool_calls=max_tool_calls,
        request_timeout_s=request_timeout_s,
    )
    return {"message": "额度已保存，从下一轮提问开始生效。"}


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
        raise Notice(str(exc)) from None


def probe_local_asr(workspace: Workspace) -> dict:
    from siftark.application.transcription_settings import probe_transcription_service

    return probe_transcription_service(workspace.service)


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
        raise Notice("未安装外部归档插件。")
    return provider.vault_page(
        workspace, rid=rid, capture=capture, kind=kind, cursor=cursor, focus=focus
    )


def open_sample_vault(workspace: Workspace) -> dict:
    del workspace
    from siftark.desktop.sample import SAMPLE_ROOT, prepare_sample

    target = SAMPLE_ROOT.expanduser().resolve()
    try:
        prepare_sample(target)
    except ValueError as exc:
        raise Notice(str(exc)) from None
    return {
        "root": str(target),
        "sample": True,
        "message": "内置示例库已就绪。",
    }


def set_library_root(workspace: Workspace, path: str) -> dict:
    del workspace
    raw = path.strip()
    if not raw:
        raise Notice("请填写有效的资料库路径。")
    target = Path(raw).expanduser()
    if not target.is_absolute():
        raise Notice("资料库路径必须为绝对路径。")
    if target.is_symlink():
        raise Notice("资料库路径不能是符号链接。")
    resolved = target.resolve()
    if _is_in_secrets_root(resolved):
        raise Notice("不能将凭证目录设为资料库。")
    if resolved.exists() and not resolved.is_dir():
        raise Notice("目标路径已存在且不是文件夹。")
    try:
        save_user_config({"library_root": str(resolved)})
    except (OSError, ValueError) as exc:
        raise Notice(f"保存资料库路径失败：{exc}") from None
    return {
        "library_root": str(resolved),
        "restart_required": True,
        "message": "资料库路径已保存，重启应用后生效。",
    }


def mcp_config(workspace: Workspace) -> dict:
    return build_mcp_config(workspace.service.cfg.library_root)


def embedding_status(workspace: Workspace) -> dict:
    del workspace
    return embedding_cache_status()


def download_embeddings(workspace: Workspace) -> dict:
    del workspace
    try:
        status = _download_embeddings()
    except Exception as exc:  # noqa: BLE001
        msg = f"语义模型下载失败（{type(exc).__name__}），当前可继续使用关键词检索。"
        raise Notice(msg) from None
    reset_embedder()
    return status


# Closed command set. There is no SQL, generic HTTP, process or approval command.
_COMMANDS = {
    fn.__name__: validate_call(config=ConfigDict(arbitrary_types_allowed=True, strict=True))(fn)
    for fn in (
        views.navigation,
        browser.browser_inbox,
        vault_page,
        open_sample_vault,
        set_library_root,
        mcp_config,
        embedding_status,
        download_embeddings,
        browser.register_chrome,
        browser.register_browser,
        browser.retry_public_post,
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
    )
}


def _resolve_command(op: str):
    cmd = _COMMANDS.get(op)
    if cmd is not None:
        return cmd
    for plugin in get_plugins():
        if op in plugin.bridge_commands:
            return plugin.bridge_commands[op]
    return None


def respond(workspace: Workspace, request: Request) -> dict:
    command = _resolve_command(request.op)
    if not command:
        return {"id": request.id, "error": "客户端版本不匹配，请重新构建。"}
    try:
        if workspace.sample and request.op in {
            "save_provider",
            "save_model",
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
        }:
            raise Notice("体验库仅在本机运行。可以搜索原文，或从最近对话查看带出处的示例。")
        if request.op in {"capture", "retry", "retry_public_post", "collect_link", "repair_images"}:
            # The second intake worker can answer searches while the first fetches.
            # Never let a delayed duplicate refetch displace the in-flight capture.
            if not workspace.intake_lock.acquire(blocking=False):
                raise Notice("有一条内容正在获取，请稍后再试。")
            try:
                result = command(workspace, **request.args)
            finally:
                workspace.intake_lock.release()
        else:
            result = command(workspace, **request.args)
        return {"id": request.id, "data": result}
    except (
        Notice,
        RegistrationError,
        collection.CollectionError,
        SubscriptionError,
        store.ConversationBusy,
        StaleSettings,
        ChoiceError,
    ) as exc:
        message = str(exc)
    except (LookupError, UnknownCapture):
        message = "这份资料、版本或对话已不可用，请刷新后重试。"
    except (ValidationError, ValueError):
        message = "输入或选择的范围有误，请检查后重试。"
    except Exception as exc:
        # Never echo raw exceptions, prompts, paths or input data to the UI/log.
        print(f"native {command.__name__}: {type(exc).__name__}", file=sys.stderr)
        message = "操作未完成，请检查本机资料库。"
    return {"id": request.id, "error": message}


def serve(workspace: Workspace, incoming: TextIO, outgoing: TextIO) -> None:
    write_lock = threading.Lock()

    def send(reply: dict) -> None:
        line = json.dumps(reply, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with write_lock:
            outgoing.write(line + "\n")
            outgoing.flush()

    def process(request: Request) -> None:
        send(respond(workspace, request))

    # Long fetches and vector searches must not keep a stop or a read behind them.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="intake") as slow:
        for line in incoming:
            try:
                request = Request.model_validate_json(line)
            except ValidationError:
                send({"id": 0, "error": "无法读取本次操作。"})
                continue
            if request.op in {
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
                "download_embeddings",
            }:
                slow.submit(process, request)
            else:
                process(request)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path)
    parser.add_argument("--sample", action="store_true")
    args = parser.parse_args()
    channel = sys.stdout
    with redirect_stdout(sys.stderr):
        from siftark.catalog.schema import MIGRATIONS
        from siftark.search.embedder_factory import lazy_embedder
        from siftark.service.config import default_config

        if args.sample:
            from siftark.desktop.sample import SAMPLE_ROOT, prepare_sample

            cfg = LibraryConfig((args.root or SAMPLE_ROOT).expanduser().resolve())
            try:
                prepare_sample(cfg.library_root)
            except ValueError:
                print(json.dumps({"id": 0, "error": "体验库需要一个独立的空目录。"}), file=channel)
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
                message = (
                    f"此资料库为版本 {version}，客户端需要版本 {max(MIGRATIONS)}。"
                    "请先备份并核对版本。"
                )
                print(json.dumps({"id": 0, "error": message}), file=channel)
                return
        service = ClipService(cfg, embedder=None if args.sample else lazy_embedder())
        workspace = Workspace(service, sample=args.sample)
        try:
            workspace.start()
            serve(workspace, sys.stdin, channel)
        finally:
            workspace.close()


if __name__ == "__main__":
    main()
