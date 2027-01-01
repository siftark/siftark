"""Real SDK regressions for incomplete review replies and actionable failures."""

import json
from dataclasses import replace
from threading import Event

import httpx
import pytest
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from tests.agent.conftest import seed
from tests.agent.test_model import provider

from siftark.agent import store
from siftark.agent.integration import AgentManager
from siftark.agent.model import AgentModelError
from siftark.agent.runtime import RUN_OUTPUT_TOKENS, run_agent
from siftark.agent.types import AgentError
from siftark.application.runner import JobRunner
from siftark.service import ClipService, LibraryConfig


@pytest.mark.parametrize(("case", "category", "requests"), [
    ("length_empty", "output_truncated", 2),
    ("length_partial", "output_truncated", 2),
    ("length_complete", "output_truncated", 2),
    ("length_tool", "output_truncated", 1),
    ("bad_json", "decode_error", 3),
    ("rejected", "evidence_unverified", 6),
    ("hard_rejected", "evidence_unverified", 7),
    ("timeout", "timeout", 2),
    ("key_invalid", "key_invalid", 1),
    ("total_budget", "budget_exceeded", 2),
    ("limit_no_ninth_http", "budget_exceeded", 8),
    ("aborted", "upstream_error", 2),
    ("insufficient_system_resource", "upstream_error", 2),
    ("content_filter", "model_refused", 2),
])
def test_real_sdk_failure_keeps_reason_counts_and_no_unverified_answer(
    tmp_path, case, category, requests
):
    service = ClipService(LibraryConfig(library_root=tmp_path / "library"))
    with service.catalog_connection() as conn:
        ids = seed(conn, "r", texts=["资料建议保持谨慎。", "工具需经人确认。"])
        conn.execute("UPDATE documents SET start_ms=120000,end_ms=121000 WHERE doc_id=?", (ids[1],))
        conn.commit()
    seen = []
    stages = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append(payload)
        assert "PRIVATE_BODY" not in request.content.decode()
        assert "PRIVATE_REASONING" not in request.content.decode()
        assert "secret-never-in-tool-context" not in request.content.decode()
        review = not bool(payload.get("tools"))
        with service.catalog_connection() as stage_conn:
            stage = stage_conn.execute(
                "SELECT label FROM agent_runs ORDER BY created_at DESC LIMIT 1"
            ).fetchone()[0]
        stages.append(stage)
        assert stage == ("正在核对回答与原文" if review else "正在梳理已读资料")
        if case == "key_invalid":
            return httpx.Response(401, json={"error": "PRIVATE_BODY"})
        if review and case == "timeout":
            raise httpx.ReadTimeout("PRIVATE_BODY", request=request)
        finish = "stop"
        if review:
            assert payload["max_tokens"] == 64 * 1024
            assert payload["thinking"] == {"type": "enabled"}
            content = '{"valid":true,"issues":[]}'
            if case.startswith("length_"):
                finish = "length"
                if case == "length_empty":
                    content = ""
                elif case == "length_partial":
                    content = '{"valid":true,"issues":['
            elif case == "bad_json":
                content = '{"valid":true,"issues":['
            elif case == "rejected":
                content = '{"valid":false,"issues":["这条结论无法由原文支持"]}'
            elif case == "limit_no_ninth_http":
                review_count = sum(not bool(p.get("tools")) for p in seen)
                content = ('{"valid":false,"issues":["继续核对来源"]}' if review_count < 3 else
                           '{"valid":true,"issues":[')
            elif case in ("aborted", "insufficient_system_resource", "content_filter"):
                finish = case
            message = {"content": content, "reasoning_content": "PRIVATE_REASONING"}
        else:
            assert payload["max_tokens"] == 8 * 1024
            name = next(t["function"]["name"] for t in payload["tools"]
                        if t["function"]["name"] == "final_result")
            text = "资料建议保持谨慎，工具需经人确认。[来源1][来源2]"
            if case == "hard_rejected" or (case == "limit_no_ninth_http"
                                           and sum(bool(p.get("tools")) for p in seen) <= 2):
                text = "资料规定 1990 年工具必须启动。[来源1][来源2]"
            message = {"content": None, "tool_calls": [{
                "id": "draft", "type": "function", "function": {
                    "name": name, "arguments": json.dumps({
                        "answer_md": text, "overview": "", "points": [],
                        "takeaway": "", "missing": [],
                    }),
                },
            }]}
            if case == "length_tool":
                finish = "length"
        return httpx.Response(200, json={
            "choices": [{"finish_reason": finish, "message": message}],
            "usage": {"prompt_tokens": 20,
                      "completion_tokens": RUN_OUTPUT_TOKENS + 1
                      if review and case == "total_budget" else 25},
        })

    configured = provider(tmp_path, handler)
    configured.policy = replace(
        configured.policy, permissions_default=replace(
            configured.policy.permissions_default, cloud_processing=True
        ),
    )
    service.policy = configured.policy
    runner = JobRunner()
    failures = []

    def execute(conn, **kwargs):
        kwargs.update(provider=configured, model=None)
        try:
            return run_agent(conn, **kwargs)
        except AgentError as exc:
            failures.append(exc)
            raise

    manager = AgentManager(service, runner, model=object(), run_function=execute)
    record = manager.submit(question="资料有哪些可用的方法？", scope={"capture": "r-capture"},
                            scope_label="资料", web_research=False, request_id="failure-probe")
    manager._execute(record["run_id"], Event())
    with service.catalog_connection() as conn:
        saved = store.run(conn, record["run_id"])
        data = store.payload(conn, record["session_id"])
    assert len(seen) == saved["model_calls"] == failures[0].model_calls == requests
    assert len(stages) == requests
    assert saved["state"] == "failed" and saved["error_category"] == category
    assert saved["tool_calls"] == failures[0].tool_calls == 2
    assert saved["detail"] and data["active_run"]["detail"]
    assert [m["role"] for m in data["messages"]] == ["user"]
    assert all(token not in str(data) + str(failures[0]) + str(saved)
               for token in ("PRIVATE_BODY", "PRIVATE_REASONING", "secret-never-in-tool-context"))
    active = data["active_run"]
    if case == "hard_rejected":
        corrections = [event for event in active["events"]
                       if event["label"] == "正在修正来源与回答"]
        assert len(corrections) == requests
        assert all("数字与出处" in event["detail"] for event in corrections)
        assert "1990" not in str(corrections)
    if case == "key_invalid":
        assert active["retryable"] is False
        assert active["href"] == "/settings" and active["action_label"] == "打开 AI 设置"
    elif case == "content_filter":
        assert active["retryable"] is False and active["href"] == ""
    elif category == "evidence_unverified":
        assert active["href"] == "/read/r?capture=r-capture"
        assert active["action_label"] == "查看原文"
    elif category in {"output_truncated", "timeout", "budget_exceeded"}:
        assert active["retryable"] is True
        assert active["href"] == "/settings" and active["action_label"] == "打开 AI 设置"
    else:
        assert active["retryable"] is True and active["href"] == ""
    # Reading, polling, reopening and constructing a manager never issue a
    # second possibly paid request. Retrying requires an explicit submission.
    AgentManager(service, runner, model=object(), run_function=execute)
    assert len(seen) == requests
    runner.stop()


