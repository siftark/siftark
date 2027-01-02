"""Run durable conversations through the desktop's coordinated worker (R05-T03)."""

from __future__ import annotations

import os
import threading
from contextlib import suppress
from urllib.parse import urlencode, urlsplit

from siftark.agent import store
from siftark.agent.failures import failure
from siftark.agent.routing import BoundChat, ChoiceError
from siftark.jobs import new_ulid
from siftark.policy import PolicyEngine, permission_scope
from siftark.search.scope import SearchScope
from siftark.summarize.llm import DeepSeekLlmProvider, provider_is_local_loopback


def _owner_alive(owner: str) -> bool:
    try:
        pid = int(owner.split(":", 1)[0])
        os.kill(pid, 0)
        return True
    except (ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


def source_payload(source) -> dict:
    href = "/resource/" + (source.resource_id or "")
    if source.origin == "web":
        parts = urlsplit(source.url or "")
        href = source.url if parts.scheme in ("http", "https") and parts.hostname else "#"
    elif source.origin == "calculation":
        href = ""
    elif source.resource_id and source.capture_id:
        params = {"capture": source.capture_id}
        if source.doc_id:
            params["focus"] = source.doc_id
        href = f"/read/{source.resource_id}?{urlencode(params)}"
        if source.doc_id:
            href += "#rd-" + source.doc_id
    label = (
        "联网补充"
        if source.origin == "web"
        else "个人笔记"
        if (source.origin == "user_note")
        else "计算结果"
        if source.origin == "calculation"
        else "收藏原文"
    )
    if source.origin == "x_vault":
        label = "X 深度资料 · " + source.title
    if source.start_ms is not None:
        seconds = int(source.start_ms) // 1000
        label += f" · {seconds // 60:02d}:{seconds % 60:02d} 附近"
    elif source.ord is not None:
        label += f" · 第 {source.ord + 1} 段"
    return {
        "href": href,
        "title": source.title or "资料",
        "label": label,
        "origin": source.origin,
        "excerpt": source.text[:1200],
        **({"x_ref": source.x_ref} if source.origin == "x_vault" else {}),
    }


class AgentManager:
    def __init__(self, service, runner, *, model=None, run_function=None):
        self.service = service
        self.runner = runner
        self.model = model
        self.run_function = run_function
        self.owner = f"{os.getpid()}:{new_ulid()}"
        self._lock = threading.Lock()
        self._cancel: dict[str, threading.Event] = {}
        self.recover()

    def recover(self) -> None:
        """A dead process never silently repeats a potentially paid request."""
        with self.service.catalog_connection() as conn:
            rows = conn.execute(
                "SELECT run_id,owner FROM agent_runs WHERE state IN ('queued','running')"
            ).fetchall()
            for row in rows:
                if not _owner_alive(row["owner"]):
                    store.finish(
                        conn,
                        row["run_id"],
                        state="interrupted",
                        label="上次回答因软件退出而中断，你可以继续提问。",
                        error_category="interrupted",
                    )

    def submit(
        self,
        *,
        question,
        scope,
        scope_label,
        web_research,
        request_id,
        session_id=None,
        bound: BoundChat | None = None,
    ):
        from siftark.agent.types import sanitize_urls_in_text

        question = sanitize_urls_in_text(question, self.service.cfg.library_root)
        with self.service.catalog_connection() as conn:
            if bound:
                changed = not bound.original
                if session_id:
                    previous = store.last_selection(conn, session_id)
                    changed = previous.get("recipient") != bound.recipient
                sensitive = (
                    web_research
                    or bound.selection.notes
                    or bound.selection.calc
                    or bound.selection.x_vault
                )
                if (changed or sensitive) and not bound.selection.confirmed:
                    raise ChoiceError("请确认本次接收方和权限后再发送。")
            record, created = store.enqueue(
                conn,
                question=question,
                scope=scope,
                scope_label=scope_label,
                web_research=web_research,
                request_id=request_id,
                owner=self.owner,
                selection=bound.metadata() if bound else None,
                session_id=session_id,
            )
        if created:
            event = threading.Event()
            with self._lock:
                self._cancel[record["run_id"]] = event
            self.runner.submit(
                lambda: self._execute(record["run_id"], event, bound),
                event={
                    "type": "agent_run",
                    "run_id": record["run_id"],
                    "session_id": record["session_id"],
                },
            )
        return {
            "session_id": record["session_id"],
            "run_id": record["run_id"],
            "state": record["state"],
            "href": "/search?" + urlencode({"chat": record["session_id"]}),
        }

    def submit_local(
        self,
        *,
        question: str,
        scope: dict[str, str],
        scope_label: str,
        request_id: str,
        reply: dict,
        session_id: str | None = None,
    ) -> dict:
        """Persist a zero-model deterministic local turn without clearing LLM history."""
        import json as _json

        from siftark.agent.types import sanitize_urls_in_text

        clean_q = sanitize_urls_in_text(question, self.service.cfg.library_root)
        with self.service.catalog_connection() as conn:
            record, created = store.enqueue(
                conn,
                question=clean_q,
                scope=scope,
                scope_label=scope_label,
                web_research=False,
                request_id=request_id,
                owner=self.owner,
                selection=None,
                session_id=session_id,
            )
            if created:
                meta = {
                    "label": "本机状态",
                    "detail": "未调用云端模型",
                    "created_at": store.now(),
                    "local_turn": {
                        "intent": reply.get("intent") or "local",
                        "action_cards": reply.get("action_cards") or [],
                        "candidates": reply.get("candidates") or [],
                    },
                }
                conn.execute(
                    "UPDATE agent_runs SET events_json=? WHERE run_id=?",
                    (_json.dumps([meta], ensure_ascii=False), record["run_id"]),
                )
                conn.commit()
                store.finish(
                    conn,
                    record["run_id"],
                    state="completed",
                    label="已直接回答",
                    detail="未调用云端模型。",
                    text=str(reply.get("text") or ""),
                    sources=list(reply.get("sources") or []),
                    preserve_history=True,
                    tool_calls=0,
                )
        return {
            "session_id": record["session_id"],
            "run_id": record["run_id"],
            "state": "completed",
            "local": True,
            "href": "/search?" + urlencode({"chat": record["session_id"]}),
        }

    def cancel(self, run_id: str) -> dict:
        with self.service.catalog_connection() as conn:
            record = store.run(conn, run_id)
            with self._lock:
                event = self._cancel.get(run_id)
            if event is not None:
                event.set()
            if record["state"] == "queued":
                store.finish(conn, run_id, state="cancelled", label="已停止，你可以继续提问。")
            elif record["state"] == "running" and event is not None:
                store.progress(
                    conn,
                    run_id,
                    {
                        "label": "正在停止回答",
                        "detail": "当前请求结束后停止，后续步骤不会继续。",
                    },
                )
            return {"run_id": run_id, "state": store.run(conn, run_id)["state"]}

    def shutdown(self) -> None:
        with self._lock:
            for event in self._cancel.values():
                event.set()

    def _execute(
        self, run_id: str, cancel_event: threading.Event, bound: BoundChat | None = None
    ) -> dict:
        try:
            with self.service.catalog_connection() as conn:
                record = store.run(conn, run_id)
                if record["state"] not in store.ACTIVE:
                    return {"state": record["state"]}
                stored = store.session(conn, record["session_id"])
                store.progress(
                    conn,
                    run_id,
                    {
                        "label": "正在阅读收藏",
                        "detail": "会读取资料并整理答案，你可以随时停止。",
                    },
                )
                scope = SearchScope(
                    capture_id=stored["scope"].get("capture"),
                    topic_id=stored["scope"].get("topic"),
                    history=stored["scope"].get("history") == "1",
                )

                def check_access() -> None:
                    if bound:
                        bound.check(self.service.policy)

                check_access()
                if store.route(record["events_json"]) != (bound.metadata() if bound else None):
                    raise ChoiceError("本次选择已失效。")
                run_policy = bound.policy if bound else self.service.policy
                recipient = store.last_selection(conn, record["session_id"]).get("recipient")
                history = (
                    stored["history_json"]
                    if recipient == (bound.recipient if bound else None)
                    else None
                )
                provider = (
                    None
                    if self.model is not None
                    else DeepSeekLlmProvider(
                        run_policy,
                        transport=self.service.transport,
                    )
                )
                self.service.bind_llm_usage(provider, purpose="chat", run_id=run_id)
                is_local_llm = provider_is_local_loopback(provider, run_policy)

                def cost_recorder(count: int) -> None:
                    check_access()
                    if (
                        not is_local_llm
                        and not self.service.policy.permissions_default.cloud_processing
                    ):
                        from siftark.agent.model import AgentModelError

                        raise AgentModelError(
                            "cloud_not_allowed", "你已关闭 AI 处理，后续请求已停止。"
                        )
                    # The HTTP callback may execute on a different thread.
                    with self.service.catalog_connection() as counter_conn:
                        for _ in range(count):
                            from siftark.policy.llm_options import options_for

                            store.count_request(
                                counter_conn, run_id, limit=options_for(run_policy).max_model_calls
                            )

                if self.run_function is None:
                    from siftark.agent.runtime import run_agent

                    function = run_agent
                else:
                    function = self.run_function
                from siftark.agent.types import sanitize_urls_in_text

                with permission_scope(PolicyEngine(run_policy).effective_permissions()):
                    result = function(
                        conn,
                        library_root=self.service.cfg.library_root,
                        policy=run_policy,
                        provider=provider,
                        question=sanitize_urls_in_text(
                            record["question"], self.service.cfg.library_root
                        ),
                        scope=scope,
                        mode="chat",
                        history_json=history,
                        **(
                            {
                                "notes": bound.selection.notes,
                                "calculation": bound.selection.calc,
                                "effort": bound.selection.effort,
                                "check_access": check_access,
                                "x_vault": bound.selection.x_vault,
                            }
                            if bound
                            else {}
                        ),
                        web_research=bool(record["web_research"]),
                        model=self.model,
                        embedder=getattr(self.service, "embedder", None),
                        session_id=record["session_id"],
                        run_id=run_id,
                        on_progress=lambda event: store.progress(conn, run_id, event),
                        cancel_event=cancel_event,
                        cost_recorder=cost_recorder,
                    )
                if cancel_event.is_set():
                    store.finish(
                        conn,
                        run_id,
                        state="cancelled",
                        label="已停止，你可以继续提问。",
                        tool_calls=result.tool_calls,
                    )
                else:
                    sources = [source_payload(source) for source in result.sources]
                    store.finish(
                        conn,
                        run_id,
                        state="completed",
                        label="回答已完成",
                        text=result.answer_md,
                        sources=sources,
                        history_json=result.history_json,
                        tool_calls=result.tool_calls,
                    )
        except Exception as exc:
            # Keep raw provider exceptions, request bodies and paths out of logs and UI.
            reason = failure(
                "cancelled" if cancel_event.is_set() else getattr(exc, "category", None)
            )
            state = "cancelled" if reason.category == "cancelled" else "failed"
            tool_calls = getattr(exc, "tool_calls", 0)
            if type(tool_calls) is not int or not 0 <= tool_calls <= 40:
                tool_calls = 0
            with suppress(Exception), self.service.catalog_connection() as conn:
                store.finish(
                    conn,
                    run_id,
                    state=state,
                    label=reason.label,
                    detail=reason.detail,
                    error_category=reason.category,
                    tool_calls=tool_calls,
                )
        finally:
            with self._lock:
                self._cancel.pop(run_id, None)
        with self.service.catalog_connection() as conn:
            final = store.run(conn, run_id)
        return {"state": final["state"]}
