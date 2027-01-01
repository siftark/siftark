"""Real Pydantic tool cycles through the authorized HTTP bridge, offline."""

import copy
import json
from threading import Event

import httpx
import pytest
from pydantic_ai import Agent, PromptedOutput

from siftark.agent.model import AgentModelError, create_agent_model
from siftark.agent.types import SemanticReview
from siftark.policy import PermissionSnapshot, Policy, permission_scope
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.summarize.llm import DeepSeekLlmProvider


def provider(tmp_path, handler):
    secret = tmp_path / "secrets" / "key"
    secret.parent.mkdir()
    secret.write_text("secret-never-in-tool-context")
    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    data["llm"] = {
        "provider": "deepseek",
        "base_url": "https://example.com/v1",
        "model": "deepseek-flash",
        "key_ref": str(secret),
    }
    return DeepSeekLlmProvider(
        Policy.from_dict(data),
        transport=httpx.MockTransport(handler),
        resolver=lambda _host: ["8.8.8.8"],
        secrets_dir=secret.parent,
    )


@pytest.mark.parametrize("effort", ["off", "high"])
def test_actual_tool_round_trip_and_history(tmp_path, effort):
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append(payload)
        assert "secret-never-in-tool-context" not in request.content.decode()
        if len(seen) == 1:
            assert payload["tools"][0]["function"]["name"] == "read_collection"
            message = {
                "content": None,
                "reasoning_content": "temporary-intermediate-reasoning",
                "tool_calls": [
                    {
                        "id": "read-1",
                        "type": "function",
                        "function": {"name": "read_collection", "arguments": "{}"},
                    }
                ],
            }
        else:
            assert payload["messages"][-2].get("reasoning_content") == (
                "temporary-intermediate-reasoning" if effort == "high" else None
            )
            assert payload["messages"][-1] == {
                "role": "tool",
                "tool_call_id": "read-1",
                "content": "原文中写着本地助手。",
            }
            message = {"content": "这是一款本地助手。"}
        return httpx.Response(
            200,
            json={
                "choices": [{"message": message}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    counts = []
    agent = Agent(
        create_agent_model(provider(tmp_path, handler), on_request=lambda: counts.append(1)),
        model_settings={"max_tokens": 1600, "extra_body": {
            "thinking": {"type": "disabled" if effort == "off" else "enabled"},
            "reasoning_effort": effort,
        }},
    )

    @agent.tool_plain
    async def read_collection() -> str:
        return "原文中写着本地助手。"

    with permission_scope(PermissionSnapshot(asr=False, vision=False, cloud_processing=True)):
        result = agent.run_sync("这个网站是中转站吗？")
    assert result.output == "这是一款本地助手。"
    assert result.usage.requests == 2
    assert counts == [1, 1]
    assert all(payload["max_tokens"] == 1600 for payload in seen)
    if effort == "high":
        assert all(p["reasoning_effort"] == "high" and p["tool_choice"] == "auto" for p in seen)
    else:
        assert all(payload["thinking"] == {"type": "disabled"} for payload in seen)
    assert "read_collection" in result.all_messages_json().decode()


def test_no_permission_means_zero_network_and_zero_cost(tmp_path):
    attempts = []
    calls = []
    model = create_agent_model(
        provider(tmp_path, lambda request: attempts.append(request)),
        on_request=lambda: calls.append(1),
    )
    with pytest.raises(AgentModelError) as error:
        Agent(model).run_sync("hello")
    assert error.value.category == "cloud_not_allowed"
    assert not calls and not attempts


def test_uncertain_failure_is_counted_and_secret_is_hidden(tmp_path):
    counts = []
    model = create_agent_model(
        provider(
            tmp_path,
            lambda _: httpx.Response(
                401,
                json={"error": "secret-never-in-tool-context"},
            ),
        ),
        on_request=lambda: counts.append(1),
    )
    with (
        permission_scope(PermissionSnapshot(asr=False, vision=False, cloud_processing=True)),
        pytest.raises(AgentModelError) as error,
    ):
        Agent(model).run_sync("hello")
    assert error.value.category == "key_invalid" and counts == [1]
    assert "secret-never" not in str(error.value)


def test_cancel_before_request_is_free(tmp_path):
    event = Event()
    event.set()
    counts = []
    model = create_agent_model(
        provider(tmp_path, lambda _: pytest.fail("HTTP occurred")),
        on_request=lambda: counts.append(1),
        cancel_event=event,
    )
    with pytest.raises(AgentModelError) as error:
        Agent(model).run_sync("hello")
    assert error.value.category == "cancelled" and not counts


def test_no_unconfigured_provider_fallback():
    with pytest.raises(AgentModelError, match="模型 ID"):
        create_agent_model(object())


def test_reasoned_json_review_is_tool_free_and_reasoning_is_not_returned(tmp_path):
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append(payload)
        assert payload['thinking'] == {'type': 'enabled'}
        assert payload['reasoning_effort'] == 'low'
        assert 'tools' not in payload and 'tool_choice' not in payload
        assert payload['max_tokens'] == 6000
        return httpx.Response(200, json={
            'choices': [{'message': {'content': '{"valid":true,"issues":[]}',
                                      'reasoning_content': 'PRIVATE_REVIEW_REASONING'}}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 20},
        })

    reviewer = Agent(
        create_agent_model(provider(tmp_path, handler)),
        output_type=PromptedOutput(SemanticReview),
        model_settings={'max_tokens': 6000, 'extra_body': {'thinking': {'type': 'enabled'}}},
    )
    with permission_scope(PermissionSnapshot(asr=False, vision=False, cloud_processing=True)):
        result = reviewer.run_sync('只核对草稿与原文。')
    assert result.output.valid is True and result.output.issues == []
    assert len(seen) == 1
    assert 'PRIVATE_REVIEW_REASONING' not in result.all_messages_json().decode()


@pytest.mark.parametrize("allowance", [1, 65_536, 393_216])
def test_flash_provider_accepts_current_official_output_range(tmp_path, allowance):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{
            "finish_reason": "stop", "message": {"content": "已完成"},
        }]})

    configured = provider(tmp_path, handler)
    with permission_scope(PermissionSnapshot(asr=False, vision=False, cloud_processing=True)):
        agent = Agent(create_agent_model(configured), model_settings={"max_tokens": allowance})
        agent.run_sync("问")
    assert len(seen) == 1 and seen[0]["max_tokens"] == allowance


@pytest.mark.parametrize("allowance", [0, 393_217, True])
def test_invalid_output_allowance_is_rejected_before_http_and_cost(tmp_path, allowance):
    counts = []
    configured = provider(tmp_path, lambda _: pytest.fail("HTTP occurred"))
    with (
        permission_scope(PermissionSnapshot(asr=False, vision=False, cloud_processing=True)),
        pytest.raises(AgentModelError) as raised,
    ):
        Agent(create_agent_model(configured, on_request=lambda: counts.append(1)),
              model_settings={"max_tokens": allowance}).run_sync("问")
    assert raised.value.category == "context_limit" and not counts
