from __future__ import annotations

import asyncio
import json
import threading

import pytest
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from tests.agent.conftest import seed

from siftark.agent.runtime import run_agent
from siftark.agent.types import AgentCancelled, AgentError
from siftark.search.scope import SearchScope


def final(info, payload):
    if not info.output_tools:
        return ModelResponse(parts=[TextPart(json.dumps(payload))])
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])


def is_review(info):
    if not info.output_tools:
        return True
    return "valid" in info.output_tools[0].parameters_json_schema.get("properties", {})


def answer(text="作者强调工具调用要受安全约束。[来源1]", **kwargs):
    return {
        "answer_md": text,
        "overview": "",
        "points": [],
        "takeaway": "",
        "missing": [],
        **kwargs,
    }


def invoke(conn, tmp_path, policy, function, **kwargs):
    return run_agent(
        conn,
        library_root=tmp_path,
        policy=policy,
        provider=None,
        question=kwargs.pop("question", "请说明资料中的整体安全观点"),
        model=FunctionModel(function),
        **kwargs,
    )


def test_real_sdk_search_read_feedback_cycle_on_same_sql_thread(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "r", texts=["作者强调工具调用要受安全约束。"])
    calls = []

    async def scripted(messages, info):
        calls.append(messages)
        if is_review(info):
            assert info.model_settings["extra_body"]["thinking"] == {"type": "disabled"}
            assert info.model_settings["max_tokens"] == 64 * 1024
            return final(info, {"valid": True, "issues": []})
        tools = [
            part
            for message in messages
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        if not tools:
            return ModelResponse(parts=[ToolCallPart("search_library", {"query": "安全"})])
        if tools[-1].tool_name == "search_library":
            assert tools[-1].content["hits"][0]["doc_id"] == ids[0]
            return ModelResponse(parts=[ToolCallPart("read_source", {"doc_id": ids[0]})])
        assert tools[-1].tool_name == "read_source"
        assert (
            tools[-1].content["units"][0]["blocks"][0]["text"] == "作者强调工具调用要受安全约束。"
        )
        return final(info, answer())

    result = invoke(agent_conn, tmp_path, policy, scripted, web_research=False)
    assert result.model_calls == 4
    assert result.tool_calls == 3
    assert result.sources[0].doc_id == ids[0]
    assert result.coverage["semantic_review"] == "ok"


@pytest.mark.parametrize("mode", ["chat", "summary"])
def test_unlabelled_video_speaker_is_not_assigned_to_video_author(
    agent_conn, tmp_path, policy, mode
):
    seed(agent_conn, "r", texts=["我小时候被抢过。我在中国住了多年，回法国后不谨慎。"])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.commit()
    drafts = []
    reviews = []

    async def scripted(messages, info):
        if is_review(info):
            payload = next(
                json.loads(part.content) for message in messages for part in message.parts
                if isinstance(part, UserPromptPart) and part.content.startswith('{"question":')
            )
            reviews.append(payload)
            return final(info, {"valid": True, "issues": []})
        drafts.append(messages)
        text = (
            "视频作者小时候被抢，回法国后也不谨慎。" if len(drafts) == 1 else
            "视频分别引述小时候被抢的经历；另有说法提及回法国后不谨慎。"
        )
        if mode == "summary":
            return final(info, answer(
                "视频包含安全相关经历。",
                overview="视频引述安全相关经历。[来源1]",
                points=[{"text": text, "source_refs": ["来源1"]}],
                takeaway="注意区分不同引述的经历。[来源1]",
            ))
        return final(info, answer(text + "[来源1]"))

    result = invoke(agent_conn, tmp_path, policy, scripted,
                    resource_id="r", mode=mode, web_research=False)
    assert len(drafts) == 2
    assert "视频分别引述" in result.answer_md
    assert reviews[0]["sources"][0]["speaker_identity"] == "not_verified"


@pytest.mark.parametrize("question,brief", [
    ("请用两句话说明工具如何让模型继续工作。", True),
    ("请不要简短回答，请详细说明工具如何让模型继续工作。", False),
    ("请先用两句话总结，再详细分析工具如何让模型继续工作。", False),
])
def test_followup_length_honors_brief_negated_and_detailed_requests(
    agent_conn, tmp_path, policy, question, brief
):
    seed(agent_conn, "r", texts=["工具返回结果后，模型可以继续判断并回答。"])
    drafts = []

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts.append(messages)
        if len(drafts) == 1:
            return final(info, answer("工具返回结果后，模型可以继续判断并回答。" * 20 + "[来源1]"))
        return final(info, answer("工具把执行结果交回模型，模型据此继续判断或回答。[来源1]"))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r",
                    question=question, web_research=False)
    assert len(drafts) == (2 if brief else 1)
    assert (len(result.answer_md) < 180) if brief else (len(result.answer_md) > 240)
    assert result.sources[0].ref == "来源1"


