"""Do not replace uncertain subtitle tool names with guessed brands."""

import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from tests.agent.conftest import seed

from siftark.agent.grounding import subtitle_name_problems
from siftark.agent.runtime import run_agent
from siftark.agent.types import AgentSource


def source(ref="来源1", text="把 repo 链接丢给 QQ 或 codex 安装 skill。", title="设计方法"):
    return AgentSource(ref, "library", title, text)


@pytest.mark.parametrize("text", ["把链接交给 Claude。[来源1]", "把链接交给 `Claude`。[来源1]"])
def test_uncertain_tool_name_cannot_become_guessed_brand(text):
    issues = subtitle_name_problems("方法", text, ["来源1"], {"来源1": source()}, {"来源1"})
    assert issues and "Claude" in issues[0]


@pytest.mark.parametrize("text", [
    "交给 Codex 安装 Skill，Agent 会整理 Context。[来源1]",
    "字幕未确定是否 Claude，可以先用 Codex。[来源1]",
    "视频没有提到 Claude。[来源1]",
])
def test_literal_names_generic_terms_and_explicit_uncertainty_are_allowed(text):
    assert not subtitle_name_problems("方法", text, ["来源1"], {"来源1": source()}, {"来源1"})


def test_names_use_bound_source_union_and_title_without_borrowing_other_citations():
    sources = {"来源1": source(), "来源2": source("来源2", text="可用 Claude。")}
    text = "可用 Claude。[来源1][来源2]"
    assert not subtitle_name_problems("方法", text, ["来源1", "来源2"], sources, {"来源1"})
    assert subtitle_name_problems("方法", text, ["来源1"], sources, {"来源1"})
    assert not subtitle_name_problems("方法", text, ["来源1"],
                                       {"来源1": source(title="Impeccable 与 Claude")}, {"来源1"})
    # This spelling guard is limited to caption evidence, not all prose.
    assert not subtitle_name_problems("方法", text, ["来源1"], sources, set())


@pytest.mark.parametrize("caption, name, supported", [
    ("复制 IMPACABLE 的 GITHUBREPO 链接给 codex 安装。", "GitHub repo", True),
    ("复制项目的 GitLabRepo 链接。", "GitLab repo", True),
    ("复制 NOTGITHUBREPO 链接。", "GitHub repo", False),
    ("复制 GITHUBREPLICA 链接。", "GitHub repo", False),
    ("把链接给 QQREPO。", "Claude", False),
    ("复制 GITHUBREPO 链接。", "Git", False),
    ("复制 GITHUBREPO 链接。", "HubRepo", False),
])
def test_joined_repo_caption_reaches_review_without_allowing_guessed_names(
    agent_conn, tmp_path, policy, caption, name, supported
):
    seed(agent_conn, "r", texts=[caption])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = 0
    reviews = []

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            review = next(json.loads(part.content) for message in messages for part in message.parts
                          if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            reviews.append(review)
            assert review["sources"][0]["text"] == caption
            if not supported:
                assert name not in review["draft"]["answer_md"]
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        if drafts > 1:
            assert "不能核实的英文名称" in str(messages[-1])
        answer = f"使用 {name} 链接。[来源1]" if drafts == 1 else "使用项目链接。[来源1]"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": answer,
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="怎么使用链接？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert len(reviews) == 1
    assert drafts == (1 if supported else 2)
    assert result.model_calls == drafts + 1
    assert (name in result.answer_md) is supported


@pytest.mark.parametrize("field", ["chat", "overview", "points", "takeaway"])
def test_guessed_brand_is_corrected_before_semantic_review_in_every_answer_field(
    agent_conn, tmp_path, policy, field
):
    seed(agent_conn, "r", texts=["把 repo 链接丢给 QQ 或 codex 安装 skill。"])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = 0
    events = []

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            review = next(json.loads(part.content) for message in messages for part in message.parts
                          if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            assert "Claude" not in str(review)
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        name = "Claude" if drafts == 1 else "Codex"
        if drafts > 1:
            assert "不能核实的英文名称" in str(messages[-1])
        draft = {
            "answer_md": "安装工具后开展设计。[来源1]", "overview": "视频介绍设计流程。[来源1]",
            "points": [{"text": "可安装这个 skill。", "source_refs": ["来源1"]}],
            "takeaway": "先安装工具再开始设计。[来源1]",
        }
        text = f"把链接交给 {name} 安装 skill。[来源1]"
        if field == "chat":
            draft.update(answer_md=text, overview="", points=[], takeaway="")
        elif field == "points":
            draft["points"] = [{"text": text.replace("[来源1]", ""), "source_refs": ["来源1"]}]
        else:
            draft[field] = text
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, draft)])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="有哪些实际使用的方法？", resource_id="r", web_research=False,
                       mode="chat" if field == "chat" else "summary", model=FunctionModel(scripted),
                       on_progress=events.append)
    assert result.model_calls == 3 and drafts == 2
    assert "Claude" not in result.answer_md
    corrections = [event for event in events if event["label"] == "正在修正来源与回答"]
    assert corrections and "英文名称与原文对应" in corrections[0]["detail"]
    assert "Claude" not in str(corrections)


