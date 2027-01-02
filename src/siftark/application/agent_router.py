"""Deterministic local-first routing before cloud LLM binding.

Handles high-confidence software status, capability discovery, daily butler
lists, and explicit transcription action requests with zero model calls and
zero X Vault queries. Research/content questions still flow through the
existing Pydantic AI + Harness citation pipeline.
"""

from __future__ import annotations

import re
from typing import Any

from siftark.application.capabilities import (
    FocusRef,
    InteractionContext,
    build_registry,
    request_transcription_action,
)
from siftark.application.capabilities.resources import resolve_resource
from siftark.service.resource_state import _provider_readiness, inspect_resource_state

__all__ = ["route_local_turn"]

_CAPABILITY_RE = re.compile(
    r"(纸燕|siftark|软件|你|这个\s*app).{0,8}"
    r"(能做什么|有什么能力|有哪些能力|有哪些功能|有什么功能|支持哪些功能|支持什么功能|"
    r"支持.*转写|怎么转写|如何转写|能帮我干嘛)",
    re.I,
)
_LIST_UNTRANSCRIBED_RE = re.compile(
    r"(最近|哪些|列出|还有哪些|盘点).{0,12}(视频|音频|播客).{0,12}(没(有)?转写|未转写|没字幕|没整理|待转写|等待授权)",
    re.I,
)
_LIST_PENDING_RE = re.compile(
    r"(有哪些|查看|列出|还有).{0,8}(待确认|等待确认|待授权|待处理).{0,6}(操作|动作|转写|请求)",
    re.I,
)
_TRANSCRIBE_STATUS_RE = re.compile(
    r"(转写了吗|还没(有)?转写|未转写|有没有转写|是否已?转写|转写状态|转写进度|"
    r"asr\s*(进度|状态)|有(没有)?字幕|没(有)?字幕|文字稿|已经转写)",
    re.I,
)
_TRANSCRIBE_NEGATION_RE = re.compile(
    r"(?:不要|别|不用|不需要|无需|不必|先不|暂不|不想|切勿|取消|停止|暂停|不(?:要|去)?)\s*"
    r"(?:帮我|给我|替我|把这条|把这|再|自动|本地)?\s*"
    r"(?:转写|转成文字|转为文字|转文字|语音转文字|本地转写|提取文字稿|生成文字稿)",
    re.I,
)
_TRANSCRIBE_QUESTION_TAIL_RE = re.compile(r"(?:吗|吧|呢|没|了没|了吗|么)\s*[?？。！!]*$")
_TRANSCRIBE_REQUEST_RE = re.compile(
    r"(帮我|请|麻烦|给|把|替我)?.{0,14}"
    r"(转写|转成文字|转为文字|转文字|语音转文字|本地转写|提取文字稿|生成文字稿)"
    r"(一下|吧|出来|这条|这个)?",
    re.I,
)
_CONTENT_READ_HINT_RE = re.compile(
    r"(讲了什么|讲啥|总结一下内容|核心观点|主要观点|核心内容|主要内容|主要讲|内容是什么|"
    r"摘要|概括|要点|有哪些方法|提到了哪些|怎么评价|解释一下|分析一下|对比|比较|里面说|说了啥|说了什么)",
    re.I,
)
_SUMMARY_CHAIN_RE = re.compile(r"(转好后|转完后|转写后|之后).{0,8}(总结|摘要|概括)", re.I)
_ORDINAL_MAP = {
    "1": 1,
    "一": 1,
    "2": 2,
    "二": 2,
    "两": 2,
    "3": 3,
    "三": 3,
    "4": 4,
    "四": 4,
    "5": 5,
    "五": 5,
    "6": 6,
    "六": 6,
    "7": 7,
    "七": 7,
    "8": 8,
    "八": 8,
    "9": 9,
    "九": 9,
}
_ORDINAL_RE = re.compile(
    r"^\s*(?:第|选|看)?\s*([1-9一二两三四五六七八九])\s*(?:个|条|项)?\s*[。！!.]?\s*$"
)