def test_selected_summary_reads_249_and_faithfully_merges_theme_points(
    agent_conn, tmp_path, policy
):
    texts = ["工具需要约束，权限由人明确授予。"] * 249
    texts[120] = "作者举例，不到"
    texts[121] = "70年就发生了变化；有执行反馈才能修正计划。"
    texts[248] = "最后还需要核对证据；安全约束贯穿工具调用。"
    ids = seed(agent_conn, "r", texts=texts)
    observed = []

    async def scripted(messages, info):
        observed.append(messages)
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        prompt = next(
            part.content
            for message in messages
            for part in message.parts
            if isinstance(part, UserPromptPart)
        )
        assert "不到70年就发生了变化" in prompt and texts[248] in prompt
        assert '"save_intent":"page"' in prompt
        assert prompt.count('"ref":"来源') == 7
        return final(
            info,
            answer(
                text="视频介绍受约束的工具循环。[来源1][来源4][来源7]",
                overview="视频把执行反馈与安全约束放在同一个工具循环里。[来源1][来源4]",
                points=[
                    {"text": "工具权限由人授予，执行始终受约束。", "source_refs": ["来源1"]},
                    {
                        "text": "作者以不到70年的变化为例，讨论依据执行反馈调整计划。",
                        "source_refs": ["来源4"],
                    },
                    {
                        "text": "最后核对来源，安全约束贯穿整个处理过程。",
                        "source_refs": ["来源7"],
                    },
                ],
                takeaway="这份收藏提供了组织安全工具循环的思路。[来源1][来源4][来源7]",
            ),
        )

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", mode="summary")
    assert len(result.points) == 3
    assert [source.doc_id for source in result.sources] == [ids[0], ids[120], ids[240]]
    assert ids[121] in result.sources[1].doc_ids and ids[248] in result.sources[2].doc_ids
    assert [source.ref for source in result.sources] == ["来源1", "来源2", "来源3"]
    assert result.coverage["complete_blocks"] == 249
    assert result.coverage["scope_complete"] is True
    assert result.model_calls == 2
    assert result.answer_md.count("\n- ") == 3
    assert "[来源4]" not in result.answer_md and "[来源7]" not in result.answer_md
    assert result.points[1].source_refs == ("来源2",)


def test_current_turn_source_validation_retries_with_feedback(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["模型没有自主授权权限。"])
    drafts = 0
    retry_seen = False

    async def scripted(messages, info):
        nonlocal drafts, retry_seen
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts += 1
        if drafts == 1:
            return final(info, answer("模型没有自主授权权限。[来源99]"))
        retry_seen = "本轮实际读取" in str(messages)
        return final(info, answer("模型没有自主授权权限。[来源1]"))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r")
    assert result.model_calls == 3
    assert retry_seen
    assert "来源99" not in result.answer_md


def test_unsupported_number_is_returned_to_model_for_repair(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["工具执行预算是八次。"])
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts += 1
        return final(
            info,
            answer("预算是99次。[来源1]" if drafts == 1 else "资料说工具执行预算是8次。[来源1]"),
        )

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r")
    assert result.model_calls == 3
    assert "99" not in result.answer_md
    assert "8" in result.answer_md


def test_theme_feedback_identifies_exact_theme_number_and_bound_sources(
    agent_conn, tmp_path, policy
):
    texts = ["作者讨论工具反馈。"] * 80
    texts[43] = "作者举例，不到70年就发生了变化。"
    seed(agent_conn, "r", texts=texts)
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts += 1
        if drafts > 1:
            feedback = str(messages)
            assert "主题1「作者以不到70年的变化为例" in feedback
            assert "未被这些来源支持的数字： 70" in feedback
            assert "绑定[来源1]" in feedback
        ref = "来源1" if drafts == 1 else "来源2"
        return final(
            info,
            answer(
                "作者讨论反馈。[来源1]",
                points=[{"text": "作者以不到70年的变化为例讨论反馈。", "source_refs": [ref]}],
            ),
        )

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r")
    assert result.model_calls == 3
    assert result.points[0].source_refs == ("来源2",)