@pytest.mark.parametrize("text", [
    "许可无法确定。视频使用 Claude。[来源1]",
    "许可未确定，视频使用 Claude。[来源1]",
    "许可未确定但视频使用 Claude。[来源1]",
])
def test_uncertainty_about_other_facts_does_not_allow_a_guessed_name(text):
    assert subtitle_name_problems("方法", text, ["来源1"], {"来源1": source()}, {"来源1"})


@pytest.mark.parametrize("intro", [
    "这支影片讲的是设计 skill。", "视频把设计方法归为一套 skill。", "本片用 skill 讲设计方法。",
    "这篇影片给的其实是一套可执行流程。", "这段视频提供一套设计方法。",
    "## 这篇影片给的其实是一套可执行流程。", "## 视频提供一套方法",
    "## 视频教你如何开始设计",
])
def test_uncited_video_introduction_is_corrected_before_review(agent_conn, tmp_path, policy, intro):
    seed(agent_conn, "r", texts=["这是一份设计 skill，帮助先确认产品目标。"])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        opening = intro
        if drafts > 1:
            assert "介绍了视频内容却没有引用" in str(messages[-1])
            opening += "[来源1]"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": opening + "\n\n先确认产品目标。[来源1]",
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="如何使用？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 3 and intro + "[来源1]" in result.answer_md


@pytest.mark.parametrize("navigation", [
    "## 视频教程中的实用方法",
    "视频教程中的实用方法",
    "```text\n这篇影片给的其实是一套可执行流程。\n```",
    "`这篇影片给的其实是一套可执行流程。`",
])
def test_video_navigation_and_code_samples_do_not_trigger_factual_opening_retry(
    agent_conn, tmp_path, policy, navigation
):
    seed(agent_conn, "r", texts=["安装 skill 后先确认产品目标。"])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        del messages
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": navigation + "\n\n先确认产品目标。[来源1]",
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="有哪些实际方法？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 2 and drafts == 1


