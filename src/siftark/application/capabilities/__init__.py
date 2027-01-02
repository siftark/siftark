"""Unified application capability layer shared by Agent, desktop, JSON CLI, and MCP."""

from __future__ import annotations

from typing import Any

from siftark.application.capabilities.actions import (
    ACTION_TRANSCRIBE,
    cancel_action,
    confirm_action,
    get_action,
    list_actions,
    maybe_enqueue_auto_transcription,
    reject_action,
    request_transcription_action,
)
from siftark.application.capabilities.context import (
    CallerKind,
    FocusRef,
    InteractionContext,
)
from siftark.application.capabilities.discovery import (
    system_capabilities,
    system_readiness,
)
from siftark.application.capabilities.organization import (
    capture_request,
    notes_propose,
    topics_list,
    xvault_query,
    xvault_status,
)
from siftark.application.capabilities.processing import (
    jobs_get,
    jobs_list,
    request_index,
    request_summary,
    request_translation_cap,
    transcription_request,
    transcription_status,
)
from siftark.application.capabilities.registry import (
    CapabilityDenied,
    CapabilityRegistry,
    CapabilitySpec,
)
from siftark.application.capabilities.resources import (
    documents_read,
    inspect_resource,
    list_resources,
    resolve_resource,
    search_library,
    sources_read,
)
from siftark.application.experience import ai_wait_reason
from siftark.asr.destination import classify_asr_endpoint
from siftark.i18n import current_locale, tr

__all__ = [
    "ACTION_TRANSCRIBE",
    "CallerKind",
    "CapabilityDenied",
    "CapabilityRegistry",
    "CapabilitySpec",
    "FocusRef",
    "InteractionContext",
    "build_registry",
    "cancel_action",
    "confirm_action",
    "get_action",
    "list_actions",
    "maybe_enqueue_auto_transcription",
    "reject_action",
    "request_transcription_action",
]

_ALL_CALLERS: frozenset[CallerKind] = frozenset({"desktop", "desktop_human", "agent", "cli", "mcp"})
_READ_CALLERS: frozenset[CallerKind] = _ALL_CALLERS
_REQUEST_CALLERS: frozenset[CallerKind] = frozenset(
    {"desktop", "desktop_human", "agent", "cli", "mcp"}
)
_HUMAN_ONLY: frozenset[CallerKind] = frozenset({"desktop_human"})


def _always_available(_service: Any) -> dict[str, Any]:
    return {"status": "available", "reason": None}


def _asr_availability(service: Any) -> dict[str, Any]:
    mode = classify_asr_endpoint(service.policy.asr.endpoint)
    if mode == "local":
        return {
            "status": "available_with_confirmation",
            "reason": tr(
                "本机地址已配置，单条需用户确认。",
                "Local endpoint configured; each transcription requires confirmation.",
            ),
        }
    if mode == "remote":
        return {
            "status": "blocked_not_local",
            "reason": tr(
                "当前地址不是本机回环服务。",
                "The configured endpoint is not a local loopback service.",
            ),
        }
    return {
        "status": "unconfigured",
        "reason": tr(
            "尚未配置本地转写服务。",
            "Local transcription service is not configured yet.",
        ),
    }


def _cloud_availability(service: Any) -> dict[str, Any]:
    reason = ai_wait_reason(service)
    if reason is None:
        return {"status": "available", "reason": None}
    return {"status": "unavailable", "reason": reason}


def _vault_availability(_service: Any) -> dict[str, Any]:
    from siftark.plugins import get_vault_provider

    provider = get_vault_provider()
    if provider is None:
        return {
            "status": "unavailable",
            "reason": tr("未安装外部归档插件。", "External archive plugin is not installed."),
        }
    is_configured = getattr(provider, "is_configured", None)
    if callable(is_configured):
        try:
            configured = bool(is_configured())
        except Exception:  # noqa: BLE001
            return {
                "status": "unavailable",
                "reason": tr(
                    "无法检查外部归档插件配置。",
                    "Could not inspect external archive plugin configuration.",
                ),
            }
        if not configured:
            return {
                "status": "unconfigured",
                "reason": tr(
                    "外部归档插件尚未配置。",
                    "External archive plugin is not configured yet.",
                ),
            }
    return {"status": "available", "reason": None}