def test_bare_source_ranges_receive_specific_citation_feedback(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["工具需要约束。"])
    drafts = 0

    async def scripted(messages, info):
        nonlocal drafts
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts += 1
        if drafts > 1:
            assert "裸来源编号来源1" in str(messages)
            assert "不要写编号范围" in str(messages)
        return final(
            info, answer("工具需要约束。来源1" if drafts == 1 else "工具需要约束。[来源1]")
        )

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r")
    assert result.model_calls == 3
    assert result.answer_md == "工具需要约束。[来源1]"


def test_semantic_negation_error_requires_bounded_correction(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["工具不能自主批准视频转写。"])
    drafts = 0
    review_modes = []

    async def scripted(messages, info):
        nonlocal drafts
        if is_review(info):
            review_modes.append(info.model_settings["extra_body"]["thinking"]["type"])
            payload = next(
                json.loads(part.content)
                for message in messages
                for part in message.parts
                if isinstance(part, UserPromptPart) and part.content.startswith('{"question":')
            )
            bad = "工具可以自主批准" in payload["draft"]["answer_md"]
            return final(
                info,
                {
                    "valid": not bad,
                    "issues": ["草稿把禁止自主批准写成可以批准，请保留否定。"] if bad else [],
                },
            )
        drafts += 1
        return final(
            info,
            answer(
                "工具可以自主批准视频转写。[来源1]"
                if drafts == 1
                else "视频转写必须由人批准，工具不能自行批准。[来源1]"
            ),
        )

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r")
    assert result.model_calls == 5
    assert review_modes == ["disabled", "enabled", "enabled"]
    assert "不能自行批准" in result.answer_md


def test_repeated_semantic_failure_is_honest_failure(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["工具不能自主批准。"])

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": False, "issues": ["结论主体错误。"]})
        return final(info, answer("工具可以自主批准。[来源1]"))

    with pytest.raises(AgentError) as raised:
        invoke(agent_conn, tmp_path, policy, scripted, resource_id="r")
    assert raised.value.category == "evidence_unverified"
    assert raised.value.model_calls == 7
    assert raised.value.sources
    assert "可以自主批准" not in str(raised.value)


def test_multiturn_history_retains_question_but_reloads_sources(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["作者强调工具调用要受安全约束。"])
    prompts = []

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        prompts.append(messages)
        return final(info, answer())

    first = invoke(
        agent_conn, tmp_path, policy, scripted, resource_id="r", question="这份资料讲什么"
    )
    second = invoke(
        agent_conn,
        tmp_path,
        policy,
        scripted,
        resource_id="r",
        question="刚才的安全观点再说具体一些",
        history_json=first.history_json,
    )
    assert "这份资料讲什么" in str(prompts[1])
    assert "上轮引用，需重新核对" in str(prompts[1])
    assert second.sources[0].ref == "来源1"
    history = json.loads(second.history_json)
    assert len(history["conversation"]) == 4
    assert "ToolReturnPart" not in second.history_json


def test_history_of_different_scope_is_never_fed_to_model(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["作者强调工具调用要受安全约束。"])
    prompts = []

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        prompts.append(str(messages))
        return final(info, answer())

    first = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", question="私人前文标记")
    invoke(
        agent_conn,
        tmp_path,
        policy,
        scripted,
        scope=SearchScope(capture_id="r-capture"),
        history_json=first.history_json,
    )
    assert "私人前文标记" not in prompts[1]


def test_model_request_budget_preserves_reads_and_never_records_injected_cost(
    agent_conn, tmp_path, policy
):
    ids = seed(agent_conn, "r", texts=["安全正文"])
    recorded = []

    async def loop(messages, info):
        return ModelResponse(parts=[ToolCallPart("read_source", {"doc_id": ids[0]})])

    with pytest.raises(AgentError) as raised:
        invoke(agent_conn, tmp_path, policy, loop, cost_recorder=recorded.append)
    assert raised.value.category == "budget_exceeded"
    assert raised.value.model_calls == 8
    assert raised.value.sources[0].doc_id == ids[0]
    assert recorded == []


