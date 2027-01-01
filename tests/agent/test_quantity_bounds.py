"""Numeric equality does not support an added inequality or a new metric."""
import json

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from tests.agent.conftest import seed
from tests.agent.test_tools import toolkit

from siftark.agent.grounding import draft_problems
from siftark.agent.runtime import run_agent
from siftark.agent.types import AgentSource, DraftAnswer, DraftPoint


@pytest.mark.parametrize("source,claim,rejected", [
    ("2分钟就完成。", "不到2分钟就完成。[来源1]", True),
    ("2分钟就完成。", "超过2分钟就完成。[来源1]", True),
    ("2分钟就完成。", "最多2分钟就完成。[来源1]", False),
    ("2分钟就完成。", "至少2分钟就完成。[来源1]", False),
    ("不到2分钟完成。", "少于2分钟完成。[来源1]", False),
    ("不到2分钟完成。", "不超过2分钟完成。[来源1]", False),
    ("不超过2分钟完成。", "不到2分钟完成。[来源1]", True),
    ("超过2分钟完成。", "至少2分钟完成。[来源1]", False),
    ("至少2分钟完成。", "超过2分钟完成。[来源1]", True),
    ("约2分钟完成。", "不超过2分钟完成。[来源1]", True),
    ("约2分钟完成。", "约2分钟完成。[来源1]", False),
    ("耗时不足2分鐘。", "耗时不到2分钟。[来源1]", False),
    ("最多1.0秒。", "最多1秒。[来源1]", False),
    ("支出至少1,000美元。", "支出超过1000美元。[来源1]", True),
    ("支出超过1000元。", "支出至少1000元。[来源1]", False),
    ("结果低于50%。", "结果不超过50%。[来源1]", False),
    ("2分钟不到完成。", "不到2分钟完成。[来源1]", False),
    ("2分钟以内完成。", "不到2分钟完成。[来源1]", True),
    ("2分钟左右完成。", "不超过2分钟完成。[来源1]", True),
    ("2分钟完成。", "并非不到2分钟完成。[来源1]", False),
    ("如果界面简单可以调整" + "这一部分讨论设计原则与产品感受" * 12
     + "那我们回到正题本片这次示范2分钟完成。", "本片这次示范不到2分钟。[来源1]", True),
])
def test_added_bound_needs_its_own_literal_evidence(
    agent_conn, tmp_path, policy, source, claim, rejected
):
    tools = toolkit(agent_conn, tmp_path, policy)
    tools.sources = [AgentSource(ref="来源1", origin="library", title="资料", text=source)]
    issues = draft_problems(DraftAnswer(answer_md=claim), tools, "chat")
    assert any("数量界限" in issue for issue in issues) is rejected


@pytest.mark.parametrize("mode", ["chat", "summary"])
def test_bounds_use_current_claim_refs_not_another_paragraph(
    agent_conn, tmp_path, policy, mode
):
    tools = toolkit(agent_conn, tmp_path, policy)
    tools.sources = [
        AgentSource(ref="来源1", origin="library", title="前段", text="不到2分钟完成。"),
        AgentSource(ref="来源2", origin="library", title="后段", text="2分钟完成。"),
    ]
    if mode == "chat":
        draft = DraftAnswer(answer_md="不到2分钟。[来源1]\n\n不到2分钟。[来源2]")
    else:
        draft = DraftAnswer(answer_md="导读", overview="有一项比较。[来源2]",
                            takeaway="比较示例。[来源2]", points=[
                                DraftPoint(text="不到2分钟。", source_refs=["来源2"]),
                            ])
    issues = draft_problems(draft, tools, mode)
    assert sum("数量界限" in issue for issue in issues) == 1
    if mode == "chat":
        draft.answer_md = "不到2分钟。[来源1]\n\n不到2分钟。[来源1][来源2]"
    else:
        draft.points[0].source_refs = ["来源1", "来源2"]
    assert not any("数量界限" in issue for issue in draft_problems(draft, tools, mode))


def test_sdk_corrects_added_inequality_before_semantic_review(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["视频这次示范，普通方式2分钟完成。"])
    calls = []

    async def scripted(messages, info):
        calls.append(info)
        if not info.output_tools:
            payload = next(json.loads(p.content) for m in messages for p in m.parts
                           if isinstance(p, UserPromptPart) and p.content.startswith("{"))
            assert payload["bound_claims"][0]["quantity_bounds"] == ["约2分钟"]
            assert "这次示范" in payload["draft"]["answer_md"]
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        if len(calls) == 1:
            body = "视频这次示范，普通方式不到2分钟完成。[来源1]"
        else:
            assert "数量界限" in str(messages[-1])
            body = "视频这次示范，普通方式约2分钟完成。[来源1]"
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": body})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       resource_id="r", question="这次示范的耗时怎样？", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == len(calls) == 3
    assert "约2分钟" in result.answer_md and "不到" not in result.answer_md