def _localize_readiness_payload(readiness: dict[str, Any]) -> dict[str, Any]:
    if current_locale() != "en-US":
        return readiness
    from siftark import capabilities as platform_caps
    from siftark.service.resource_state import _localized_probe_message

    out = dict(readiness)
    cap_map = platform_caps.all_platform_capabilities()
    rows = []
    for row in out.get("platforms") or ():
        plat_id = row.get("platform")
        cap = cap_map.get(plat_id) if isinstance(plat_id, str) else None
        if cap is not None:
            rows.append(
                {
                    **row,
                    "display_name": cap.display_name_en or cap.display_name,
                    "capability_labels": [
                        platform_caps.CAPABILITY_LABELS_EN.get(k, k)
                        for k in sorted(cap.capabilities)
                    ],
                    "limits": list(cap.limits_en or cap.limits),
                }
            )
        else:
            rows.append(
                {
                    **row,
                    "capability_labels": [
                        platform_caps.CAPABILITY_LABELS_EN.get(k, k)
                        for k in (row.get("capabilities") or ())
                    ],
                }
            )
    out["platforms"] = rows
    local_asr = out.get("local_asr")
    if isinstance(local_asr, dict) and isinstance(local_asr.get("probe"), dict):
        probe = dict(local_asr["probe"])
        probe["message"] = _localized_probe_message(probe)
        out["local_asr"] = {**local_asr, "probe": probe}
    return out