@pytest.mark.parametrize("shape", ["group", "cause", "context", "cycle"])
def test_sdk_wrappers_keep_fixed_failure_category(agent_conn, tmp_path, policy, shape):
    seed(agent_conn, "r", texts=["资料建议保持谨慎。"])
    category = "key_invalid" if shape == "context" else "timeout"
    known = (AgentError(category, "PRIVATE_BODY") if shape == "context" else
             AgentModelError(category, "PRIVATE_BODY"))
    async def scripted(messages, info):
        del messages, info
        if shape == "group":
            raise ExceptionGroup("PRIVATE_BODY", [known])
        if shape == "cause":
            raise UnexpectedModelBehavior("PRIVATE_BODY") from known
        if shape == "context":
            try:
                raise known
            except AgentError:
                raise RuntimeError("PRIVATE_BODY") from None
        error = RuntimeError("PRIVATE_BODY")
        error.__context__, error.__cause__ = error, known
        raise error

    with pytest.raises(AgentError) as raised:
        run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                  question="解释这份资料", resource_id="r", web_research=False,
                  model=FunctionModel(scripted))
    assert raised.value.category == category
    assert raised.value.model_calls == 1 and raised.value.tool_calls == 2
    assert "PRIVATE_BODY" not in str(raised.value)


def test_format_failure_after_correctable_evidence_is_not_semantic_rejection(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "r", texts=["资料建议保持谨慎。"])
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        del messages
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[')])
        drafts += 1
        text = ("资料规定 1990 年工具必须启动。[来源1]" if drafts == 1 else
                "资料建议保持谨慎。[来源1]")
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": text})])

    with pytest.raises(AgentError) as raised:
        run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                  question="解释这份资料", resource_id="r", web_research=False,
                  model=FunctionModel(scripted))
    assert drafts == 2 and raised.value.model_calls == 4
    assert raised.value.category == "decode_error"


def test_second_review_correction_completes_inside_same_bounded_run(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "r", texts=["资料建议保持谨慎。", "工具需经人确认。"])
    agent_conn.execute(
        "UPDATE documents SET start_ms=120000,end_ms=121000 WHERE ord=1"
    )
    agent_conn.commit()
    drafts, reviews = 0, 0

    async def scripted(messages, info):
        nonlocal drafts, reviews
        if not info.output_tools:
            reviews += 1
            verdict = {"valid": reviews == 3,
                       "issues": [] if reviews == 3 else ["还需重新核对该句的来源。"]}
            return ModelResponse(parts=[TextPart(json.dumps(verdict))])
        drafts += 1
        if drafts > 1:
            feedback = str(messages[-1])
            assert "不能机械照抄" in feedback and "全部真实依据" in feedback
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": "资料建议保持谨慎，工具需经人确认。[来源1][来源2]",
        })])

    result = run_agent(
        agent_conn, library_root=tmp_path, policy=policy, provider=None,
        question="资料有哪些可用的方法？", resource_id="r", web_research=False,
        model=FunctionModel(scripted),
    )
    assert result.model_calls == 6 and result.tool_calls == 2
    assert drafts == reviews == 3
    assert result.coverage["semantic_review"] == "ok"
