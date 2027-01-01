"""Configuration affects actual SDK/provider work, not only the settings form."""

import json
from dataclasses import replace

import httpx
import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from tests.agent.conftest import seed
from tests.agent.test_model import provider

from siftark.agent.runtime import run_agent
from siftark.agent.types import AgentError
from siftark.policy import PermissionSnapshot, PolicyLoadError, load_policy, permission_scope
from siftark.policy.llm_options import LlmOptions


def configured(policy, **changes):
    from siftark.policy.engine import LlmConfig

    return replace(policy, llm=LlmConfig(
        "deepseek", "https://api.deepseek.com/v1", "deepseek-flash", "unused-test-ref",
        options=LlmOptions(**changes),
    ))


def test_saved_allowances_thinking_and_timeout_reach_actual_http(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["先阅读资料再核对来源。"])
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append((payload, request.extensions["timeout"]))
        if len(requests) == 1:
            function = payload["tools"][-1]["function"]["name"]
            message = {"tool_calls": [{"id": "final", "type": "function", "function": {
                "name": function, "arguments": json.dumps({
                    "answer_md": "先阅读资料再核对来源。[来源1]",
                }, ensure_ascii=False),
            }}]}
        else:
            message = {"content": '{"valid":true,"issues":[]}'}
        finish = "tool_calls" if len(requests) == 1 else "stop"
        return httpx.Response(200, json={"choices": [{
            "message": message, "finish_reason": finish,
        }]})

    chosen = provider(tmp_path, handler)
    chosen.policy = replace(chosen.policy, llm=replace(chosen.policy.llm, options=LlmOptions(
        answer_max_tokens=1024, review_max_tokens=4096, review_thinking=False,
        request_timeout_s=137,
    )))
    with permission_scope(PermissionSnapshot(asr=False, vision=False, cloud_processing=True)):
        result = run_agent(agent_conn, library_root=tmp_path, policy=chosen.policy, provider=chosen,
                           resource_id="r", question="怎样阅读？", web_research=False)
    assert result.model_calls == 2
    assert [item[0]["max_tokens"] for item in requests] == [1024, 4096]
    assert all(item[0]["thinking"] == {"type": "disabled"} for item in requests)
    assert all("reasoning_effort" not in item[0] for item in requests)
    assert all(item[1]["read"] == 137 for item in requests)


def test_lower_request_budget_blocks_correction_before_third_http(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["资料应核对来源。"])

    async def scripted(messages, info):
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":false,"issues":["修正表述"]}')])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                                               {"answer_md": "资料应核对来源。[来源1]"})])

    with pytest.raises(AgentError) as raised:
        run_agent(agent_conn, library_root=tmp_path, policy=configured(policy, max_model_calls=2),
                  provider=None, resource_id="r", question="怎样使用？", web_research=False,
                  model=FunctionModel(scripted))
    assert raised.value.category == "budget_exceeded" and raised.value.model_calls == 2


def test_lower_tool_budget_applies_to_initial_reading_before_model(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["有一段正文。"])
    with pytest.raises(AgentError) as raised:
        run_agent(agent_conn, library_root=tmp_path, policy=configured(policy, max_tool_calls=1),
                  provider=None, resource_id="r", question="说了什么？", web_research=False,
                  model=FunctionModel(lambda *_: pytest.fail("model called")))
    assert raised.value.category == "tool_budget" and raised.value.model_calls == 0
    assert raised.value.tool_calls == 1


def test_provider_rejects_oversized_configured_input_before_counting_or_http(tmp_path):
    from siftark.policy import PermissionSnapshot, permission_scope
    from siftark.summarize.llm import LlmError

    chosen = provider(tmp_path, lambda *_: pytest.fail("HTTP called"))
    chosen.policy = replace(chosen.policy, llm=replace(chosen.policy.llm, options=LlmOptions(
        context_window=8192, max_input_tokens=4096, max_output_tokens=4096,
        answer_max_tokens=1024, review_max_tokens=4096, run_output_tokens=8192,
    )))
    costs = []
    with (
        permission_scope(PermissionSnapshot(asr=False, vision=False, cloud_processing=True)),
        pytest.raises(LlmError) as raised,
    ):
        chosen.agent_complete([{"role": "user", "content": "汉" * 2000}], tools=[],
                              max_tokens=1024, on_request=lambda: costs.append(1))
    assert raised.value.category == "input_limit" and costs == []


def test_policy_options_default_compatibility_and_invalid_combination(tmp_path, policy):
    from copy import deepcopy

    from siftark.policy.default import DEFAULT_POLICY_DICT

    data = deepcopy(DEFAULT_POLICY_DICT)
    data["llm"] = {"provider": "deepseek", "base_url": "https://api.deepseek.com/v1",
                   "model": "deepseek-flash", "key_ref": "never-read"}
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(data))
    assert load_policy(path).llm.options == LlmOptions()
    data["llm"]["options"] = {"context_window": 1024}
    path.write_text(json.dumps(data))
    with pytest.raises(PolicyLoadError, match="options are inconsistent"):
        load_policy(path)


@pytest.mark.parametrize("category,expected", [
    ("context_limit", "最大输入"), ("budget_exceeded", "上限"),
    ("output_truncated", "没有完成"), ("key_invalid", "AI 设置"),
    ("input_limit", "最大输入"),
])
def test_summary_failure_actions_match_actual_reason(category, expected):
    from siftark.service.actions import _summary_next_action
    from siftark.service.orchestrator import summarize_next_action
    from siftark.summarize.pipeline import SummarizeOutcome

    outcome = SummarizeOutcome(False, category, None, 0, 0, 6, "fake-flash")
    for guide in (_summary_next_action(outcome), summarize_next_action(outcome)):
        assert expected in guide
        assert "0/0" not in guide and "fresh=True" not in guide
        assert category not in guide
        assert "新建对话" not in guide and "问题已保留" not in guide