def test_tool_budget_has_no_permission_or_media_tools(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "r", texts=["安全正文"])

    async def loop(messages, info):
        names = {tool.name for tool in info.function_tools}
        assert not {"approve", "approve_deep_read", "asr", "vision", "set_policy"} & names
        return ModelResponse(
            parts=[
                ToolCallPart("read_source", {"doc_id": ids[0]}, tool_call_id=f"call-{index}")
                for index in range(20)
            ]
        )

    with pytest.raises(AgentError) as raised:
        invoke(agent_conn, tmp_path, policy, loop)
    assert raised.value.category in ("tool_budget", "budget_exceeded")
    assert raised.value.tool_calls <= 20


def test_cancel_during_model_request_preserves_already_read_content(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["安全正文"])
    event = threading.Event()

    async def slow(messages, info):
        await asyncio.sleep(2)
        return final(info, answer())

    timer = threading.Timer(0.1, event.set)
    timer.start()
    try:
        with pytest.raises(AgentCancelled) as raised:
            invoke(agent_conn, tmp_path, policy, slow, resource_id="r", cancel_event=event)
        assert raised.value.sources
        assert raised.value.model_calls == 1
    finally:
        timer.cancel()


def test_progress_is_human_text_and_does_not_contain_paths_or_errors(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["作者强调工具调用要受安全约束。"])
    events = []

    async def scripted(messages, info):
        return (
            final(info, {"valid": True, "issues": []}) if is_review(info) else final(info, answer())
        )

    invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", on_progress=events.append)
    assert events[-1]["stage"] == "completed"
    assert all({"stage", "label", "detail"} <= item.keys() for item in events)
    assert str(tmp_path) not in str(events)


def test_raw_model_exception_never_reaches_ui(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["正文"])

    async def fails(messages, info):
        raise RuntimeError("API_TOKEN=secret-credential at /Users/private/.secrets/key")

    with pytest.raises(AgentError) as raised:
        invoke(agent_conn, tmp_path, policy, fails, resource_id="r")
    assert raised.value.category == "model_unavailable"
    assert "secret-credential" not in str(raised.value)
    assert raised.value.model_calls == 1


def test_reference_compression_preserves_source_one_and_ten(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "r", texts=["作者讨论受约束的工具。"] * 400)

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        return final(info, answer("开头与结尾都强调受约束的工具。[来源1][来源10]"))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r")
    assert result.answer_md.endswith("[来源1][来源2]")
    assert [source.doc_id for source in result.sources] == [ids[0], ids[360]]
    assert result.sources[1].doc_ids == tuple(ids[360:400])


def test_very_short_summary_one_point_honest_limited_material(agent_conn, tmp_path, policy):
    seed(
        agent_conn, "r", title="一个网站入口", intent="site_entry", texts=["这个入口提供工具导航。"]
    )

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        return final(
            info,
            answer(
                "网站提供工具导航。[来源1]",
                overview="这是工具导航入口。[来源1]",
                points=[{"text": "入口汇集工具导航。", "source_refs": ["来源1"]}],
                takeaway="可作为找工具的入口。[来源1]",
            ),
        )

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", mode="summary")
    assert len(result.points) == 1
    assert "正文较短" in result.answer_md
    assert "可导入更完整资料" in str(result.missing)


@pytest.mark.parametrize("bad", [
    "- 甲地需要8秒。[来源2]\n- 乙地需要25秒。[来源1]",
    "甲地需要8秒。\n\n乙地需要25秒。[来源2]\n\n甲地需要8秒。[来源1]",
])
def test_chat_quantities_cannot_borrow_other_items_evidence(agent_conn, tmp_path, policy, bad):
    ids = seed(agent_conn, "r", texts=["甲地需要8秒。", "乙地需要25秒。"])
    agent_conn.execute("UPDATE documents SET start_ms=120000,end_ms=121000 WHERE doc_id=?",
                       (ids[1],))
    agent_conn.commit()
    drafts = []
    good = "1. 甲地需要8秒。[来源1]\n2. 乙地需要25秒。[来源2]"

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts.append(messages)
        return final(info, answer(bad if len(drafts) == 1 else good))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert len(drafts) == 2
    assert "未被这些来源支持的数字" in str(drafts[-1])
    assert result.answer_md == good
    assert result.model_calls == 3