def _capture_adapter_for_state(service: Any, capture_id: str | None) -> str:
    if not capture_id:
        return ""
    with service.catalog_connection() as conn:
        row = conn.execute(
            "SELECT adapter FROM captures WHERE capture_id=?", (capture_id,)
        ).fetchone()
    return str(row["adapter"] or "") if row is not None else ""


def _cloud_auto_summary_enabled(policy: Any) -> bool:
    if policy is None or getattr(policy, "llm", None) is None:
        return False
    perms = getattr(policy, "permissions_default", None)
    if not bool(getattr(perms, "cloud_processing", False)):
        return False
    from siftark.summarize.llm import is_local_loopback_llm

    return not is_local_loopback_llm(policy)


def _format_status_response(
    state: dict[str, Any],
    *,
    ask_summary_chain: bool,
    capture_adapter: str = "",
    cloud_auto_summary: bool = False,
) -> str:
    t = state["transcription"]
    t_state = t["state"]
    title = state["title"] or state["native_id"] or "这条视频"
    readiness = t["provider_readiness"]
    ready_local = readiness["endpoint_mode"] == "local"
    coverage_mode = state.get("coverage") or ""
    is_legacy_browser = capture_adapter in ("browser_page", "browser_clip")
    summary_clause = (
        "（不做画面分析，默认不长期保留音频；如已开启云端处理，转写完成后会按你的设置自动生成摘要）"
        if cloud_auto_summary
        else "（不做画面分析，默认不长期保留音频；不会自动发给云端摘要模型）"
    )

    if t_state == "has_platform_subtitle":
        blocks = state["content"]["readable_blocks"]
        lines = [
            "**已有平台字幕。**",
            "",
            f"《{title}》已经保存了可用的平台字幕（共 {blocks} 段），"
            "可以直接阅读、检索和提问，不需要再跑本地转写。",
        ]
    elif t_state == "transcribed_local":
        blocks = state["content"]["readable_blocks"]
        lines = [
            "**已经完成本地转写。**",
            "",
            f"《{title}》已有完整的本地文字稿（共 {blocks} 段），"
            "可以直接阅读、检索和基于内容提问。",
        ]
    elif t_state == "transcribed_partial":
        blocks = state["content"]["readable_blocks"]
        lines = [
            "**已完成部分本地转写。**",
            "",
            f"《{title}》目前已有 {blocks} 段转写内容，但仍有缺失区间。"
            "如需补齐，请更换模型或清理本地转写缓存后再确认重跑（同参数会复用旧缓存）。",
        ]
    elif t_state == "running":
        ev = (t.get("active_action") or {}).get("latest_event") or {}
        detail = ev.get("detail") or {}
        seg_hint = (
            f"（第 {detail['segment']}/{detail['total_segments']} 段）"
            if detail.get("segment") and detail.get("total_segments")
            else ""
        )
        lines = [
            "**正在本机转写。**",
            "",
            f"《{title}》的本地转写正在进行中{seg_hint}，完成后会自动保存文字稿并更新检索索引。",
        ]
    elif t_state == "queued":
        lines = [
            "**已授权，正在等待本机转写。**",
            "",
            f"《{title}》已加入本地转写队列，轮到后会自动获取音频并生成文字稿。",
        ]
    elif t_state == "failed":
        lines = [
            "**尚未完成转写（上次失败）。**",
            "",
            f"《{title}》上次本地转写没有成功。你可以检查本机转写服务后，点击下方卡片重新发起。",
        ]
    elif t_state == "other_capture_transcribed":
        lines = [
            "**当前版本还没有转写。**",
            "",
            f"《{title}》的当前收藏版本没有文字稿，但同一视频的历史版本已有转写内容。如需转写当前版本，请在下方确认。",
        ]
    elif t_state == "not_applicable":
        lines = [
            "**这条收藏不是视频，不需要转写。**",
            "",
            f"《{title}》当前有 {state['content']['readable_blocks']} 段可读内容。",
        ]
    elif t_state == "inconsistent":
        lines = [
            "**状态待核对。**",
            "",
            f"《{title}》检测到转写文件记录，但正文块尚未同步完成。请先打开资料页检查。",
        ]
    else:
        # awaiting_authorization
        if is_legacy_browser:
            guidance = (
                "你可以先点击「重新解析为标准视频」；如果仍无字幕，"
                "我可以获取音频并使用本机转写服务生成文字稿"
                f"{summary_clause}。"
                if t["can_request_local"] and ready_local
                else (
                    "你可以先点击「重新解析为标准视频」，"
                    "或在「视频与转写」设置中检查本机转写服务。"
                )
                if t["can_request_local"]
                else "你可以先点击「重新解析为标准视频」，或导入字幕/本地媒体文件。"
            )
            lines = [
                "**还没有字幕或转写稿。**",
                "",
                f"这条视频《{title}》目前是通过浏览器保存的网页可见文字，"
                "不包含视频字幕或语音转写稿。",
                "",
                guidance,
            ]
        elif coverage_mode == "metadata_only":
            if t["can_request_local"] and ready_local:
                lines = [
                    "**还没有转写。**",
                    "",
                    f"这条视频《{title}》目前只保存了基本信息，"
                    "未取得可用的平台字幕，正在等待转写授权。",
                    "",
                    "我可以获取这条视频的音频，并使用本机转写服务生成文字稿"
                    f"{summary_clause}。",
                ]
            elif t["can_request_local"]:
                lines = [
                    "**还没有转写。**",
                    "",
                    f"这条视频《{title}》目前只保存了基本信息，未取得可用的平台字幕；"
                    "当前尚未配置可用的本机回环转写服务，请先打开「视频与转写」设置检查。",
                ]
            else:
                lines = [
                    "**还没有转写。**",
                    "",
                    f"《{title}》目前还没有字幕或文字稿，且当前平台暂不支持自动下载音频，可以打开资料页导入字幕或本地媒体文件。",
                ]
        elif t["can_request_local"] and ready_local:
            lines = [
                "**还没有转写。**",
                "",
                f"这条视频《{title}》目前虽保存了部分页面内容，但尚未取得可用的字幕或语音转写稿。",
                "",
                "我可以获取这条视频的音频，并使用本机转写服务生成文字稿"
                f"{summary_clause}。",
            ]
        elif t["can_request_local"]:
            lines = [
                "**还没有转写。**",
                "",
                f"这条视频《{title}》尚未取得可用的字幕或语音转写稿；"
                "当前尚未配置可用的本机回环转写服务，请先打开「视频与转写」设置检查。",
            ]
        else:
            lines = [
                "**还没有转写。**",
                "",
                f"《{title}》目前还没有字幕或文字稿，且当前平台暂不支持自动下载音频，可以打开资料页导入字幕或本地媒体文件。",
            ]

    if ask_summary_chain:
        chain_note = (
            "关于转写后的摘要：你当前已开启云端处理权限，完成本地转写后会按你的设置自动生成摘要；"
            "如需避免自动外发，请先在「AI 与用量」中关闭云端处理。"
            if cloud_auto_summary
            else (
                "关于转写后的摘要：完成本地转写后，如果需要使用云端模型生成摘要，"
                "需要再单独确认一次，我不会自动把文字稿发给云端。"
            )
        )
        lines.extend(["", chain_note])
    return "\n".join(lines)