def build_registry() -> CapabilityRegistry:
    reg: list[CapabilitySpec] = []

    def _cap_discovery(
        service: Any, ctx: InteractionContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        res = system_capabilities(
            registry,
            service,
            ctx,
            domain=args.get("domain"),
            probe_asr=_strict_bool(args.get("probe_asr"), field="probe_asr", default=False),
        )
        if current_locale() == "en-US" and isinstance(res.get("readiness"), dict):
            res = {**res, "readiness": _localize_readiness_payload(res["readiness"])}
        return res

    reg.extend(
        [
            CapabilitySpec(
                id="system.capabilities",
                domain="system",
                title=tr("查看纸燕能力", "Inspect Siftark Capabilities"),
                description=tr(
                    "列出当前调用方可用的能力、权限边界与本机就绪情况。",
                    "List capabilities, permission boundaries, and local readiness "
                    "for this caller.",
                ),
                input_schema={"domain": "string?", "probe_asr": "bool?"},
                output_schema={"capabilities": "array", "readiness": "object"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=_cap_discovery,
            ),
            CapabilitySpec(
                id="system.readiness",
                domain="system",
                title=tr("检查运行就绪状态", "Check Runtime Readiness"),
                description=tr(
                    "只读检查 AI、本机转写与各平台能力状态，不触发收费请求。",
                    "Read-only check of AI, local transcription, and platform status "
                    "without paid calls.",
                ),
                input_schema={"probe_asr": "bool?"},
                output_schema={"ai_chat": "object", "local_asr": "object", "platforms": "array"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _localize_readiness_payload(
                    system_readiness(
                        s,
                        probe_asr=_strict_bool(
                            a.get("probe_asr"), field="probe_asr", default=False
                        ),
                    )
                ),
            ),
            CapabilitySpec(
                id="resources.list",
                domain="resources",
                title=tr("列出收藏", "List Saved Items"),
                description=tr(
                    "分页列出收藏元信息，不含全文。",
                    "List paginated item metadata without full text.",
                ),
                input_schema={"limit": "int?", "cursor": "string?", "filters": "object?"},
                output_schema={"items": "array", "total": "int", "next_cursor": "string?"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s,
                    lambda conn: list_resources(
                        conn,
                        limit=_strict_int(a.get("limit"), field="limit", default=20),
                        cursor=a.get("cursor"),
                        filters=a.get("filters"),
                        library_root=s.cfg.library_root,
                    ),
                ),
            ),
            CapabilitySpec(
                id="resources.resolve",
                domain="resources",
                title=tr("定位目标收藏", "Resolve Target Item"),
                description=tr(
                    "按 ID、BV 号、链接、当前版本或最近焦点解析唯一目标，多候选时返回消歧清单。",
                    "Resolve a unique item by ID, URL, snapshot, or recent focus; "
                    "returns candidates if ambiguous.",
                ),
                input_schema={
                    "query": "string?",
                    "resource_id": "string?",
                    "capture_id": "string?",
                    "native_id": "string?",
                    "video_only": "bool?",
                },
                output_schema={
                    "status": "resolved|ambiguous|not_found",
                    "match": "object?",
                    "candidates": "array",
                },
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, c, a: _with_conn(
                    s,
                    lambda conn: resolve_resource(
                        conn,
                        c,
                        query=str(a.get("query") or ""),
                        resource_id=a.get("resource_id"),
                        capture_id=a.get("capture_id"),
                        native_id=a.get("native_id"),
                        video_only=_strict_bool(
                            a.get("video_only"), field="video_only", default=False
                        ),
                    ),
                ),
            ),
            CapabilitySpec(
                id="resources.inspect",
                domain="resources",
                title=tr("检查收藏与转写状态", "Inspect Item & Transcription Status"),
                description=tr(
                    "精确读取某一版本的正文来源构成、缺失项、转写状态和可执行动作。",
                    "Inspect a snapshot's text sources, missing items, "
                    "transcription state, and actions.",
                ),
                input_schema={
                    "resource_id": "string?",
                    "capture_id": "string?",
                    "native_id": "string?",
                    "probe_provider": "bool?",
                },
                output_schema={
                    "resource_id": "string",
                    "capture_id": "string?",
                    "content": "object",
                    "transcription": "object",
                    "available_actions": "array",
                },
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s,
                    lambda conn: inspect_resource(
                        conn,
                        s.cfg.library_root,
                        s.policy,
                        resource_id=a.get("resource_id"),
                        capture_id=a.get("capture_id"),
                        native_id=a.get("native_id"),
                        probe_provider=_strict_bool(
                            a.get("probe_provider"), field="probe_provider", default=False
                        ),
                    ),
                ),
            ),
            CapabilitySpec(
                id="library.search",
                domain="resources",
                title=tr("检索收藏库", "Search Library"),
                description=tr(
                    "关键词检索本地收藏，返回带出处的短片段。",
                    "Search the local library by keyword and return cited excerpts.",
                ),
                input_schema={"query": "string", "limit": "int?"},
                output_schema={"hits": "array", "total": "int"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s,
                    lambda conn: search_library(
                        conn,
                        str(a.get("query") or ""),
                        limit=_strict_int(a.get("limit"), field="limit", default=10),
                    ),
                ),
            ),
            CapabilitySpec(
                id="documents.read",
                domain="resources",
                title=tr("读取正文片段", "Read Document Blocks"),
                description=tr(
                    "按版本分页读取正文块。", "Read paginated document blocks for a snapshot."
                ),
                input_schema={
                    "resource_id": "string?",
                    "capture_id": "string?",
                    "cursor": "string?",
                    "limit": "int?",
                },
                output_schema={"blocks": "array", "next_cursor": "string?"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s,
                    lambda conn: documents_read(
                        conn,
                        s.cfg.library_root,
                        resource_id=a.get("resource_id"),
                        capture_id=a.get("capture_id"),
                        cursor=a.get("cursor"),
                        limit=_strict_int(a.get("limit"), field="limit", default=20),
                        section=a.get("section"),
                        around_doc_id=a.get("around_doc_id"),
                        before=_strict_int(a.get("before"), field="before", default=0),
                        after=_strict_int(a.get("after"), field="after", default=0),
                    ),
                ),
            ),
            CapabilitySpec(
                id="sources.read",
                domain="resources",
                title=tr("读取来源记录", "Read Source Metadata"),
                description=tr(
                    "查看版本的原始来源信息。", "Read original source records for a snapshot."
                ),
                input_schema={"resource_id": "string?", "capture_id": "string?"},
                output_schema={"sources": "array"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s,
                    lambda conn: sources_read(
                        conn, resource_id=a.get("resource_id"), capture_id=a.get("capture_id")
                    ),
                ),
            ),
            CapabilitySpec(
                id="video.transcription.status",
                domain="video",
                title=tr("查看视频转写状态", "Check Video Transcription Status"),
                description=tr(
                    "检查视频是否已有平台字幕、本地转写、部分转写或正在等待授权。",
                    "Check whether a video has subtitles, local transcription, "
                    "partial transcript, or awaits approval.",
                ),
                input_schema={
                    "resource_id": "string?",
                    "capture_id": "string?",
                    "native_id": "string?",
                    "probe_provider": "bool?",
                },
                output_schema={"transcription": "object", "content": "object"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s,
                    lambda conn: transcription_status(
                        conn,
                        s.cfg.library_root,
                        s.policy,
                        resource_id=a.get("resource_id"),
                        capture_id=a.get("capture_id"),
                        native_id=a.get("native_id"),
                        probe_provider=_strict_bool(
                            a.get("probe_provider"), field="probe_provider", default=False
                        ),
                    ),
                ),
            ),
            CapabilitySpec(
                id="video.transcription.request",
                domain="video",
                title=tr("申请本地转写", "Request Local Transcription"),
                description=tr(
                    "创建等待人类确认的本地转写请求，不自行授权也不直接开始下载或转写。",
                    "Create a local transcription request awaiting human confirmation "
                    "without starting execution.",
                ),
                input_schema={
                    "resource_id": "string",
                    "capture_id": "string?",
                    "keep_audio": "bool?",
                    "idempotency_key": "string?",
                },
                output_schema={"action_id": "string?", "state": "string", "executed": "bool"},
                effects=("writes_action_request",),
                allowed_callers=_REQUEST_CALLERS,
                confirmation="trusted_human",
                idempotency="unique_active_per_target",
                availability=_asr_availability,
                handler=lambda s, c, a: transcription_request(
                    s,
                    c,
                    resource_id=str(a["resource_id"]),
                    capture_id=a.get("capture_id"),
                    keep_audio=_strict_bool(a.get("keep_audio"), field="keep_audio", default=False),
                    idempotency_key=a.get("idempotency_key"),
                ),
            ),
            CapabilitySpec(
                id="actions.get",
                domain="actions",
                title=tr("查看动作请求", "Get Action Request"),
                description=tr(
                    "查询某个确认卡或转写动作的实时状态与进度事件。",
                    "Inspect the current state and progress events of an action request.",
                ),
                input_schema={"action_id": "string"},
                output_schema={"action_id": "string", "state": "string", "events": "array"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s, lambda conn: get_action(conn, str(a["action_id"]))
                ),
            ),
            CapabilitySpec(
                id="actions.list",
                domain="actions",
                title=tr("列出动作请求", "List Action Requests"),
                description=tr(
                    "列出待确认、执行中或已完成的动作请求。",
                    "List pending, running, or completed action requests.",
                ),
                input_schema={"states": "array?", "resource_id": "string?", "limit": "int?"},
                output_schema={"items": "array"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s,
                    lambda conn: {
                        "items": list_actions(
                            conn,
                            states=tuple(a["states"]) if a.get("states") else None,
                            resource_id=a.get("resource_id"),
                            limit=_strict_int(a.get("limit"), field="limit", default=20),
                        )
                    },
                ),
            ),
            CapabilitySpec(
                id="actions.confirm",
                domain="actions",
                title=tr("确认并启动动作", "Confirm & Start Action"),
                description=tr(
                    "仅限可信桌面确认：绑定精确版本签发单次授权并入队执行。",
                    "Trusted desktop confirmation only: issue a single-snapshot grant "
                    "and enqueue execution.",
                ),
                input_schema={
                    "action_id": "string",
                    "expected_resource_id": "string?",
                    "expected_capture_id": "string?",
                    "keep_audio": "bool?",
                },
                output_schema={
                    "action_id": "string",
                    "execution_job_id": "string",
                    "state": "string",
                },
                effects=("grants_authorization", "enqueues_asr"),
                allowed_callers=_HUMAN_ONLY,
                confirmation="trusted_human",
                idempotency="single_transition",
                availability=_asr_availability,
                handler=lambda s, c, a: confirm_action(
                    s,
                    c,
                    action_id=str(a["action_id"]),
                    expected_resource_id=a.get("expected_resource_id"),
                    expected_capture_id=a.get("expected_capture_id"),
                    keep_audio=a.get("keep_audio"),
                ),
            ),
            CapabilitySpec(
                id="actions.reject",
                domain="actions",
                title=tr("拒绝动作请求", "Reject Action Request"),
                description=tr(
                    "仅限可信桌面确认：拒绝待确认请求。",
                    "Trusted desktop confirmation only: reject a pending request.",
                ),
                input_schema={"action_id": "string"},
                output_schema={"action_id": "string", "state": "string"},
                effects=("updates_action_state",),
                allowed_callers=_HUMAN_ONLY,
                confirmation="trusted_human",
                idempotency="single_transition",
                availability=_always_available,
                handler=lambda s, c, a: reject_action(s, c, action_id=str(a["action_id"])),
            ),
            CapabilitySpec(
                id="actions.cancel",
                domain="actions",
                title=tr("取消动作与任务", "Cancel Action & Job"),
                description=tr(
                    "取消待确认或进行中的动作并撤销其授权。",
                    "Cancel a pending or active action and revoke its grant.",
                ),
                input_schema={"action_id": "string"},
                output_schema={"action_id": "string", "state": "string"},
                effects=("revokes_authorization", "cancels_job"),
                allowed_callers=frozenset({"desktop", "desktop_human", "cli"}),
                confirmation="none",
                idempotency="single_transition",
                availability=_always_available,
                handler=lambda s, c, a: cancel_action(s, c, action_id=str(a["action_id"])),
            ),
            CapabilitySpec(
                id="jobs.get",
                domain="jobs",
                title=tr("查看任务状态", "Get Job Status"),
                description=tr(
                    "按 job_id 查询任务状态与脱敏错误类别。",
                    "Inspect a job's status and sanitized error category by job_id.",
                ),
                input_schema={"job_id": "string"},
                output_schema={"job_id": "string", "state": "string"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s, lambda conn: jobs_get(conn, str(a["job_id"]))
                ),
            ),
            CapabilitySpec(
                id="jobs.list",
                domain="jobs",
                title=tr("列出任务", "List Jobs"),
                description=tr(
                    "按资源、类型或状态查询任务列表。",
                    "List jobs filtered by resource, kind, or state.",
                ),
                input_schema={
                    "resource_id": "string?",
                    "kind": "string?",
                    "state": "string?",
                    "limit": "int?",
                },
                output_schema={"items": "array"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, a: _with_conn(
                    s,
                    lambda conn: {
                        "items": jobs_list(
                            conn,
                            resource_id=a.get("resource_id"),
                            kind=a.get("kind"),
                            state=a.get("state"),
                            limit=_strict_int(a.get("limit"), field="limit", default=20),
                        )
                    },
                ),
            ),
            CapabilitySpec(
                id="summary.request",
                domain="processing",
                title=tr("申请生成摘要", "Request Summary"),
                description=tr(
                    "为已有正文的版本登记摘要任务。",
                    "Enqueue a summary job for a snapshot with readable text.",
                ),
                input_schema={"resource_id": "string?", "capture_id": "string?", "fresh": "bool?"},
                output_schema={"ok": "bool", "job_id": "string?", "status": "string"},
                effects=("enqueues_summary",),
                allowed_callers=_REQUEST_CALLERS,
                confirmation="none",
                idempotency="dedup_active_job",
                availability=_cloud_availability,
                handler=lambda s, _c, a: request_summary(
                    s,
                    resource_id=a.get("resource_id"),
                    capture_id=a.get("capture_id"),
                    fresh=_strict_bool(a.get("fresh"), field="fresh", default=False),
                ),
            ),
            CapabilitySpec(
                id="translation.request",
                domain="processing",
                title=tr("申请翻译", "Request Translation"),
                description=tr(
                    "为已有正文的版本登记翻译任务。",
                    "Enqueue a translation job for a snapshot with readable text.",
                ),
                input_schema={"resource_id": "string?", "capture_id": "string?"},
                output_schema={"ok": "bool", "queued": "bool", "status": "string"},
                effects=("enqueues_translation",),
                allowed_callers=_REQUEST_CALLERS,
                confirmation="none",
                idempotency="dedup_active_job",
                availability=_cloud_availability,
                handler=lambda s, _c, a: request_translation_cap(
                    s, resource_id=a.get("resource_id"), capture_id=a.get("capture_id")
                ),
            ),
            CapabilitySpec(
                id="index.request",
                domain="processing",
                title=tr("申请重建索引", "Request Index Rebuild"),
                description=tr(
                    "为已有正文的版本登记离线向量索引任务。",
                    "Enqueue an offline vector indexing job for a snapshot.",
                ),
                input_schema={"resource_id": "string?", "capture_id": "string?"},
                output_schema={"ok": "bool", "job_id": "string?", "status": "string"},
                effects=("enqueues_index",),
                allowed_callers=_REQUEST_CALLERS,
                confirmation="none",
                idempotency="dedup_active_job",
                availability=_always_available,
                handler=lambda s, _c, a: request_index(
                    s, resource_id=a.get("resource_id"), capture_id=a.get("capture_id")
                ),
            ),
            CapabilitySpec(
                id="capture.request",
                domain="capture",
                title=tr("收藏链接", "Capture Link"),
                description=tr(
                    "提交公开链接进入收藏流程（不触发未授权音频下载或转写）。",
                    "Submit a public URL for capture "
                    "(never triggers unapproved audio download or ASR).",
                ),
                input_schema={"url": "string", "note": "string?", "intent": "string?"},
                output_schema={
                    "resource_id": "string?",
                    "capture_id": "string?",
                    "state": "string?",
                },
                effects=("fetches_public_url", "writes_catalog"),
                allowed_callers=_REQUEST_CALLERS,
                confirmation="none",
                idempotency="url_dedup",
                availability=_always_available,
                handler=lambda s, _c, a: capture_request(
                    s,
                    url=str(a["url"]),
                    note=str(a.get("note") or ""),
                    intent=str(a.get("intent") or "page"),
                ),
            ),
            CapabilitySpec(
                id="topics.list",
                domain="organization",
                title=tr("列出专题", "List Topics"),
                description=tr("列出所有专题及其名称。", "List all topics and their names."),
                input_schema={},
                output_schema={"items": "array", "total": "int"},
                effects=("read_only",),
                allowed_callers=_READ_CALLERS,
                confirmation="none",
                idempotency="pure_read",
                availability=_always_available,
                handler=lambda s, _c, _a: _with_conn(s, topics_list),
            ),
            CapabilitySpec(
                id="notes.propose",
                domain="organization",
                title=tr("提出笔记建议", "Propose Note"),
                description=tr(
                    "登记待用户确认的 Agent 笔记建议，不覆盖个人笔记。",
                    "Record a pending agent note proposal without overwriting user notes.",
                ),
                input_schema={
                    "resource_id": "string",
                    "body": "string",
                    "capture_id": "string?",
                    "doc_id": "string?",
                },
                output_schema={"note_id": "string", "status": "string"},
                effects=("writes_pending_note",),
                allowed_callers=frozenset({"desktop", "agent", "mcp"}),
                confirmation="none",
                idempotency="append_pending",
                availability=_always_available,
                handler=lambda s, _c, a: notes_propose(
                    s,
                    resource_id=str(a["resource_id"]),
                    body=str(a["body"]),
                    capture_id=a.get("capture_id"),
                    doc_id=a.get("doc_id"),
                ),
            ),
        ]
    )
    from siftark.plugins import get_vault_provider

    if get_vault_provider() is not None:
        reg.extend(
            [
                CapabilitySpec(
                    id="xvault.status",
                    domain="xvault",
                    title=tr("查看 X 归档状态", "Inspect X Archive Status"),
                    description=tr(
                        "只读查看 X 深度资料库同步与缺口统计。",
                        "Read-only status and gap counts for the X archive.",
                    ),
                    input_schema={},
                    output_schema={"counts": "object"},
                    effects=("read_only",),
                    allowed_callers=_READ_CALLERS,
                    confirmation="none",
                    idempotency="pure_read",
                    availability=_vault_availability,
                    handler=lambda s, _c, _a: xvault_status(s),
                ),
                CapabilitySpec(
                    id="xvault.query",
                    domain="xvault",
                    title=tr("查询 X 归档资料", "Query X Archive"),
                    description=tr(
                        "仅在涉及 X 书签与归档时查询本机只读 X 资料。",
                        "Query local read-only X archive records when relevant.",
                    ),
                    input_schema={"kind": "string"},
                    output_schema={"items": "array"},
                    effects=("read_only",),
                    allowed_callers=_READ_CALLERS,
                    confirmation="none",
                    idempotency="pure_read",
                    availability=_vault_availability,
                    handler=lambda s, _c, a: xvault_query(s, **a),
                ),
            ]
        )
    registry = CapabilityRegistry(reg)
    return registry


def _strict_bool(value: Any, *, field: str, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(
            tr(
                f"参数 {field} 必须是布尔值（true/false）。",
                f"Parameter {field} must be a boolean (true/false).",
            )
        )
    return value


def _strict_int(value: Any, *, field: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            tr(f"参数 {field} 必须是整数。", f"Parameter {field} must be an integer.")
        )
    return value


def _with_conn(service: Any, fn: Any) -> dict[str, Any]:
    with service.catalog_connection() as conn:
        return fn(conn)