def test_same_item_with_separate_citation_groups_cannot_borrow_previous_groups_source(
    agent_conn, tmp_path, policy
):
    ids = seed(agent_conn, "r", texts=["巴黎8秒，电脑无人看守。", "印度12秒，纽约25秒。"])
    agent_conn.execute("UPDATE documents SET start_ms=120000,end_ms=121000 WHERE doc_id=?",
                       (ids[1],))
    agent_conn.commit()
    drafts = []
    reviews = []
    good = "1. 电脑无人看守。[来源1]；另有巴黎8秒、印度12秒、纽约25秒的说法。[来源1][来源2]"

    async def scripted(messages, info):
        if is_review(info):
            payload = next(
                json.loads(part.content) for message in messages for part in message.parts
                if isinstance(part, UserPromptPart) and part.content.startswith('{"question":')
            )
            reviews.append(payload)
            return final(info, {"valid": True, "issues": []})
        drafts.append(messages)
        return final(info, answer(
            "1. 电脑无人看守。[来源1]；另有巴黎8秒、印度12秒、纽约25秒的说法。[来源2]"
            if len(drafts) == 1 else good
        ))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert len(drafts) == 2
    assert len(reviews[0]["bound_claims"]) == 2
    assert reviews[0]["bound_claims"][1]["source_refs"] == ["来源1", "来源2"]
    assert result.answer_md == good


def test_direct_inline_quote_cannot_borrow_an_earlier_citation_in_the_same_item(
    agent_conn, tmp_path, policy
):
    ids = seed(agent_conn, "r", texts=[
        "设计师动手前先弄懂这个东西是什么给谁用", "以及在什么情境下用每个细节才有依据",
    ])
    agent_conn.execute("UPDATE documents SET start_ms=120000,end_ms=121000 WHERE doc_id=?",
                       (ids[1],))
    agent_conn.commit()
    drafts = []
    good = ("1. 先弄懂目的和用户。[来源1]；视频引述设计师原话"
            "「这个东西是什么、给谁用、以及在什么情境下用」。[来源1][来源2]")

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts.append(messages)
        return final(info, answer(good.replace("[来源1][来源2]", "[来源2]")
                                  if len(drafts) == 1 else good))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert len(drafts) == 2 and result.model_calls == 3
    assert "未找到对应原文的引文" in str(drafts[-1])
    assert result.answer_md == good


@pytest.mark.parametrize("body", [
    "1. 甲地需要8秒。[来源1]\n2. 乙地需要25秒。[来源2]",
    "## 1. 两地用时\n- 甲地需要8秒。[来源1]\n- 乙地需要25秒。[来源2]",
    "## 2 个要点\n- 甲地需要8秒。[来源1]\n- 乙地需要25秒。[来源2]",
    "甲地需要8秒，乙地需要25秒。[来源1][来源2]",
    "甲地需要8秒，乙地需要25秒。[来源1]\n[来源2]",
    "甲地需要8秒，乙地需要25秒。[来源1]、[来源2]",
])
def test_list_numbering_is_not_a_fact_and_same_claim_allows_union(
    agent_conn, tmp_path, policy, body
):
    ids = seed(agent_conn, "r", texts=["甲地需要8秒。", "乙地需要25秒。"])
    agent_conn.execute("UPDATE documents SET start_ms=120000,end_ms=121000 WHERE doc_id=?",
                       (ids[1],))
    agent_conn.commit()

    async def scripted(messages, info):
        return final(info, {"valid": True, "issues": []}) if is_review(info) else final(
            info, answer(body)
        )

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert result.model_calls == 2
    assert result.answer_md == body


def test_numbered_item_keeps_real_decimal_and_retries_unsupported_value(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "r", texts=["价格为29.9元。"])
    drafts = []

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts.append(messages)
        return final(info, answer(
            "1. 价格为30.9元。[来源1]" if len(drafts) == 1 else "1. 价格为29.9元。[来源1]"
        ))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert len(drafts) == 2
    assert result.answer_md == "1. 价格为29.9元。[来源1]"


def test_heading_quantity_is_still_a_fact_when_it_is_not_navigation(
    agent_conn, tmp_path, policy
):
    seed(agent_conn, "r", texts=["价格为29.9元。"])
    drafts = []

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts.append(messages)
        return final(info, answer(
            "## 1. 价格30.9元。[来源1]" if len(drafts) == 1 else
            "## 1. 价格29.9元。[来源1]"
        ))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert len(drafts) == 2
    assert result.answer_md == "## 1. 价格29.9元。[来源1]"