def _action_card_ref(
    action: dict[str, Any] | None, *, readiness_mode: str
) -> dict[str, Any] | None:
    if not action:
        return None
    return {
        "action_id": action["action_id"],
        "action_kind": action["action_kind"],
        "resource_id": action["resource_id"],
        "capture_id": action["capture_id"],
        "state": action["state"],
        "summary_text": action.get("summary_text") or "",
        "error_category": action.get("error_category"),
        "local_ready": readiness_mode == "local",
    }


def _candidate_card(c: dict[str, Any]) -> dict[str, Any]:
    return {
        "resource_id": c["resource_id"],
        "capture_id": c.get("capture_id"),
        "title": c.get("title") or c.get("native_id") or "未命名视频",
        "platform": c.get("platform") or "",
        "native_id": c.get("native_id") or "",
        "captured_at": c.get("captured_at") or "",
    }


def _untranscribed_list_reply(service: Any, ctx: InteractionContext) -> dict[str, Any]:
    from siftark.catalog.evidence import SOURCE_TITLE_SQL
    from siftark.service.resource_state import video_platforms

    vplats = sorted(video_platforms())
    placeholders = ",".join("?" for _ in vplats)
    with service.catalog_connection() as conn:
        clauses = [
            "(r.content_type='video' OR "
            "(COALESCE(r.content_type, 'unknown') IN ('', 'unknown') "
            f"AND r.platform IN ({placeholders})))"
        ]
        params: list[object] = list(vplats)
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_user_state'"
        ).fetchone():
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM resource_user_state s "
                "WHERE s.resource_id=r.resource_id AND s.removed_at IS NOT NULL)"
            )
        if ctx.capture_id:
            clauses.append("c.capture_id=?")
            params.append(ctx.capture_id)
        if (
            ctx.topic_id
            and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='topic_members'"
            ).fetchone()
        ):
            clauses.append(
                "EXISTS (SELECT 1 FROM topic_members tm "
                "WHERE tm.topic_id=? AND tm.resource_id=r.resource_id)"
            )
            params.append(ctx.topic_id)
        # Filter out videos that already have a complete subtitle/ASR transcript
        # BEFORE applying LIMIT so older untranscribed videos are never hidden.
        clauses.append(
            "NOT (c.coverage_complete = 1 AND EXISTS ("
            "  SELECT 1 FROM documents d WHERE d.capture_id=c.capture_id"
            "  AND d.origin IN ('ai_subtitle','manual_subtitle','asr')"
            "  AND TRIM(d.text) <> ''"
            "))"
        )
        rows = conn.execute(
            f"SELECT r.resource_id, ({SOURCE_TITLE_SQL}) AS safe_title, r.platform, r.native_id, "
            "c.capture_id, c.captured_at "
            "FROM resources r JOIN captures c ON c.capture_id=("
            "  SELECT capture_id FROM captures WHERE resource_id=r.resource_id "
            "  ORDER BY captured_at DESC, capture_id DESC LIMIT 1"
            f") WHERE {' AND '.join(clauses)} ORDER BY c.captured_at DESC LIMIT 200",
            params,
        ).fetchall()
        pending_items: list[dict[str, Any]] = []
        for row in rows:
            st = inspect_resource_state(
                conn,
                service.cfg.library_root,
                service.policy,
                resource_id=row["resource_id"],
                capture_id=row["capture_id"],
                probe_provider=False,
            )
            if st["transcription"]["state"] in ("awaiting_authorization", "failed"):
                pending_items.append(
                    {
                        "resource_id": st["resource_id"],
                        "capture_id": st["capture_id"],
                        "title": st["title"] or st["native_id"],
                        "platform": st["platform"],
                        "native_id": st["native_id"],
                        "captured_at": st["captured_at"] or "",
                    }
                )
                if len(pending_items) >= 20:
                    break
    if not pending_items:
        return {
            "text": "最近收藏的视频都已经具备字幕或转写内容，暂时没有等待转写的视频。",
            "sources": [],
            "action_cards": [],
            "candidates": [],
            "intent": "list_untranscribed",
        }
    lines = [f"最近有 **{len(pending_items)}** 条视频还没有字幕或转写稿：", ""]
    for idx, item in enumerate(pending_items[:8], start=1):
        lines.append(f"{idx}. {item['title']}（{item['platform']}）")
    lines.extend(["", "点击下方任意条目即可打开查看或发起本地转写。"])
    return {
        "text": "\n".join(lines),
        "sources": [],
        "action_cards": [],
        "candidates": pending_items[:8],
        "intent": "list_untranscribed",
    }