@pytest.mark.parametrize("source", [
    "巴黎不到2分钟，罗马2分钟。",
    "不是不到2分钟，而是2分钟。",
    "如果不到2分钟就结束，显示提示；实际2分钟。",
])
def test_ambiguous_or_conditional_same_numbers_still_need_semantic_review(
    agent_conn, tmp_path, policy, source
):
    seed(agent_conn, "r", texts=[source])
    reviews = []
    drafts = []

    async def scripted(messages, info):
        if not info.output_tools:
            payload = next(json.loads(p.content) for m in messages for p in m.parts
                           if isinstance(p, UserPromptPart) and p.content.startswith("{"))
            reviews.append(payload)
            if len(reviews) == 1:
                assert payload["bound_claims"][0]["quantity_bounds"] == ["不到2分钟"]
                return ModelResponse(parts=[TextPart(json.dumps({
                    "valid": False,
                    "issues": ["此界限的对象、否定或条件不支持这句话；只写明确行为。"],
                }, ensure_ascii=False))])
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        body = "整个示例不到2分钟。[来源1]" if not drafts else "资料展示了一次用时比较。[来源1]"
        drafts.append(body)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": body})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       resource_id="r", question="用时怎样？", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == 4 and len(reviews) == 2
    assert result.answer_md == "资料展示了一次用时比较。[来源1]"
    assert result.coverage["notes_read"] == result.coverage["web_sources"] == 0


@pytest.mark.parametrize("source,claim", [
    ("本次耗时<2分钟。", "本次耗时不到2分钟。[来源1]"),
    ("本次耗时＜2分鐘。", "本次耗时不到2分钟。[来源1]"),
    ("本次耗时<=2分钟。", "本次耗时不超过2分钟。[来源1]"),
    ("本次耗时≥2分钟。", "本次耗时至少2分钟。[来源1]"),
    ("本片这次示范2分钟完成。",
     "原文只有2分钟，不能据此推断本次完整流程确实不到2分钟。[来源1]"),
    ("本片这次示范2分钟完成。",
     "如果本次完整流程确实不到2分钟完成，那还需要更多依据。[来源1]"),
    ("等待2分钟，处理1分钟。", "处理不到2分钟。[来源1]"),
    ("不是本次完整流程确实不到2分钟，而是2分钟。",
     "不能据此推断完整流程确实不到2分钟。[来源1]"),
    ("本次耗时2分钟。", "原文没说不到2分钟。[来源1]"),
    ("本次耗时2分钟。", "原文未说明本次耗时不到2分钟。[来源1]"),
    ("本次耗时2分钟。", "原文不支持不到2分钟的说法。[来源1]"),
    ("本次耗时2分钟。", "原文无证据说明本次耗时不到2分钟。[来源1]"),
    ("本次耗时2分钟。", "别推断本次耗时不到2分钟。[来源1]"),
    ("本次耗时2分钟。", "原文否认不到2分钟的说法。[来源1]"),
    ("余额为−2元。", "余额低于2元。[来源1]"),
    ("余额为﹣2元。", "余额低于2元。[来源1]"),
    ("余额为－2元。", "余额低于2元。[来源1]"),
    ("本次耗时2分钟。", "‘不到2分钟’这一说法没有原文依据。[来源1]"),
    ("本次耗时2分钟。", "‘不到2分钟’这一比较尚未核实。[来源1]"),
    ("本次耗时2分钟。", "‘不到2分钟’这种界限原文没说。[来源1]"),
    ("本次耗时2分钟。", "‘不到2分钟’这种表述不应视为确定结论。[来源1]"),
    ("本次耗时2分钟。", "‘不到2分钟’的结论目前无证据。[来源1]"),
])
def test_sdk_defers_operators_long_qualifiers_and_different_metrics_to_semantics(
    agent_conn, tmp_path, policy, source, claim
):
    seed(agent_conn, "r", texts=[source])
    calls = []

    async def scripted(messages, info):
        calls.append(info)
        if not info.output_tools:
            payload = next(json.loads(p.content) for m in messages for p in m.parts
                           if isinstance(p, UserPromptPart) and p.content.startswith("{"))
            assert payload["draft"]["answer_md"] == claim
            assert payload["bound_claims"][0]["quantity_bounds"]
            return ModelResponse(parts=[TextPart('{"valid":true,"issues":[]}')])
        assert len(calls) == 1, "The valid claim must not be blocked before semantic review."
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"answer_md": claim})])

    result = run_agent(agent_conn, library_root=tmp_path, policy=policy, provider=None,
                       resource_id="r", question="本次用时如何理解？", web_research=False,
                       model=FunctionModel(scripted))
    assert result.model_calls == len(calls) == 2
    assert result.answer_md == claim