def test_video_missing_content_needs_its_own_review_binding(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["本片提到后续步骤，但没有展开说明。"])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            review = next(json.loads(part.content) for message in messages for part in message.parts
                          if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            missing = next(item for item in review["bound_claims"] if item["label"] == "缺件1")
            assert missing["source_refs"] == ["来源1"]
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        missing = "视频提到后续步骤，但本片未展开。"
        if drafts > 1:
            assert "缺件1片段1介绍了视频内容却没有引用" in str(messages[-1])
            missing += "[来源1]"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": "现有资料只说明还有后续步骤。[来源1]", "missing": [missing],
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="后续如何操作？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 3 and result.missing[0].endswith("[来源1]")


@pytest.mark.parametrize("missing, feedback", [
    ("后续在1999年发布。[来源1]", "未被这些来源支持的数字"),
    ("后续只支持 Claude。[来源1]", "不能核实的英文名称"),
    ("原话是“需要删除所有收藏并重建索引”。[来源1]", "未找到对应原文的引文"),
])
def test_missing_cannot_bypass_hard_evidence_checks(
    agent_conn, tmp_path, policy, missing, feedback
):
    seed(agent_conn, "r", texts=["仅介绍 Codex 安装 skill，字幕没有展开后续步骤。"])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            review = next(json.loads(part.content) for message in messages for part in message.parts
                          if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            assert missing not in review["draft"]["missing"]
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        if drafts > 1:
            assert "缺件1片段1" in str(messages[-1]) and feedback in str(messages[-1])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": "先安装 skill。[来源1]",
            "missing": [missing if drafts == 1 else "现有字幕没有展开后续步骤。[来源1]"],
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="后续如何操作？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 3 and result.missing == ("现有字幕没有展开后续步骤。[来源1]",)


def test_generic_missing_notice_without_facts_does_not_need_a_citation(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "r", texts=["安装 skill 后先确认目标。"])

    async def scripted(messages, info):
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": "先确认目标。[来源1]", "missing": ["尚未提供补充材料。"],
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="如何操作？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 2 and result.missing == ("尚未提供补充材料。",)


def test_review_receives_read_title_when_caption_spelling_is_ambiguous(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "r", title="Impeccable 设计方法",
         texts=["这是 IMPACCABLE 设计 skill，先确认目标再开展设计。"])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    reviews = []

    async def scripted(messages, info):
        if not info.output_tools:
            review = next(json.loads(part.content) for message in messages for part in message.parts
                          if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            reviews.append(review)
            claim = review["bound_claims"][0]
            evidence = [item for item in review["sources"] if item["ref"] in claim["source_refs"]]
            assert "Impeccable" not in evidence[0]["text"]
            assert evidence[0].get("url") == "https://example.com/r"
            valid = any("Impeccable" in item.get("title", "") for item in evidence)
            return ModelResponse(parts=[TextPart(json.dumps({
                "valid": valid, "issues": [] if valid else ["没有给出工具名称的来源依据"],
            }, ensure_ascii=False))])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": "视频介绍的是 Impeccable 设计 skill。[来源1]",
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="这里介绍的工具叫什么？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 2 and len(reviews) == 1
    assert result.answer_md == "视频介绍的是 Impeccable 设计 skill。[来源1]"


@pytest.mark.parametrize("marker", [
    "**7. 先自检。**", "**7.**", "__7. 先自检。__", "__7.__",
    "*7. 先自检。*", "_7. 先自检。_", "**7、 先自检。**", "## **7. 先自检。**",
])
def test_emphasized_item_number_does_not_spend_a_correction_request(
    agent_conn, tmp_path, policy, marker
):
    seed(agent_conn, "r", texts=["先确认产品目标。"])
    drafts = 0
    answer = marker + " 先确认产品目标。[来源1]"

    async def scripted(messages, info):
        nonlocal drafts
        del messages
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": answer,
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="有哪些实际方法？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 2 and drafts == 1
    assert result.answer_md == answer


@pytest.mark.parametrize("answer", [
    "**7. 日期。** 在1990年发布。[来源1]",
    "**7.** 在1990年发布。[来源1]",
    "**67个毛病**需要修正。[来源1]",
    "**99%**是准确率。[来源1]",
    "**4.5万元**是售价。[来源1]",
    "**4. 售价30.9元。**[来源1]",
    "**7. 准确率99%。**[来源1]",
    "## **7. 准确率99%。**[来源1]",
    "**7. 未结束的格式。[来源1]",
])
def test_emphasized_items_keep_actual_numbers_and_factual_titles_checked(
    agent_conn, tmp_path, policy, answer
):
    seed(agent_conn, "r", texts=["先确认产品目标。"])
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            assert answer not in str(messages)
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        if drafts > 1:
            assert "未被这些来源支持的数字" in str(messages[-1])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": answer if drafts == 1 else "先确认产品目标。[来源1]",
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="有哪些实际方法？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 3 and drafts == 2
    assert result.answer_md == "先确认产品目标。[来源1]"


def test_adjacent_emphasized_items_cannot_borrow_the_next_items_citation(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "r", texts=["资料在1990年发布。"])
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            review = next(json.loads(part.content) for message in messages for part in message.parts
                          if isinstance(part, UserPromptPart) and part.content.startswith("{"))
            assert len(review["bound_claims"]) == 2
            assert all(claim["source_refs"] == ["来源1"] for claim in review["bound_claims"])
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        first = "**1. 发布。** 在1990年发布。"
        if drafts > 1:
            assert "回答片段1" in str(messages[-1])
            first += "[来源1]"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": first + "\n**2. 日期。** 资料记录1990年。[来源1]",
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="有哪些实际方法？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 3 and drafts == 2


@pytest.mark.parametrize("answer", [
    "**7. 先确认产品目标。[来源1]**",
    "__7. 先确认产品目标。[来源1]__",
    "## **7. 先确认产品目标。[来源1]**",
])
def test_emphasis_balanced_after_citation_keeps_ordinal_out_of_claim_figures(
    agent_conn, tmp_path, policy, answer
):
    seed(agent_conn, "r", texts=["先确认产品目标。"])
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        del messages
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": answer,
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="有哪些实际方法？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 2 and drafts == 1
    assert result.answer_md == answer


@pytest.mark.parametrize("answer", [
    "**7. 准确率99%。[来源1]**", "## **7. 售价30.9元。[来源1]**",
    "**7.** 1990. 年发布。[来源1]", "**7. 在1990年发布。[来源1]",
])
def test_normalizing_whole_item_does_not_strip_a_fact_twice_or_hide_missing_closure(
    agent_conn, tmp_path, policy, answer
):
    seed(agent_conn, "r", texts=["先确认产品目标。"])
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if not info.output_tools:
            assert answer not in str(messages)
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        drafts += 1
        if drafts > 1:
            assert "未被这些来源支持的数字" in str(messages[-1])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
            "answer_md": answer if drafts == 1 else "先确认产品目标。[来源1]",
        })])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       question="有哪些实际方法？", resource_id="r", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 3 and drafts == 2