def _pending_actions_reply(service: Any, ctx: InteractionContext) -> dict[str, Any]:
    with service.catalog_connection() as conn:
        clauses = ["a.state IN ('pending_confirmation','queued','running')"]
        params: list[object] = []
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_user_state'"
        ).fetchone():
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM resource_user_state s "
                "WHERE s.resource_id=a.resource_id AND s.removed_at IS NOT NULL)"
            )
        if ctx.capture_id:
            clauses.append("a.capture_id=?")
            params.append(ctx.capture_id)
        if (
            ctx.topic_id
            and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='topic_members'"
            ).fetchone()
        ):
            clauses.append(
                "EXISTS (SELECT 1 FROM topic_members tm "
                "WHERE tm.topic_id=? AND tm.resource_id=a.resource_id)"
            )
            params.append(ctx.topic_id)
        rows = conn.execute(
            f"SELECT a.* FROM action_requests a WHERE {' AND '.join(clauses)} "
            "ORDER BY a.updated_at DESC LIMIT 10",
            params,
        ).fetchall()
    if not rows:
        return {
            "text": "当前没有等待确认或正在执行的转写操作。",
            "sources": [],
            "action_cards": [],
            "candidates": [],
            "intent": "list_pending_actions",
        }
    readiness = _provider_readiness(service.policy, probe_provider=False)
    local_ready = (
        readiness["endpoint_mode"] == "local" and readiness["status"] != "model_missing"
    )
    cards = [
        {
            "action_id": r["action_id"],
            "action_kind": r["action_kind"],
            "resource_id": r["resource_id"],
            "capture_id": r["capture_id"],
            "state": r["state"],
            "summary_text": r["summary_text"] or "",
            "error_category": r["error_category"],
            "local_ready": local_ready,
        }
        for r in rows
    ]
    return {
        "text": f"目前有 **{len(cards)}** 项待确认或进行中的操作，可以在下方卡片直接处理。",
        "sources": [],
        "action_cards": cards,
        "candidates": [],
        "intent": "list_pending_actions",
    }


