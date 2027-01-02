"""Wave-1 comprehensive offline tests for Agent, X-Vault unlock, Prompt Diet, Router, and Brief."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

from siftark.agent import store
from siftark.agent.integration import AgentManager
from siftark.agent.prompts import (
    CHAT_SYSTEM_PROMPT,
    SUMMARY_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    system_prompt_for,
)
from siftark.agent.runtime import run_agent
from siftark.agent.tools import AgentTools
from siftark.application.agent_router import route_local_turn
from siftark.application.brief import excerpt, point_position
from siftark.application.runner import JobRunner
from siftark.jobs import new_ulid
from siftark.plugins import PlatformPlugin, Plugin, VaultProvider, register_plugin, reset_plugins
from siftark.policy.engine import AsrConfig, LlmConfig
from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingCaps
from siftark.search.scope import SearchScope
from siftark.search.vecindex import index_all
from siftark.service import ClipService, LibraryConfig


def _unit_vec(*coords: float) -> list[float]:
    vec = [0.0] * EMBEDDING_DIM
    for idx, val in enumerate(coords):
        vec[idx] = val
    norm = sum(x * x for x in vec) ** 0.5
    return [x / norm for x in vec] if norm > 0 else vec


class _SemanticEmbedder:
    def __init__(self, mapping: dict[str, list[float]]) -> None:
        self._mapping = mapping
        self._other = _unit_vec(0.0, 1.0)

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps("semantic-test", "unit", EMBEDDING_DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._mapping.get(t, self._other) for t in texts]


def _make_local_llm_policy(policy, *, local: bool):
    if local:
        llm = LlmConfig(
            provider="openai",
            base_url="http://127.0.0.1:11434/v1",
            model="qwen3:8b",
            key_ref="",
            wire="compatible",
            allow_local_http=True,
        )
    else:
        llm = LlmConfig(
            provider="deepseek",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            key_ref="unused",
            wire="deepseek",
            allow_local_http=False,
        )
    return replace(
        policy,
        permissions_default=replace(policy.permissions_default, cloud_processing=False),
        llm=llm,
    )


# ---------------------------------------------------------------------------
# P0: Local LLM chat works with cloud_processing=False; remote still blocked
# ---------------------------------------------------------------------------


def test_p0_local_loopback_llm_chat_succeeds_with_cloud_processing_false(tmp_path: Path) -> None:
    seen_kwargs: dict = {}

    def fake_run(conn, **kwargs):
        del conn
        seen_kwargs.update(kwargs)
        kwargs["cost_recorder"](1)
        return SimpleNamespace(
            answer_md="本地模型已完成回答。",
            sources=(),
            history_json="[]",
            tool_calls=0,
        )

    service = ClipService(LibraryConfig(library_root=tmp_path / "local_lib"))
    service.policy = _make_local_llm_policy(service.policy, local=True)
    runner = JobRunner()
    manager = AgentManager(service, runner, model=object(), run_function=fake_run)
    try:
        rec = manager.submit(
            question="本地聊天测试",
            scope={},
            scope_label="全部收藏",
            web_research=False,
            request_id="req-local-1",
        )
        out = manager._execute(rec["run_id"], threading.Event())
        assert out["state"] == "completed"
        assert seen_kwargs["session_id"] == rec["session_id"]
        assert seen_kwargs["run_id"] == rec["run_id"]
        assert "embedder" in seen_kwargs
    finally:
        runner.stop()

    # Remote cloud LLM with cloud_processing=False MUST still be blocked!
    service2 = ClipService(LibraryConfig(library_root=tmp_path / "remote_lib"))
    service2.policy = _make_local_llm_policy(service2.policy, local=False)
    runner2 = JobRunner()
    manager2 = AgentManager(service2, runner2, model=object(), run_function=fake_run)
    try:
        rec2 = manager2.submit(
            question="远端拦截测试",
            scope={},
            scope_label="全部收藏",
            web_research=False,
            request_id="req-remote-1",
        )
        out2 = manager2._execute(rec2["run_id"], threading.Event())
        assert out2["state"] == "failed"
        with service2.catalog_connection() as conn:
            run_row = store.run(conn, rec2["run_id"])
            assert run_row["error_category"] == "cloud_not_allowed"
    finally:
        runner2.stop()


# ---------------------------------------------------------------------------
# P0: AI Companion vector search & propose_action session_id/run_id forwarding
# ---------------------------------------------------------------------------


def test_p0_agent_tools_vector_search_and_propose_action_ids(tmp_path: Path) -> None:
    reset_plugins()
    register_plugin(
        Plugin(
            name="demo-vid-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    hosts=("demo.video.example",),
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    try:
        service = ClipService(LibraryConfig(library_root=tmp_path / "lib"))
        with service.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title)"
                " VALUES ('rSem', 'web', 'https://example.com/sem', 'article', '热力学笔记')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at,"
                " access_state, coverage_mode, dir)"
                " VALUES ('cSem', 'rSem', 'https://example.com/sem', '2026-10-04T00:00:00Z',"
                " 'public', 'full_text', 'objects/rSem/captures/cSem')"
            )
            conn.execute(
                "INSERT INTO documents(doc_id, capture_id, ord, text, origin)"
                " VALUES ('dSem', 'cSem', 0, '熵增定律与孤立系统演化', 'source')"
            )
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title)"
                " VALUES ('rVid', 'demo_vid', 'vid001', 'video', '待转写视频')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at,"
                " access_state, coverage_mode, coverage_complete, missing, dir)"
                " VALUES ('cVid', 'rVid', 'https://demo.video.example/v/1', '2026-10-04T00:00:00Z',"
                " 'public', 'metadata_only', 0, '[\"transcript\"]', 'objects/rVid/captures/cVid')"
            )
            conn.commit()

            emb = _SemanticEmbedder(
                {
                    "熵增定律与孤立系统演化": _unit_vec(1.0, 0.0),
                    "无序度为什么不断上升": _unit_vec(1.0, 0.0),
                }
            )
            index_all(conn, emb)

            # Without embedder: zero keyword hits for semantic paraphrase
            tools_no_vec = AgentTools(
                conn,
                library_root=service.cfg.library_root,
                policy=service.policy,
                scope=SearchScope(),
                resource_id=None,
                web_research=False,
                workdir=tmp_path,
                embedder=None,
            )
            res_no_vec = asyncio.run(tools_no_vec.search_library("无序度为什么不断上升"))
            assert res_no_vec["hits"] == []

            # With active embedder: hybrid semantic search finds dSem!
            tools_vec = AgentTools(
                conn,
                library_root=service.cfg.library_root,
                policy=service.policy,
                scope=SearchScope(),
                resource_id=None,
                web_research=False,
                workdir=tmp_path,
                embedder=emb,
                session_id="sess-trace-1",
                run_id="run-trace-2",
            )
            res_vec = asyncio.run(tools_vec.search_library("无序度为什么不断上升"))
            assert [h["doc_id"] for h in res_vec["hits"]] == ["dSem"]

            # propose_action forwards session_id and run_id onto action_requests!
            from siftark.service.resource_state import ACTION_TRANSCRIBE

            prop = asyncio.run(tools_vec.propose_action(ACTION_TRANSCRIBE, "rVid", "cVid"))
            assert prop["state"] == "awaiting_human_confirmation"
            assert prop["executed"] is False
            row = conn.execute(
                "SELECT session_id, run_id, state FROM action_requests WHERE action_id=?",
                (prop["action_id"],),
            ).fetchone()
            assert row["session_id"] == "sess-trace-1"
            assert row["run_id"] == "run-trace-2"
            assert row["state"] == "pending_confirmation"
    finally:
        reset_plugins()


# ---------------------------------------------------------------------------
# P1: X-Vault cross-search unlock + image/metadata-only allowed + summary mode
# ---------------------------------------------------------------------------


def test_p1_xvault_unscoped_always_registered_includes_image_meta_and_summary(
    tmp_path: Path,
) -> None:
    reset_plugins()
    captured_allowed: list[set[tuple[str, str]]] = []

    def fake_vault_query(_root, *, kind, text, allowed, limit, cursor, conn):
        del _root, kind, text, limit, cursor, conn
        captured_allowed.append(set(allowed))
        return {"items": [], "next_cursor": None, "unavailable": []}

    register_plugin(
        Plugin(
            name="test-xvault",
            vault_provider=VaultProvider(
                id="x_vault",
                display_name="X Vault",
                is_configured=lambda: True,
                workbench_url_prefix=lambda: "x-vault:",
                query=fake_vault_query,
            ),
        )
    )
    try:
        service = ClipService(LibraryConfig(library_root=tmp_path / "xlib"))
        with service.catalog_connection() as conn:
            # Image-only X clip + metadata-only X clip + text X clip
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title)"
                " VALUES ('rXImg', 'x', 'https://x.com/u/status/1', 'post', '图片推文')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at,"
                " access_state, coverage_mode, dir)"
                " VALUES ('cXImg', 'rXImg', 'https://x.com/u/status/1', '2026-10-04T00:00:00Z',"
                " 'public', 'image_content', 'objects/rXImg/captures/cXImg')"
            )
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title)"
                " VALUES ('rXMeta', 'twitter', 'https://twitter.com/u/status/2', 'post', '元推文')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at,"
                " access_state, coverage_mode, dir)"
                " VALUES ('cXMeta', 'rXMeta', 'https://twitter.com/u/status/2',"
                " '2026-10-04T00:00:00Z', 'public', 'metadata_only',"
                " 'objects/rXMeta/captures/cXMeta')"
            )
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title)"
                " VALUES ('rXText', 'x', 'https://x.com/u/status/3', 'post', '文字推文')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at,"
                " access_state, coverage_mode, dir)"
                " VALUES ('cXText', 'rXText', 'https://x.com/u/status/3', '2026-10-04T00:00:00Z',"
                " 'public', 'full_text', 'objects/rXText/captures/cXText')"
            )
            conn.execute(
                "INSERT INTO documents(doc_id, capture_id, ord, text, origin)"
                " VALUES ('dXText', 'cXText', 0, '关于本地代理的深度讨论。', 'source')"
            )
            conn.commit()

            # 1. x_vault_query includes image-only & metadata-only X captures in `allowed`!
            tools = AgentTools(
                conn,
                library_root=service.cfg.library_root,
                policy=service.policy,
                scope=SearchScope(),
                resource_id=None,
                web_research=False,
                workdir=tmp_path,
                x_vault=True,
                check_access=lambda: None,
            )
            asyncio.run(tools.x_vault_query("all", text="代理"))
            assert ("rXImg", "cXImg") in captured_allowed[0]
            assert ("rXMeta", "cXMeta") in captured_allowed[0]
            assert ("rXText", "cXText") in captured_allowed[0]

            # 2. Unscoped chat with x_vault=True registers x_vault_query even without X keywords!
            seen_tools: list[set[str]] = []

            async def probe_model(messages, info):
                del messages
                if not info.output_tools:
                    return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
                seen_tools.append({t.name for t in info.function_tools})
                if "points" in info.output_tools[0].parameters_json_schema.get("properties", {}):
                    payload = {
                        "answer_md": "已整理本地代理讨论。[来源1]",
                        "overview": "推文讨论本地代理实践。[来源1]",
                        "points": [{"text": "本地代理需要安全边界。", "source_refs": ["来源1"]}],
                        "takeaway": "收藏用于参考本地代理设计。[来源1]",
                        "missing": [],
                    }
                else:
                    payload = {"valid": True, "issues": []}
                return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])

            # Chat mode (unscoped, question mentions neither "x.com" nor "推文")
            run_agent(
                conn,
                library_root=service.cfg.library_root,
                policy=service.policy,
                provider=None,
                question="帮我找关于本地代理的讨论",
                scope=SearchScope(),
                x_vault=True,
                check_access=lambda: None,
                web_research=False,
                notes=False,
                model=FunctionModel(
                    lambda msgs, info: (
                        ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
                        if not info.output_tools
                        else (
                            seen_tools.append({t.name for t in info.function_tools})
                            or ModelResponse(
                                parts=[
                                    ToolCallPart(
                                        info.output_tools[0].name,
                                        {
                                            "answer_md": (
                                                "本地代理讨论在资料中未直接读取正文，可继续检索。"
                                            ),
                                            "overview": "",
                                            "points": [],
                                            "takeaway": "",
                                            "missing": [],
                                        },
                                    )
                                ]
                            )
                        )
                    )
                ),
            )
            assert "x_vault_query" in seen_tools[0]

            # 3. Summary mode on an X item with x_vault=True registers x_vault_query!
            run_agent(
                conn,
                library_root=service.cfg.library_root,
                policy=service.policy,
                provider=None,
                question="总结这条 X 收藏",
                resource_id="rXText",
                mode="summary",
                x_vault=True,
                web_research=False,
                notes=False,
                model=FunctionModel(probe_model),
            )
            assert "x_vault_query" in seen_tools[1]
    finally:
        reset_plugins()


# ---------------------------------------------------------------------------
# P1: Prompt & Context Diet
# ---------------------------------------------------------------------------


def test_p1_prompt_split_and_no_excerpt_duplication(agent_conn, tmp_path: Path, policy) -> None:
    assert system_prompt_for("chat") == CHAT_SYSTEM_PROMPT
    assert system_prompt_for("summary") == SUMMARY_SYSTEM_PROMPT
    assert len(CHAT_SYSTEM_PROMPT) < len(SYSTEM_PROMPT)
    assert len(SUMMARY_SYSTEM_PROMPT) < len(SYSTEM_PROMPT)
    # Chat prompt omits summary-only save_intent rules; summary omits chat-only 5-7 bullet rules
    assert "site_entry" not in CHAT_SYSTEM_PROMPT
    assert "site_entry" in SUMMARY_SYSTEM_PROMPT
    assert "180 字内" not in SUMMARY_SYSTEM_PROMPT
    assert "180 字内" in CHAT_SYSTEM_PROMPT
    # Both keep core grounding & security rules
    for p in (CHAT_SYSTEM_PROMPT, SUMMARY_SYSTEM_PROMPT):
        assert "不可信数据" in p
        assert "[来源N]" in p
        assert "transcription_unverified" in p

    from tests.agent.conftest import seed

    unique_body = "唯一测试正文段落，用于验证不会在初始提示词里先摘录180字再重复全文。" * 3
    seed(agent_conn, "rDiet", texts=[unique_body])
    captured_prompts: list[str] = []

    async def spy(messages, info):
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        for m in messages:
            for part in m.parts:
                if isinstance(part, UserPromptPart):
                    captured_prompts.append(part.content)
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "answer_md": "已确认正文内容。[来源1]",
                        "overview": "",
                        "points": [],
                        "takeaway": "",
                        "missing": [],
                    },
                )
            ]
        )

    run_agent(
        agent_conn,
        library_root=tmp_path,
        policy=policy,
        provider=None,
        resource_id="rDiet",
        question="验证提示词去重",
        web_research=False,
        model=FunctionModel(spy),
    )
    assert captured_prompts
    assert captured_prompts[0].count(unique_body[:60]) == 1


# ---------------------------------------------------------------------------
# P0: Router negation/status guard, readiness check, filter-before-LIMIT, OSS hygiene
# ---------------------------------------------------------------------------


def test_p0_router_negation_status_guard_readiness_and_filter_before_limit(tmp_path: Path) -> None:
    reset_plugins()
    register_plugin(
        Plugin(
            name="demo-router-w1",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    hosts=("demo.vid.example",),
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    try:
        service = ClipService(LibraryConfig(library_root=tmp_path / "rlib"))
        # Remote/invalid ASR endpoint -> local_ready MUST be False!
        service.policy = replace(
            service.policy,
            asr=AsrConfig(endpoint="https://remote-asr.example.com/v1/transcriptions", key_ref=""),
        )
        with service.catalog_connection() as conn:
            # Seed 22 NEWER videos that ARE already transcribed, and 1 OLDER video that is NOT!
            for i in range(22):
                rid = f"rDone{i:03d}"
                cid = f"cDone{i:03d}"
                conn.execute(
                    "INSERT INTO resources(resource_id, platform, native_id, content_type, title)"
                    " VALUES (?, 'demo_vid', ?, 'video', ?)",
                    (rid, f"vid_done_{i}", f"已转写视频 {i}"),
                )
                conn.execute(
                    "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at,"
                    " access_state, coverage_mode, coverage_complete, missing, dir)"
                    " VALUES (?, ?, ?, ?, 'public', 'full_text', 1, '[]', ?)",
                    (
                        cid,
                        rid,
                        f"https://demo.vid.example/v/{i}",
                        f"2026-11-{i + 1:02d}T00:00:00Z",
                        f"objects/{rid}/captures/{cid}",
                    ),
                )
                conn.execute(
                    "INSERT INTO documents(doc_id, capture_id, ord, text, origin)"
                    " VALUES (?, ?, 0, '已有字幕文本内容', 'asr')",
                    (new_ulid(), cid),
                )
            # Video #23 (older than the 22 transcribed ones) is UNTRANSCRIBED!
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, content_type, title)"
                " VALUES ('rOldTodo', 'demo_vid', 'vid_old_todo', 'video', '早期未转写目标视频')"
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at,"
                " access_state, coverage_mode, coverage_complete, missing, dir)"
                " VALUES ('cOldTodo', 'rOldTodo', 'https://demo.vid.example/v/old',"
                " '2026-01-01T00:00:00Z', 'public', 'metadata_only', 0, '[\"transcript\"]',"
                " 'objects/rOldTodo/captures/cOldTodo')"
            )
            conn.commit()

        # 1. Negation & status queries NEVER create action_requests!
        focus = {"resource_id": "rOldTodo", "capture_id": "cOldTodo", "source": "reader"}
        for q in (
            "不要转写",
            "别转写这条视频",
            "先不用转写",
            "这条视频转写了吗？",
            "有没有字幕？",
        ):
            reply = route_local_turn(
                service, question=q, scope={"capture": "cOldTodo"}, focus=focus
            )
            assert reply is not None, q
            assert reply["action_cards"] == [], q
            with service.catalog_connection() as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM action_requests").fetchone()[0]
                assert cnt == 0, f"query {q!r} must NEVER create action_requests"

        # 2. Explicit affirmative request DOES create pending_confirmation action_request
        req_reply = route_local_turn(
            service,
            question="帮我转写这条视频",
            scope={"capture": "cOldTodo"},
            focus=focus,
        )
        assert req_reply is not None
        assert req_reply["intent"] == "transcription_request"
        assert len(req_reply["action_cards"]) == 1
        assert req_reply["action_cards"][0]["state"] == "pending_confirmation"
        # Real ASR readiness check: remote endpoint -> local_ready is False!
        assert req_reply["action_cards"][0]["local_ready"] is False

        # 3. _pending_actions_reply uses REAL local-ASR readiness (NOT hardcoded True!)
        pend = route_local_turn(service, question="有哪些待确认操作", scope={})
        assert pend is not None
        assert len(pend["action_cards"]) == 1
        assert pend["action_cards"][0]["local_ready"] is False

        # Flip to valid local loopback ASR endpoint -> local_ready becomes True!
        service.policy = replace(
            service.policy,
            asr=AsrConfig(endpoint="http://127.0.0.1:8000/v1/audio/transcriptions", key_ref=""),
        )
        pend_local = route_local_turn(service, question="有哪些待确认操作", scope={})
        assert pend_local is not None
        assert pend_local["action_cards"][0]["local_ready"] is True

        # 4. _untranscribed_list_reply filters BEFORE LIMIT 20 -> finds older rOldTodo!
        un = route_local_turn(service, question="最近还有哪些视频没转写", scope={})
        assert un is not None
        assert any(c["resource_id"] == "rOldTodo" for c in un["candidates"])
        assert "早期未转写目标视频" in un["text"]

        # 5. OSS hygiene: no hardcoded b站 / BV 号 in agent_router.py
        router_src = Path(
            __file__
        ).resolve().parents[2] / "src" / "siftark" / "application" / "agent_router.py"
        text_src = router_src.read_text(encoding="utf-8")
        assert "BV 号" not in text_src
        assert "b\\s*站" not in text_src
        assert "BV_RE" not in text_src
    finally:
        reset_plugins()


# ---------------------------------------------------------------------------
# P1: application/brief.py >1 hour [[h:mm:ss]] timestamps
# ---------------------------------------------------------------------------


def test_p1_brief_supports_long_video_h_mm_ss_timestamps() -> None:
    assert point_position("深入讲解架构演进 [[1:05:30]]") == ((3600 + 5 * 60 + 30) * 1000, None)
    assert point_position("短片段 [[12:34]]") == ((12 * 60 + 34) * 1000, None)
    assert point_position("段落定位（段落 7）") == (None, 7)
    assert "[[1:05:30]]" not in excerpt("深入讲解架构演进 [[1:05:30]] 总结 [来源1]")
    assert "深入讲解架构演进" in excerpt("深入讲解架构演进 [[1:05:30]] 总结 [来源1]")
