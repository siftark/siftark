"""Carry subtitle provenance without changing the saved words or guessing fixes."""

import asyncio
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from tests.agent.conftest import seed
from tests.agent.test_tools import toolkit

from siftark.agent.grounding import review_input
from siftark.agent.runtime import run_agent
from siftark.agent.types import AgentSource, DraftAnswer, DraftPoint

TEXT = "核心体验是首页。平时安静，异常时第一时间把使用者叫醒。"


@pytest.mark.parametrize("origin,unverified", [
    ("ai_subtitle", True), ("manual_subtitle", True), ("asr", True), ("source", False),
])
def test_read_provenance_and_raw_text_are_independent(
    agent_conn, tmp_path, policy, origin, unverified
):
    ids = seed(agent_conn, "r", texts=[TEXT])
    agent_conn.execute("UPDATE documents SET origin=?", (origin,))
    agent_conn.commit()
    before = agent_conn.total_changes
    tools = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    context = asyncio.run(tools.initial_context())
    block = context["reading"][0]["units"][0]["blocks"][0]
    assert block["transcription_unverified"] is unverified
    assert tools.sources[0].transcription_unverified is unverified
    assert block["text"] == TEXT
    assert block["doc_ids"] == (ids[0],)
    assert agent_conn.execute("SELECT text FROM documents").fetchone()[0] == TEXT
    assert agent_conn.total_changes == before


@pytest.mark.parametrize("origin", ["ai_subtitle", "manual_subtitle", "asr"])
def test_semantic_correction_retains_provenance_and_uses_context_without_guessing(
    agent_conn, tmp_path, policy, origin
):
    seed(agent_conn, "r", texts=[TEXT])
    agent_conn.execute("UPDATE documents SET origin=?", (origin,))
    agent_conn.execute("UPDATE resources SET content_type='video'")
    agent_conn.commit()
    before = agent_conn.total_changes
    drafts, reviews = [], []
    corrected = "让界面平时安静，发生异常时立即唤醒使用者。[来源1]"

    async def scripted(messages, info):
        if not info.output_tools:
            payload = next(json.loads(part.content) for message in messages
                           for part in message.parts
                           if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            reviews.append(payload)
            assert payload["sources"][0]["transcription_unverified"] is True
            assert payload["sources"][0]["text"] == TEXT
            assert payload["bound_claims"][0]["source_refs"] == ["来源1"]
            assert payload["bound_claims"][0]["transcription_unverified"] is True
            if len(reviews) == 1:
                return ModelResponse(parts=[TextPart(json.dumps({
                    "valid": False,
                    "issues": ["字幕的首页一词语义不清；按平时安静、异常唤醒的明确描述释义。"],
                }, ensure_ascii=False))])
            assert payload["draft"]["answer_md"] == corrected
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        if drafts:
            assert "篇幅要求与问题重点" in str(messages[-1])
            body = corrected
        else:
            initial = next(part.content for message in messages for part in message.parts
                           if isinstance(part, UserPromptPart))
            assert '"transcription_unverified":true' in initial
            body = "视频的核心理念是首页。[来源1]"
        drafts.append(body)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": body})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="有什么可用方法？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.answer_md == corrected
    assert result.model_calls == 4 and len(drafts) == len(reviews) == 2
    assert result.coverage["notes_read"] == result.coverage["web_sources"] == 0
    assert agent_conn.total_changes == before


@pytest.mark.parametrize("mode", ["chat", "summary"])
def test_review_marks_only_the_transcription_bound_to_each_claim(
    agent_conn, tmp_path, policy, mode
):
    tools = toolkit(agent_conn, tmp_path, policy)
    tools.sources = [
        AgentSource(ref="来源1", origin="library", title="已核对文章",
                    text="首页用于介绍产品。"),
        AgentSource(ref="来源2", origin="library", title="未校对字幕",
                    text=TEXT, transcription_unverified=True),
    ]
    if mode == "chat":
        draft = DraftAnswer(answer_md=(
            "首页用于介绍产品。[来源1]\n\n"
            "平时安静、异常立即提醒。[来源2]\n\n"
            "首页介绍产品，同时说明异常提醒。[来源1][来源2]"
        ))
    else:
        draft = DraftAnswer(answer_md="导读", points=[
            DraftPoint(text="首页介绍产品。", source_refs=["来源1"]),
            DraftPoint(text="平时安静、异常提醒。", source_refs=["来源2"]),
            DraftPoint(text="首页介绍产品，同时说明异常提醒。",
                       source_refs=["来源1", "来源2"]),
        ])
    before = agent_conn.total_changes
    payload = json.loads(review_input(draft, tools, question="怎么用？", mode=mode))
    assert [claim["transcription_unverified"] for claim in payload["bound_claims"]] == [
        False, True, True,
    ]
    assert [claim["source_refs"] for claim in payload["bound_claims"]] == [
        ["来源1"], ["来源2"], ["来源1", "来源2"],
    ]
    assert payload["sources"][1]["text"] == TEXT
    assert agent_conn.total_changes == before
