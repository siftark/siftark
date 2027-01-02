"""Use the configured request budget to repair citations without guessing proof."""

import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from tests.agent.conftest import seed
from tests.agent.test_configured_limits import configured

from siftark.agent.runtime import run_agent
from siftark.agent.types import AgentError


def test_fourth_hard_draft_can_still_be_semantically_reviewed(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["工具允许8个步骤。"])
    drafts = 0
    reviews = 0

    async def scripted(messages, info):
        nonlocal drafts, reviews
        if not info.output_tools:
            reviews += 1
            payload = next(json.loads(p.content) for m in messages for p in m.parts
                           if isinstance(p, UserPromptPart) and p.content.startswith("{"))
            assert payload["draft"]["answer_md"] == "工具允许8个步骤。[来源1]"
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        body = "工具允许1990个步骤。[来源1]" if drafts <= 3 else "工具允许8个步骤。[来源1]"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": body})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       resource_id="r", question="怎样使用？", web_research=False,
                       model=FunctionModel(scripted))
    assert drafts == 4 and reviews == 1 and result.model_calls == 5


@pytest.mark.parametrize("limit,expected_calls", [(3, 2), (8, 7), (12, 7)])
def test_repeated_hard_rejection_stops_within_a_small_configured_bound(
    agent_conn, tmp_path, policy, limit, expected_calls
):
    seed(agent_conn, "r", texts=["工具允许8个步骤。"])
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        assert info.output_tools, "an unsupported draft cannot reach review"
        drafts += 1
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                                               {"answer_md": "允许1990个步骤。[来源1]"})])

    with pytest.raises(AgentError) as raised:
        run_agent(agent_conn, library_root=tmp_path,
                  policy=configured(policy, max_model_calls=limit),
                  provider=None, resource_id="r", question="怎样使用？", web_research=False,
                  model=FunctionModel(scripted))
    assert raised.value.category == "evidence_unverified"
    assert raised.value.model_calls == drafts == expected_calls
    assert expected_calls < limit


def test_source_index_and_name_hint_do_not_rebind_or_validate_other_facts(
    agent_conn, tmp_path, policy
):
    texts = ["先做产品访谈。"] * 40 + ["把GITHUBREPO链接给编程助手安装。"]
    ids = seed(agent_conn, "r", texts=texts)
    agent_conn.execute("UPDATE resources SET content_type='video'")
    agent_conn.execute("UPDATE documents SET origin='ai_subtitle'")
    # This probe needs two independent sources, regardless of window size.
    agent_conn.execute("UPDATE documents SET ord=1000,start_ms=1000000,end_ms=1001000 "
                       "WHERE doc_id=?", (ids[-1],))
    agent_conn.commit()
    drafts = []

    async def scripted(messages, info):
        if not info.output_tools:
            payload = next(json.loads(p.content) for m in messages for p in m.parts
                           if isinstance(p, UserPromptPart) and p.content.startswith("{"))
            assert payload["bound_claims"][0]["source_refs"] == ["来源2"]
            assert [s["ref"] for s in payload["sources"]] == ["来源2"]
            assert payload["sources"][0]["text"] == texts[-1]
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        if not drafts:
            initial = next(p.content for m in messages for p in m.parts
                           if isinstance(p, UserPromptPart))
            assert '"ref":"来源1"' in initial and "先做产品访谈。" in initial
            assert '"ref":"来源2"' in initial and "把GITHUBREPO链接" in initial
            assert initial.count("把GITHUBREPO链接") == 1
            body = "GitHub安装需要1990元。[来源1]"
        elif len(drafts) == 1:
            assert "定位线索：来源2" in str(messages[-1])
            body = "GitHub安装需要1990元。[来源2]"
        else:
            assert "1990" in str(messages[-1])
            body = "把 GitHub repo 链接交给编程助手安装。[来源2]"
        drafts.append(body)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": body})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       resource_id="r", question="怎样安装？", web_research=False,
                       model=FunctionModel(scripted))
    assert len(drafts) == 3 and result.model_calls == 4
    assert result.answer_md == "把 GitHub repo 链接交给编程助手安装。[来源1]"
    assert result.sources[0].text == texts[-1]


def test_previous_tool_requests_cannot_spend_the_reserved_review_request(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "r", texts=["工具允许8个步骤。"])
    calls = 0

    async def scripted(messages, info):
        nonlocal calls
        assert info.output_tools, "an unsupported draft cannot reach review"
        calls += 1
        if calls <= 3:
            return ModelResponse(parts=[ToolCallPart("list_resources", {})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                                               {"answer_md": "允许1990个步骤。[来源1]"})])

    with pytest.raises(AgentError) as raised:
        run_agent(agent_conn, library_root=tmp_path,
                  policy=configured(policy, max_model_calls=6), provider=None,
                  resource_id="r", question="怎样使用？", web_research=False,
                  model=FunctionModel(scripted))
    assert raised.value.category == "evidence_unverified"
    assert raised.value.model_calls == calls == 5