def test_semantic_review_uses_each_items_refs_and_can_correct_misbound_example(
    agent_conn, tmp_path, policy
):
    ids = seed(agent_conn, "r", texts=["重庆街头行李箱无人看守。", "电脑放了几个小时没被偷。"])
    agent_conn.execute("UPDATE documents SET start_ms=120000,end_ms=121000 WHERE doc_id=?",
                       (ids[1],))
    agent_conn.commit()
    drafts = []
    reviews = []

    async def scripted(messages, info):
        if is_review(info):
            payload = next(
                json.loads(part.content) for message in messages for part in message.parts
                if isinstance(part, UserPromptPart) and part.content.startswith('{"question":')
            )
            reviews.append(payload)
            claim = payload["bound_claims"][0]
            evidence = "".join(source["text"] for source in payload["sources"]
                               if source["ref"] in claim["source_refs"])
            valid = "行李箱" in evidence
            issues = [] if valid else ["第一项行李箱仅来源一支持，须修正绑定。"]
            return final(info, {"valid": valid, "issues": issues})
        drafts.append(messages)
        return final(info, answer(
            f"- 重庆街头行李箱无人看守。[来源{2 if len(drafts) == 1 else 1}]\n"
            "- 电脑放了几个小时没被偷。[来源2]"
        ))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert len(drafts) == 2
    # Draft 1 cites only 来源2 (fast flags & escalates to thinking); draft 2 cites 2 sources.
    assert len(reviews) == 3
    assert reviews[0]["bound_claims"][0]["source_refs"] == ["来源2"]
    assert reviews[-1]["bound_claims"][0]["source_refs"] == ["来源1"]
    assert "行李箱无人看守。[来源1]" in result.answer_md


def test_video_review_has_saved_coverage_without_inventing_total_duration(
    agent_conn, tmp_path, policy
):
    ids = seed(agent_conn, "r", texts=["视频引述安全经历。", "广告放在片尾，推荐护肤品。"])
    agent_conn.execute("UPDATE resources SET content_type='video' WHERE resource_id='r'")
    agent_conn.execute("UPDATE documents SET start_ms=518780,end_ms=568840 WHERE doc_id=?",
                       (ids[1],))
    agent_conn.commit()
    drafts = []
    reviews = []

    async def scripted(messages, info):
        if is_review(info):
            payload = next(
                json.loads(part.content) for message in messages for part in message.parts
                if isinstance(part, UserPromptPart) and part.content.startswith('{"question":')
            )
            reviews.append(payload)
            source = next(item for item in payload["sources"] if item["ref"] == "来源2")
            assert source["start_ms"] == 518780 and source["end_ms"] == 568840
            assert source["saved_coverage_end_ms"] == 568840
            assert "video_duration_ms" not in source
            valid = "后半段" not in payload["bound_claims"][0]["text"]
            return final(info, {"valid": valid,
                                "issues": [] if valid else ["来源明确为片尾，不能改成后半段。"]})
        drafts.append(messages)
        return final(info, answer(
            "视频后半段实为护肤品广告。[来源2]" if len(drafts) == 1 else
            "视频末尾有护肤品广告。[来源2]"
        ))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert len(drafts) == len(reviews) == 2
    assert result.answer_md == "视频末尾有护肤品广告。[来源1]"


@pytest.mark.parametrize("body,needs_retry", [
    ("这个字段表示回答正文。[来源1]</answer_md>", True),
    ("`<answer_md>` 表示回答正文。[来源1]", False),
    ("字段示例：[来源1]\n```xml\n<answer_md>回答正文</answer_md>\n```", False),
    ("字段示例：[来源1]\n````xml\n```\n<answer_md>回答正文</answer_md>\n```\n````", False),
])
def test_output_wrapper_is_repaired_but_legitimate_xml_examples_are_preserved(
    agent_conn, tmp_path, policy, body, needs_retry
):
    seed(agent_conn, "r", texts=["answer_md 字段表示回答正文。"])
    drafts = []

    async def scripted(messages, info):
        if is_review(info):
            return final(info, {"valid": True, "issues": []})
        drafts.append(messages)
        return final(info, answer(body if len(drafts) == 1 else "这个字段表示回答正文。[来源1]"))

    result = invoke(agent_conn, tmp_path, policy, scripted, resource_id="r", web_research=False)
    assert len(drafts) == (2 if needs_retry else 1)
    assert result.answer_md == ("这个字段表示回答正文。[来源1]" if needs_retry else body)


