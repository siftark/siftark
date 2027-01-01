"""An unlabelled speaker is distinct from a cited third-party creator."""

import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from tests.agent.conftest import seed

from siftark.agent.runtime import run_agent

CAPTION = (
    "视频介绍一种设计方法。IMPECABLE在skill里面投的这颗骰子，"
    "其实是作者为了防止AI自动退回最安全的答案，利用随机机制逼它展开不同的想象空间。"
    "这本书的作者也讨论设计原则。字幕没有标明说话人身份。"
)


@pytest.mark.parametrize("text", [
    "skill作者通过随机机制防止AI退回最安全的答案。[来源1]",
    "工具的创作者利用随机机制展开不同的想象空间。[来源1]",
    "视频引述书的作者讨论设计原则。[来源1]",
    "无法确认视频作者的身份。[来源1]",
    "无法确认这句话是否出自视频作者。[来源1]",
    "不能认定这些经历属于视频作者。[来源1]",
    "视频作者身份未标明。[来源1]",
    "`视频作者自己回法国` 是代码示例。视频介绍设计方法。[来源1]",
    "《书的作者》是待核对的作品标题。视频介绍设计方法。[来源1]",
])
def test_third_party_roles_and_explicit_identity_limit_reach_semantic_review(
    agent_conn, tmp_path, policy, text
):
    seed(agent_conn, "r", texts=[CAPTION])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts, reviews = [], []

    async def scripted(messages, info):
        if not info.output_tools:
            payload = next(json.loads(part.content) for message in messages
                           for part in message.parts
                           if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            reviews.append(payload)
            assert payload["sources"][0]["speaker_identity"] == "not_verified"
            assert payload["draft"]["answer_md"] == text
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts.append(text)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": text})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="怎样使用这些设计方法？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 2 and len(drafts) == len(reviews) == 1
    assert result.answer_md == text


@pytest.mark.parametrize("text", [
    "视频作者小时候被抢，回法国后也不谨慎。[来源1]",
    "作者认为随机机制很重要。[来源1]",
    "作者本人利用随机机制。[来源1]",
    "作者自己提出这套设计。[来源1]",
    "无法确认是否为视频作者，但视频作者本人回法国了。[来源1]",
    "无法确认是否为视频作者但视频作者本人回法国了。[来源1]",
    "skill作者提出做法；视频作者自己回法国。[来源1]",
    "skill作者提出做法，作者本人还回法国。[来源1]",
    "无法确认价格的作者本人回法国。[来源1]",
    "skill作者就是视频作者本人。[来源1]",
])
def test_unlabelled_publisher_claims_are_corrected_before_review(
    agent_conn, tmp_path, policy, text
):
    seed(agent_conn, "r", texts=[CAPTION])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts, reviews = [], []

    async def scripted(messages, info):
        if not info.output_tools:
            payload = next(json.loads(part.content) for message in messages
                           for part in message.parts
                           if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            reviews.append(payload)
            assert payload["draft"]["answer_md"] == "视频提出利用随机机制展开想象空间。[来源1]"
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        if drafts:
            assert "没有已核实说话人身份" in str(messages[-1])
        body = text if not drafts else "视频提出利用随机机制展开想象空间。[来源1]"
        drafts.append(body)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": body})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="怎样使用？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 3 and len(drafts) == 2 and len(reviews) == 1


@pytest.mark.parametrize("field", ["overview", "points", "takeaway"])
@pytest.mark.parametrize("role,expected_drafts", [("skill作者", 1), ("视频作者本人", 2)])
def test_summary_fields_keep_the_same_creator_and_speaker_boundary(
    agent_conn, tmp_path, policy, field, role, expected_drafts
):
    seed(agent_conn, "r", texts=[CAPTION])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        if drafts > 1:
            assert "没有已核实说话人身份" in str(messages[-1])
        body = f"{role}利用随机机制展开想象空间。" if drafts == 1 else "视频提出利用随机机制。"
        draft = {"answer_md": "设计方法导读。", "overview": "视频介绍设计方法。[来源1]",
                 "points": [{"text": "视频提出利用随机机制。", "source_refs": ["来源1"]}],
                 "takeaway": "可以通过随机机制展开想象空间。[来源1]"}
        if field == "points":
            draft[field] = [{"text": body, "source_refs": ["来源1"]}]
        else:
            draft[field] = body + "[来源1]"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, draft)])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="整理设计方法。", resource_id="r", mode="summary",
                       web_research=False, model=FunctionModel(scripted))
    assert drafts == expected_drafts and result.model_calls == expected_drafts + 1


def test_an_article_author_is_not_relabelled_by_another_video_claim(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "article", texts=["文章作者讨论阅读方法。"])
    seed(agent_conn, "video", texts=[CAPTION])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='video'")
    agent_conn.commit()
    stages = []
    body = "文章作者讨论阅读方法。[来源1]\n\n视频提出利用随机机制。[来源2]"

    async def scripted(messages, info):
        if not info.output_tools:
            payload = next(json.loads(part.content) for message in messages
                           for part in message.parts
                           if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            assert payload["sources"][0]["speaker_identity"] == "not_applicable"
            assert payload["sources"][1]["speaker_identity"] == "not_verified"
            assert payload["draft"]["answer_md"] == body
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        stages.append(len(stages))
        if len(stages) == 1:
            return ModelResponse(parts=[
                ToolCallPart("read_resource", {"resource_id": "article"}),
                ToolCallPart("read_resource", {"resource_id": "video"}),
            ])
        assert len(stages) == 2, "an article claim cannot retry because another claim cites video"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": body})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="比较资料里的方法。", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 3 and result.answer_md == body


@pytest.mark.parametrize("field", ["chat", "overview", "points", "takeaway", "missing"])
@pytest.mark.parametrize("uncertainty", [
    "无法确认谁是视频作者。", "不确定视频作者是谁。", "视频作者身份未知。",
])
def test_clear_identity_uncertainty_is_preserved_in_all_fields(
    agent_conn, tmp_path, policy, field, uncertainty
):
    seed(agent_conn, "r", texts=[CAPTION])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        assert drafts == 1, "identity uncertainty cannot consume another correction request"
        draft = {"answer_md": "视频介绍设计方法。[来源1]",
                 "overview": "视频介绍设计方法。[来源1]",
                 "points": [{"text": "视频提出利用随机机制。", "source_refs": ["来源1"]}],
                 "takeaway": "可以通过随机机制展开想象空间。[来源1]"}
        if field == "points":
            draft[field] = [{"text": uncertainty, "source_refs": ["来源1"]}]
        elif field == "missing":
            draft[field] = [uncertainty + "[来源1]"]
        else:
            draft["answer_md" if field == "chat" else field] = uncertainty + "[来源1]"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, draft)])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="结合原文说明。", resource_id="r",
                       mode="chat" if field == "chat" else "summary",
                       web_research=False, model=FunctionModel(scripted))
    assert result.model_calls == 2 and drafts == 1