def _session_candidate_pick(
    service: Any, session_id: str | None, text: str
) -> tuple[dict[str, Any], bool] | None:
    if not session_id:
        return None
    m = _ORDINAL_RE.match(text)
    if not m:
        return None
    idx = _ORDINAL_MAP.get(m.group(1))
    if not idx:
        return None
    import json as _json

    with service.catalog_connection() as conn:
        row = conn.execute(
            "SELECT events_json FROM agent_runs WHERE session_id=? AND state='completed' "
            "ORDER BY created_at DESC, run_id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    if row is None or not row[0]:
        return None
    try:
        events = _json.loads(row[0])
    except ValueError:
        return None
    if not isinstance(events, list):
        return None
    for ev in events:
        if isinstance(ev, dict) and isinstance(ev.get("local_turn"), dict):
            turn = ev["local_turn"]
            cands = turn.get("candidates") or []
            if 1 <= idx <= len(cands) and isinstance(cands[idx - 1], dict):
                return cands[idx - 1], bool(turn.get("disambiguate_request", True))
    return None


def route_local_turn(
    service: Any,
    *,
    question: str,
    scope: dict[str, str],
    focus: dict[str, Any] | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    caller: str = "agent",
) -> dict[str, Any] | None:
    """Return a deterministic local reply dict, or ``None`` to run cloud Agent."""
    text = question.strip()
    if not text:
        return None

    # 0. Follow-up ordinal reply to a previous disambiguation list
    picked_pair = _session_candidate_pick(service, session_id, text)
    if picked_pair is not None:
        picked, prior_wants_request = picked_pair
        if picked.get("resource_id"):
            focus = {
                "resource_id": picked["resource_id"],
                "capture_id": picked.get("capture_id"),
                "source": "session_disambiguation",
            }
            # Preserve whether the prior disambiguation came from an explicit
            # transcription request vs a read-only status check.
            text = "帮我转写这条视频" if prior_wants_request else "这个视频还没有转写吧？"

    # 1. Capability self-awareness
    if _CAPABILITY_RE.search(text):
        reg = build_registry()
        focus_obj = FocusRef(**focus) if isinstance(focus, dict) else None
        ctx = InteractionContext(
            caller="agent",
            scope_kind="capture"
            if scope.get("capture")
            else "topic"
            if scope.get("topic")
            else "library",
            capture_id=scope.get("capture"),
            topic_id=scope.get("topic"),
            session_id=session_id,
            run_id=run_id,
            focus=focus_obj,
        )
        info = reg.invoke("system.capabilities", service, ctx, {"probe_asr": False})
        asr_info = info["readiness"]["local_asr"]
        auto_label = "已开启" if asr_info["auto_transcription_enabled"] else "默认关闭"
        mode_label = "已配置本机地址" if asr_info["endpoint_mode"] == "local" else "未配置本机地址"
        lines = [
            "我现在可以直接帮你做这些事（无需调用云端模型查状态）：",
            "",
            "- 查看视频是否已有平台字幕、本地转写、缺失项与任务进度",
            "- 发起视频的**本地转写申请**，由你在卡片上确认后再开始"
            "（不做画面分析，不自动发给云端）",
            "- 盘点最近还没转写的视频和待确认操作",
            "- 结合原文和引用回答收藏里的内容问题（走原有严格引文核验）",
            "- 通过正式命令行与 MCP 对外提供同一套受控能力（外部不能自行批准授权）",
            "",
            f"当前本机转写服务：**{mode_label}**；自动本地转写：**{auto_label}**"
            "（可在「AI 与用量 → 视频与转写」中调整）。",
        ]
        return {
            "text": "\n".join(lines),
            "sources": [],
            "action_cards": [],
            "candidates": [],
            "intent": "capabilities",
        }

    # Build shared scope context before butler and resolver routes.
    focus_obj = None
    if isinstance(focus, dict) and (focus.get("resource_id") or focus.get("capture_id")):
        focus_obj = FocusRef(
            resource_id=focus.get("resource_id"),
            capture_id=focus.get("capture_id"),
            job_id=focus.get("job_id"),
            source=str(focus.get("source") or "focus"),
        )
    ctx = InteractionContext(
        caller="agent" if caller == "agent" else "desktop",
        scope_kind="capture"
        if scope.get("capture")
        else "topic"
        if scope.get("topic")
        else "library",
        capture_id=scope.get("capture"),
        topic_id=scope.get("topic"),
        session_id=session_id,
        run_id=run_id,
        focus=focus_obj,
    )

    # 2. Butler list queries (strictly scoped)
    if _LIST_UNTRANSCRIBED_RE.search(text):
        return _untranscribed_list_reply(service, ctx)
    if _LIST_PENDING_RE.search(text):
        return _pending_actions_reply(service, ctx)

    # 3. Video transcription status / explicit transcription request
    is_negated = bool(_TRANSCRIBE_NEGATION_RE.search(text))
    if is_negated:
        # Negated transcription instructions ("不要转写", "别转写") must NEVER create
        # action_requests. If the user also asks a content question, defer to Agent.
        if _CONTENT_READ_HINT_RE.search(text):
            return None
        return {
            "text": "好的，不会为你发起本地转写。",
            "sources": [],
            "action_cards": [],
            "candidates": [],
            "intent": "transcription_declined",
        }
    wants_status = bool(_TRANSCRIBE_STATUS_RE.search(text))
    is_status_question = wants_status or bool(
        re.search(r"转写", text) and _TRANSCRIBE_QUESTION_TAIL_RE.search(text)
    )
    wants_request = (
        bool(_TRANSCRIBE_REQUEST_RE.search(text))
        and not wants_status
        and not is_status_question
    )
    if is_status_question and not wants_status:
        wants_status = True
    ask_summary_chain = bool(_SUMMARY_CHAIN_RE.search(text))
    # Never let a content question on a legacy browser-scraped video treat UI chrome as transcript.
    if not (wants_status or wants_request) and _CONTENT_READ_HINT_RE.search(text):
        with service.catalog_connection() as conn:
            probe_match = resolve_resource(conn, ctx, query=text, video_only=True)
        if probe_match["status"] == "resolved" and probe_match.get("source") in (
            "scope_capture",
            "focus",
            "reader",
            "query_native_id",
            "query_url",
            "explicit_id",
            "explicit_capture",
            "explicit_native_id",
            "session_disambiguation",
        ):
            m_info = probe_match["match"]
            with service.catalog_connection() as conn:
                m_state = inspect_resource_state(
                    conn,
                    service.cfg.library_root,
                    service.policy,
                    resource_id=m_info["resource_id"],
                    capture_id=m_info["capture_id"],
                    probe_provider=False,
                )
            m_adapter = _capture_adapter_for_state(service, m_state.get("capture_id"))
            m_tx = m_state["transcription"]
            if (
                m_adapter in ("browser_page", "browser_clip")
                and not m_state["content"]["platform_subtitle"]
                and not m_state["content"]["asr"]
                and m_tx["state"]
                in ("awaiting_authorization", "failed", "other_capture_transcribed")
            ):
                m_title = m_state["title"] or m_state["native_id"] or "这条视频"
                extra = (
                    "重新解析后若仍无字幕，可在视频页发起本机转写。"
                    if m_tx["can_request_local"]
                    else "重新解析后若仍无字幕，可导入字幕或本地媒体文件。"
                )
                return {
                    "text": (
                        f"**这条视频暂时无法总结内容。**\n\n"
                        f"《{m_title}》目前是通过浏览器剪藏保存的网页可见文字，"
                        "不包含视频字幕或语音转写稿，不能把页面上的导航或杂项文字当成视频内容。\n\n"
                        f"建议先点击「重新解析为标准视频」；{extra}"
                    ),
                    "sources": [],
                    "action_cards": [],
                    "candidates": [],
                    "intent": "video_needs_reparse",
                    "resource_state": m_state,
                }
        return None
    if not (wants_status or wants_request):
        return None

    with service.catalog_connection() as conn:
        resolved = resolve_resource(conn, ctx, query=text, video_only=True)
    if resolved["status"] == "outside_scope":
        return {
            "text": "目标视频不在当前对话或专题范围内，请先切换范围后再查询或转写。",
            "sources": [],
            "action_cards": [],
            "candidates": [],
            "intent": "outside_scope",
        }
    if resolved["status"] == "not_found":
        return {
            "text": (
                "我在当前收藏里没有找到对应的视频。"
                "你可以打开那条视频，或直接告诉我它的标题或链接。"
            ),
            "sources": [],
            "action_cards": [],
            "candidates": [],
            "intent": "transcription_not_found",
        }
    if resolved["status"] == "ambiguous":
        cands = [_candidate_card(c) for c in resolved["candidates"][:5]]
        lines = [
            "我找到多条可能的视频，不敢随便猜是哪一条：",
            "",
        ]
        for idx, c in enumerate(cands, start=1):
            lines.append(f"{idx}. {c['title']}（{c['native_id'] or c['platform']}）")
        lines.extend(["", "请点选下方具体视频，我再帮你查看状态或准备转写确认卡。"])
        return {
            "text": "\n".join(lines),
            "sources": [],
            "action_cards": [],
            "candidates": cands,
            "intent": "transcription_disambiguate",
            "disambiguate_request": wants_request,
        }

    match = resolved["match"]
    with service.catalog_connection() as conn:
        state = inspect_resource_state(
            conn,
            service.cfg.library_root,
            service.policy,
            resource_id=match["resource_id"],
            capture_id=match["capture_id"],
            probe_provider=False,
        )
    t_info = state["transcription"]
    action_cards: list[dict[str, Any]] = []
    # Only explicit affirmative transcription requests may create a new
    # pending_confirmation action_request; status questions are strictly read-only.
    if wants_request and t_info["can_request_local"] and t_info["state"] in (
        "awaiting_authorization",
        "failed",
        "other_capture_transcribed",
        "transcribed_partial",
    ):
        receipt = request_transcription_action(
            service,
            ctx,
            resource_id=state["resource_id"],
            capture_id=state["capture_id"],
        )
        card = _action_card_ref(
            receipt.get("action"),
            readiness_mode=t_info["provider_readiness"]["endpoint_mode"],
        )
        if card is not None:
            action_cards.append(card)
    elif t_info.get("active_action") and t_info["active_action"]["state"] in (
        "pending_confirmation",
        "confirmed",
        "queued",
        "running",
    ):
        card = _action_card_ref(
            t_info["active_action"],
            readiness_mode=t_info["provider_readiness"]["endpoint_mode"],
        )
        if card is not None:
            action_cards.append(card)

    reply_text = _format_status_response(
        state,
        ask_summary_chain=ask_summary_chain,
        capture_adapter=_capture_adapter_for_state(service, state.get("capture_id")),
        cloud_auto_summary=_cloud_auto_summary_enabled(service.policy),
    )
    return {
        "text": reply_text,
        "sources": [],
        "action_cards": action_cards,
        "candidates": [],
        "intent": "transcription_request" if wants_request else "transcription_status",
        "resource_state": state,
    }
