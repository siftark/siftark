"""Private, line-delimited JSON from the Rust process. No listening socket."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import Annotated, Literal, TextIO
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
        message = "这个网站已在收藏中。"
    elif receipt.get("duplicate") and not file:
        message = "这条链接已在收藏中。"
    elif receipt.get("save_intent") == "site_entry":
        message = "已保存网站入口。"
    elif receipt["state"] == "completed":
        message = "文件已保存到收藏。" if file else "已保存到收藏。"
    elif queued_bg_capture:
        message = "已加入后台解析队列，正在获取视频信息。"
    elif auto_tx is not None:
        message = "已保存媒体，并按自动本地转写设置加入队列。"
    elif receipt["state"] == "awaiting_deep_read":
        message = "已保存媒体。转写和画面分析需另行授权。"
    else:
        message = "已保留收藏记录，请查看下方的处理结果。"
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


def translate(workspace: Workspace, capture: str, force_retranslate: bool = False) -> dict:
    result = workspace.request_translation(capture, force_retranslate=force_retranslate)
    if not result["ok"]:
        raise Notice(result["message"])
    return {"message": result["message"]}


def remove_tag(workspace: Workspace, rid: str, tag: str) -> dict:
    cleaned = tag.strip()
    if not cleaned:
        raise Notice("标签不能为空。")
    with workspace.service.catalog_connection() as db:
        organize.remove_tag(db, rid, cleaned)
    return {"id": rid, "message": "标签已移除"}


def update_note(
    workspace: Workspace, note_id: str, body: Annotated[str, Field(max_length=8000)]
) -> dict:
    from siftark.service import notes as notes_svc

    cleaned = body.strip()
    if not cleaned:
        raise Notice("笔记内容不能为空。")
    with workspace.service.catalog_connection() as db:
        if not notes_svc.update_note(db, note_id, cleaned):
            raise LookupError(note_id)
    return {"id": note_id, "message": "笔记已更新"}


def delete_note(workspace: Workspace, note_id: str) -> dict:
    from siftark.service import notes as notes_svc

    with workspace.service.catalog_connection() as db:
        if not notes_svc.delete_note(db, note_id):
            raise LookupError(note_id)
    return {"id": note_id, "message": "笔记已删除"}


def rename_topic(
    workspace: Workspace, topic_id: str, title: Annotated[str, Field(max_length=200)]
) -> dict:
    cleaned = title.strip()
    if not cleaned:
        raise Notice("专题名称不能为空。")
    with workspace.service.catalog_connection() as db, db:
        topics.rename_topic(db, topic_id, cleaned)
    return {"id": topic_id, "message": "专题名称已更新"}


def delete_topic(workspace: Workspace, topic_id: str) -> dict:
    with workspace.service.catalog_connection() as db, db:
        topics.delete_topic(db, topic_id)
    return {"id": topic_id, "message": "专题已删除"}


def remove_topic_member(workspace: Workspace, topic_id: str, rid: str) -> dict:
    with workspace.service.catalog_connection() as db, db:
        topics.remove_member(db, topic_id, rid)
    return {"id": topic_id, "rid": rid, "message": "已移出专题"}


def remove_resource(workspace: Workspace, rid: str) -> dict:
    with workspace.service.catalog_connection() as db:
        organize.soft_remove(db, rid)
    return {"id": rid, "message": "已移出收藏（可在需要时恢复）"}


def restore_resource(workspace: Workspace, rid: str) -> dict:
    with workspace.service.catalog_connection() as db:
        organize.restore(db, rid)
    return {"id": rid, "message": "已恢复收藏"}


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
        raise Notice("体验库未接入云端模型，无法保存单价。")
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
        raise Notice(str(exc)) from None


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
        raise Notice("体验库无法修改搜索设置。")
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
        raise Notice("体验库无法修改转写服务地址。")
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
        raise Notice(str(exc)) from None


def create_backup(workspace: Workspace, dest: str) -> dict:
    from siftark.service.backup import create_backup as _create_backup

    if workspace.sample:
        raise Notice("体验库不需要备份。")
    raw = dest.strip()
    if not raw:
        raise Notice("请选择备份保存位置。")
    target = Path(raw).expanduser()
    if not target.is_absolute() or target.is_symlink():
        raise Notice("备份路径必须为有效绝对路径。")
    resolved = target.resolve()
    if _is_in_secrets_root(resolved):
        raise Notice("不能备份到凭证目录。")
    result = _create_backup(workspace.service, resolved)
    if not result.ok:
        raise Notice(f"备份未完成：{result.error or '请检查目标目录权限与空间。'}")
    return {
        "ok": True,
        "path": str(resolved),
        "backup_id": result.backup_id,
        "message": f"已完成本地备份：{resolved.name}",
    }


def verify_backup(workspace: Workspace, backup_dir: str) -> dict:
    from siftark.service.backup import restore_check

    del workspace
    raw = backup_dir.strip()
    target = Path(raw).expanduser()
    if not raw or not target.is_absolute() or target.is_symlink():
        raise Notice("请选择有效的备份目录。")
    resolved = target.resolve()
    if _is_in_secrets_root(resolved):
        raise Notice("不能校验凭证目录。")
    check = restore_check(resolved)
    return {
        "ok": bool(check.ok),
        "counts_match": bool(getattr(check, "counts_match", False)),
        "message": (
            "备份校验通过，可安全恢复到新目录。"
            if check.ok
            else f"备份校验未通过：{'；'.join(check.errors) or '文件损坏或不完整。'}"
        ),
    }


def restore_backup_cmd(workspace: Workspace, backup_dir: str, target: str) -> dict:
    from siftark.service.backup import restore_backup as _restore_backup

    if workspace.sample:
        raise Notice("请先切回正式资料库后再执行恢复。")
    src = Path(backup_dir.strip()).expanduser()
    dst = Path(target.strip()).expanduser()
    if not src.is_absolute() or not dst.is_absolute() or src.is_symlink() or dst.is_symlink():
        raise Notice("备份目录和恢复目标都必须为有效绝对路径。")
    src_r, dst_r = src.resolve(), dst.resolve()
    if _is_in_secrets_root(src_r) or _is_in_secrets_root(dst_r):
        raise Notice("不能操作凭证目录。")
    current_root = workspace.service.cfg.library_root.resolve()
    if dst_r == current_root or dst_r.is_relative_to(current_root):
        raise Notice("请恢复到一个全新的空文件夹，不要覆盖当前资料库。")
    if dst_r == Path.home().resolve() or dst_r == Path(dst_r.anchor):
        raise Notice("不能将主目录或磁盘根目录作为恢复目标。")
    try:
        check = _restore_backup(src_r, dst_r)
    except (OSError, ValueError) as exc:
        raise Notice(f"恢复失败：{exc}") from None
    if not check.ok:
        raise Notice(f"恢复失败：{'；'.join(check.errors) or '请检查备份与目标目录。'}")
    return {
        "ok": True,
        "path": str(dst_r),
        "message": "已恢复到新目录。可以在「资料库目录」中选择它并切换过去。",
    }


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

    invalidate_local_asr_cache()
    return probe_transcription_service(workspace.service)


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
        raise Notice("体验库不执行本地转写。")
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
            "message": result.get("message") or "本地转写服务尚未就绪。",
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
        "转写中"
        if state == "running"
        else "待转写"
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
        raise Notice("体验库不获取外部网页。")
    result = enqueue_video_reparse(
        workspace.service, rid, kick=workspace.stages.kick_capture
    )
    state = str(result.get("status") or "")
    queued = bool(result.get("queued_capture"))
    message = (
        "已加入后台解析队列，完成后会自动更新内容。"
        if state == "queued"
        else "该视频已在解析队列中，请稍候。"
        if state == "already_queued"
        else "未能加入解析队列，请确认这条收藏仍存在且为视频。"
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
        raise Notice("体验库不支持重试后台任务。")
    result = _retry_stage(workspace.service, rid, stage, capture_id=capture)
    ok = bool(result.get("ok") if isinstance(result, dict) else result.ok)
    message = str(result.get("message") if isinstance(result, dict) else result.message)
    if not ok:
        raise Notice(message or "当前阶段暂不能重试。")
    if stage == "asr":
        workspace.asr_loop.kick()
    else:
        workspace.stages.kick()
    return {"id": rid, "stage": stage, "capture": capture, "message": message}


def check_updates(workspace: Workspace, cursor: str | None = None) -> dict:
    """Strictly read-only lightweight change detector for desktop live refresh."""
    catalog_path = workspace.service.cfg.catalog_path
    if not catalog_path.is_file():
        return {
            "cursor": "empty",
            "changed": bool(cursor is not None and cursor != "" and cursor != "empty"),
            "active_tasks_count": 0,
            "pending_actions_count": 0,
        }
    uri = catalog_path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            data_ver = db.execute("PRAGMA data_version").fetchone()[0]
            parts: list[object] = [int(data_ver)]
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
                "count(*) FILTER (WHERE title_override IS NOT NULL) FROM resource_user_state",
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
            if has_actions and not workspace.sample:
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
                not workspace.sample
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
            active_tasks_count = count_active_tasks(db, sample=workspace.sample)
    except sqlite3.OperationalError:
        return {
            "cursor": cursor or "unavailable",
            "changed": False,
            "active_tasks_count": 0,
            "pending_actions_count": 0,
        }
    digest = hashlib.sha256(
        json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]
    changed = bool(cursor is not None and cursor != "" and cursor != digest)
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
        raise Notice("未安装外部归档插件。")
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
        raise Notice(str(exc)) from None
    return {
        "root": str(target),
        "sample": True,
        "message": "内置示例库已就绪。",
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
        raise Notice("资料库路径无效，无法执行备份升级。")
    resolved = target.resolve()
    home = Path.home().resolve()
    if resolved == home or resolved == Path(resolved.anchor) or _is_in_secrets_root(resolved):
        raise Notice("不能对主目录、磁盘根目录或凭证目录执行升级。")
    catalog_path = resolved / "catalog.sqlite"
    if not catalog_path.exists() or catalog_path.is_symlink() or not catalog_path.is_file():
        raise Notice("未找到有效的 catalog.sqlite。")
    effective_sample = bool(is_sample or _looks_like_sample_vault(resolved))
    required = max(MIGRATIONS)
    try:
        version = _read_catalog_version(catalog_path)
    except sqlite3.Error:
        raise Notice("资料库已损坏或无法读取，请手动检查后再升级。") from None
    if version == required:
        persisted = False
        if persist_config and not effective_sample:
            try:
                save_user_config({"library_root": str(resolved)})
                persisted = True
            except (OSError, ValueError) as exc:
                raise Notice(f"保存资料库路径失败：{exc}") from None
        return {
            "ok": True,
            "library_root": str(resolved),
            "from_version": version,
            "to_version": required,
            "backup_dir": "",
            "sample": effective_sample,
            "persisted": persisted,
            "message": f"资料库已是最新版本（v{required}）。",
        }
    if version <= 0 or version > required:
        raise Notice(f"资料库版本 v{version} 不支持自动升级（需要 1..{required - 1}）。")
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = resolved.parent / f"{resolved.name}-backup-v{version}-{stamp}"
    seq = 1
    while backup_dir.exists():
        backup_dir = resolved.parent / f"{resolved.name}-backup-v{version}-{stamp}-{seq}"
        seq += 1
    if backup_dir.is_relative_to(resolved) or _is_in_secrets_root(backup_dir.resolve()):
        raise Notice("无法在安全位置创建升级前备份。")
    try:
        snap = snapshot_library(resolved, backup_dir)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise Notice(f"创建升级前备份失败，原资料库未作任何修改：{exc}") from None
    if not snap.ok:
        detail = snap.error or "快照未完成"
        raise Notice(f"创建升级前备份失败，原资料库未作任何修改：{detail}")
    check = restore_check(backup_dir)
    if not check.ok:
        detail = "；".join(check.errors) or "文件损坏或不完整"
        raise Notice(f"升级前备份校验未通过（{detail}），原资料库未作任何修改。")
    conn = sqlite3.connect(catalog_path)
    try:
        migrate(conn)
        conn.commit()
        after = int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        conn.rollback()
        raise Notice(f"升级失败，可用备份恢复（{backup_dir}）：{exc}") from None
    finally:
        conn.close()
    if after != required:
        raise Notice(f"升级后版本异常（v{after}），备份保留在：{backup_dir}")
    persisted = False
    if persist_config and not effective_sample:
        try:
            save_user_config({"library_root": str(resolved)})
            persisted = True
        except (OSError, ValueError) as exc:
            raise Notice(
                f"已备份至 {backup_dir.name} 并升级到 v{required}，但保存默认资料库路径失败：{exc}"
            ) from None
    return {
        "ok": True,
        "library_root": str(resolved),
        "from_version": version,
        "to_version": required,
        "backup_dir": str(backup_dir),
        "sample": effective_sample,
        "persisted": persisted,
        "message": f"已备份至 {backup_dir.name} 并升级到 v{required}。",
    }


def _validate_target_vault_schema(resolved: Path) -> dict | None:
    catalog_path = resolved / "catalog.sqlite"
    if not catalog_path.exists():
        return None
    if catalog_path.is_symlink() or not catalog_path.is_file():
        raise Notice("目标目录中的 catalog.sqlite 无效，已保留当前资料库。")
    from siftark.catalog.schema import MIGRATIONS

    required = max(MIGRATIONS)
    try:
        version = _read_catalog_version(catalog_path)
    except sqlite3.Error:
        raise Notice("目标资料库已损坏或无法读取，已保留当前资料库。") from None
    if 0 < version < required:
        is_sample = _looks_like_sample_vault(resolved)
        return {
            "upgrade_required": True,
            "library_root": str(resolved),
            "from_version": version,
            "to_version": required,
            "sample": is_sample,
            "persist_config": not is_sample,
            "message": (
                f"目标资料库为版本 v{version}，当前客户端需要 v{required}。"
                "可点击「备份并升级」先生成已校验备份再安全升级。"
            ),
        }
    if version != required:
        raise Notice(
            f"目标资料库为版本 v{version}，当前客户端需要版本 v{required}。请先备份并核对版本。"
        )
    return None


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
    home = Path.home().resolve()
    if resolved == home or resolved == Path(resolved.anchor):
        raise Notice("不能将主目录或磁盘根目录设为资料库，请选择单独的文件夹。")
    if _is_in_secrets_root(resolved):
        raise Notice("不能将凭证目录设为资料库。")
    if resolved.exists() and not resolved.is_dir():
        raise Notice("目标路径已存在且不是文件夹。")
    upgrade = _validate_target_vault_schema(resolved)
    if upgrade is not None:
        return upgrade
    try:
        save_user_config({"library_root": str(resolved)})
    except (OSError, ValueError) as exc:
        raise Notice(f"保存资料库路径失败：{exc}") from None
    return {
        "library_root": str(resolved),
        "restart_required": False,
        "message": "已切换到新资料库。如路径有变，请到「资料库与 MCP」更新客户端配置。",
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
            "message": "",
            "error": None,
            "cancelled": False,
        }

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)

    def _update(self, **fields) -> None:
        with self._lock:
            self._state.update(fields)

    def cancel(self) -> dict:
        with self._lock:
            active = bool(self._state["active"])
            if active:
                self._cancel.set()
                self._state["stage"] = "cancelling"
                self._state["message"] = "正在取消…"
            return dict(self._state)

    def start_download(self, workspace: Workspace, hf_endpoint: str) -> dict:
        cleaned_ep = _validate_hf_endpoint(hf_endpoint)
        with self._lock:
            if self._state["active"]:
                return dict(self._state)
            self._cancel = threading.Event()
            cancel_ev = self._cancel
            self._state = {
                "active": True,
                "kind": "download",
                "stage": "starting",
                "percent": 5,
                "message": "正在准备下载本地语义模型（约 1.2 GB）…",
                "error": None,
                "cancelled": False,
            }

        def _worker() -> None:
            prev_ep = os.environ.get("HF_ENDPOINT")
            if cleaned_ep:
                os.environ["HF_ENDPOINT"] = cleaned_ep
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
                    msg = str(ev.get("message") or "正在下载模型权重…")
                    self._update(stage=stage, percent=pct, message=msg)

                _download_embeddings(progress_callback=_on_progress, cancel_event=cancel_ev)
                if cancel_ev.is_set():
                    self._update(
                        active=False,
                        stage="cancelled",
                        percent=0,
                        cancelled=True,
                        message="已取消下载语义模型。",
                    )
                    return
                reset_embedder(close_previous=False)
                self._update(
                    kind="reindex",
                    stage="reindexing",
                    percent=96,
                    message="模型已下载，正在后台重建语义索引…",
                )
                count = _run_reindex_internal(workspace)
                self._update(
                    active=False,
                    stage="done",
                    percent=100,
                    message=f"语义模型已就绪，已索引 {count} 段内容。",
                )
            except Exception as exc:  # noqa: BLE001
                if cancel_ev.is_set() or str(exc) == "download_cancelled":
                    self._update(
                        active=False,
                        stage="cancelled",
                        percent=0,
                        cancelled=True,
                        message="已取消下载语义模型。",
                    )
                else:
                    self._update(
                        active=False,
                        stage="error",
                        percent=0,
                        error=f"下载失败（{type(exc).__name__}），当前仍可使用关键词检索。",
                        message=f"下载失败（{type(exc).__name__}），当前仍可使用关键词检索。",
                    )
            finally:
                if cleaned_ep:
                    if prev_ep is None:
                        os.environ.pop("HF_ENDPOINT", None)
                    else:
                        os.environ["HF_ENDPOINT"] = prev_ep

        t = threading.Thread(target=_worker, name="siftark-embedding-dl", daemon=True)
        self._thread = t
        t.start()
        return self.snapshot()

    def start_reindex(self, workspace: Workspace) -> dict:
        with self._lock:
            if self._state["active"]:
                return dict(self._state)
            self._cancel = threading.Event()
            self._state = {
                "active": True,
                "kind": "reindex",
                "stage": "reindexing",
                "percent": 20,
                "message": "正在重建本地语义索引…",
                "error": None,
                "cancelled": False,
            }

        def _worker() -> None:
            try:
                count = _run_reindex_internal(workspace)
                self._update(
                    active=False,
                    stage="done",
                    percent=100,
                    message=f"语义索引已重建（{count} 段内容）。",
                )
            except Exception as exc:  # noqa: BLE001
                self._update(
                    active=False,
                    stage="error",
                    percent=0,
                    error=f"重建索引失败（{type(exc).__name__}）。",
                    message=f"重建索引失败（{type(exc).__name__}）。",
                )

        t = threading.Thread(target=_worker, name="siftark-embedding-idx", daemon=True)
        self._thread = t
        t.start()
        return self.snapshot()


_EMBEDDING_JOBS = _EmbeddingJobManager()


def _validate_hf_endpoint(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise Notice("镜像地址必须为公开 https:// 域名（不可包含账号或参数）。")
    if parsed.query or parsed.fragment:
        raise Notice("镜像地址不可包含查询参数或片段。")
    return f"https://{parsed.netloc}{parsed.path.rstrip('/')}"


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
    return {
        **status,
        "approx_size_label": "~1.2 GB",
        "job": _EMBEDDING_JOBS.snapshot(),
    }


def embedding_status(workspace: Workspace) -> dict:
    del workspace
    return _with_job_status(embedding_cache_status())


def download_embeddings(workspace: Workspace, hf_endpoint: str = "") -> dict:
    if workspace.sample:
        raise Notice("体验库不下载本地模型。")
    _EMBEDDING_JOBS.start_download(workspace, hf_endpoint)
    return _with_job_status(embedding_cache_status())


def cancel_embedding_download(workspace: Workspace) -> dict:
    del workspace
    _EMBEDDING_JOBS.cancel()
    return _with_job_status(embedding_cache_status())


def reindex_embeddings(workspace: Workspace) -> dict:
    if workspace.sample:
        raise Notice("体验库不重建语义索引。")
    st = embedding_cache_status()
    if not st.get("installed"):
        raise Notice("请先下载本地语义模型，再重建索引。")
    _EMBEDDING_JOBS.start_reindex(workspace)
    return _with_job_status(st)


# Closed command set. There is no SQL, generic HTTP, process or approval command.
# Compile pydantic validate_call wrappers lazily on first invocation per command.
_RAW_COMMANDS = {
    fn.__name__: fn
    for fn in (
        views.navigation,
        browser.browser_inbox,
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
            readonly_names = getattr(plugin, "readonly_bridge_commands", ()) or ()
            is_readonly = bool(
                op in readonly_names or getattr(handler, "siftark_readonly", False)
            )
            return handler, True, is_readonly
    return None, False, False


def respond(workspace: Workspace, request: Request) -> dict:
    command, is_plugin, is_readonly = _resolve_command(request.op)
    if not command:
        return {"id": request.id, "error": "客户端版本不匹配，请重新构建。"}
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
            raise Notice("体验库仅在本机运行。可以搜索原文，或从最近对话查看带出处的示例。")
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
                send({"id": 0, "error": "无法读取本次操作。"})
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
    if args.upgrade_vault is not None:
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
        with redirect_stdout(sys.stderr):
            from siftark.catalog.schema import MIGRATIONS
            from siftark.search.embedder_factory import lazy_embedder
            from siftark.service.config import default_config

            if args.sample:
                from siftark.desktop.sample import SAMPLE_ROOT, prepare_sample

                cfg = LibraryConfig((args.root or SAMPLE_ROOT).expanduser().resolve())
                try:
                    prepare_sample(cfg.library_root)
                except ValueError as exc:
                    print(
                        json.dumps({"id": 0, "error": str(exc) or "体验库需要一个独立的空目录。"}),
                        file=channel,
                        flush=True,
                    )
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
                        message = (
                            f"此资料库为版本 {version}，客户端需要版本 {required}。"
                            "不会自动改动原库；点击「备份并升级」将先生成已校验备份再升级。"
                        )
                        payload = {
                            "id": 0,
                            "error": message,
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
                        message = (
                            f"此资料库为版本 {version}，客户端需要版本 {required}。"
                            "请先备份并核对版本。"
                        )
                        payload = {"id": 0, "error": message}
                    print(json.dumps(payload), file=channel, flush=True)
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