def test_review_input_omits_uncited_sources_and_falls_back_when_zero_refs(
    agent_conn, tmp_path, policy
):
    from siftark.agent.grounding import review_input
    from siftark.agent.tools import AgentTools
    from siftark.agent.types import AgentSource, DraftAnswer

    tools = AgentTools(
        agent_conn,
        library_root=tmp_path,
        policy=policy,
        scope=SearchScope(),
        resource_id=None,
        web_research=False,
        workdir=tmp_path,
    )
    tools.sources = [
        AgentSource(ref=f"来源{i}", origin="library", title=f"T{i}", text=f"正文{i}")
        for i in range(1, 65)
    ]
    draft = DraftAnswer(answer_md="要点甲。[来源2]\n要点乙。[来源41]")
    payload = json.loads(review_input(draft, tools, question="总结", mode="chat"))
    assert [s["ref"] for s in payload["sources"]] == ["来源2", "来源41"]

    uncited = DraftAnswer(answer_md="尚无足够引用。")
    fallback = json.loads(review_input(uncited, tools, question="总结", mode="chat"))
    assert len(fallback["sources"]) == 64


def test_parallel_safe_tool_classification_is_strictly_read_only(agent_conn, tmp_path, policy):
    from siftark.agent.runtime import _is_parallel_safe_tool
    from siftark.agent.tools import AgentTools

    tools = AgentTools(
        agent_conn,
        library_root=tmp_path,
        policy=policy,
        scope=SearchScope(),
        resource_id=None,
        web_research=True,
        calculation=True,
        workdir=tmp_path,
    )
    for fn in (
        tools.list_resources,
        tools.search_library,
        tools.inspect_resource_state,
        tools.list_capabilities,
        tools.search_public_web,
    ):
        assert _is_parallel_safe_tool(fn, tools) is True
    for fn in (
        tools.read_resource,
        tools.read_source,
        tools.read_notes,
        tools.read_original_link,
        tools.read_public_web,
        tools.propose_action,
        tools.execute_command,
        tools.x_vault_query,
    ):
        assert _is_parallel_safe_tool(fn, tools) is False


def test_risk_gated_review_thinking_escalation_and_complex_bypass(agent_conn, tmp_path, policy):
    # 1. Fast non-thinking review flags uncertainty -> escalates to thinking review -> confirms ok.
    seed(agent_conn, "r", texts=["工具执行需要经过人工确认。"])
    modes: list[str] = []

    async def escalate_confirm(messages, info):
        if is_review(info):
            mode = info.model_settings["extra_body"]["thinking"]["type"]
            modes.append(mode)
            if mode == "disabled":
                return final(info, {"valid": True, "issues": ["疑似需要核对条件"]})
            return final(info, {"valid": True, "issues": []})
        return final(info, answer("工具执行需要人工确认。[来源1]"))

    res = invoke(agent_conn, tmp_path, policy, escalate_confirm, resource_id="r")
    assert modes == ["disabled", "enabled"]
    assert res.model_calls == 3

    # 2. Long answer (>600 chars) bypasses fast review and goes straight to thinking.
    long_text = "工具执行需要经过人工确认，不可绕过安全策略。" * 35
    seed(agent_conn, "r_long", texts=[long_text])
    long_modes: list[str] = []

    async def long_review(messages, info):
        if is_review(info):
            long_modes.append(info.model_settings["extra_body"]["thinking"]["type"])
            return final(info, {"valid": True, "issues": []})
        return final(info, answer(long_text[:650] + "[来源1]"))

    res_long = invoke(agent_conn, tmp_path, policy, long_review, resource_id="r_long")
    assert long_modes == ["enabled"]
    assert res_long.model_calls == 2

    # 3. Single remaining request skips fast review and goes straight to thinking.
    from tests.agent.test_configured_limits import configured

    tight_modes: list[str] = []

    async def tight_review(messages, info):
        if is_review(info):
            tight_modes.append(info.model_settings["extra_body"]["thinking"]["type"])
            return final(info, {"valid": True, "issues": []})
        return final(info, answer("工具执行需要人工确认。[来源1]"))

    res_tight = invoke(
        agent_conn,
        tmp_path,
        configured(policy, max_model_calls=2),
        tight_review,
        resource_id="r",
    )
    assert tight_modes == ["enabled"]
    assert res_tight.model_calls == 2
