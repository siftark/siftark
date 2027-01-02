"""Wave-1 regression tests for local LLM options/<think>, evidence fidelity, and pipeline."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from smlib import FakeLlmProvider, points_payload, seed_article_resource

from siftark.agent.model import _response
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import LlmConfig, Policy
from siftark.policy.llm_options import LlmOptions
from siftark.summarize.citations import SpanRef
from siftark.summarize.evidence import (
    DROP_HEDGED_NEGATION,
    DROP_NEGATION_FLIP,
    DROP_NUMBER_MISMATCH,
    DROP_QUOTE_NOT_IN_SPAN,
    TEMPLATE_ARTICLE,
    TEMPLATE_VIDEO,
    _adjacent_window,
    answer_evidence_failures,
    bind_evidence,
    parse_model_output,
)
from siftark.summarize.llm import (
    DeepSeekLlmProvider,
    LlmError,
    OmlxLlmProvider,
    estimate_tokens,
    strip_thinking_tags,
)
from siftark.summarize.pipeline import _prescreen_spans_with_local_decision, summarize_resource


def _local_provider(
    handler,
    *,
    wire: str = "compatible",
    options: LlmOptions | None = None,
) -> DeepSeekLlmProvider:
    policy = Policy.from_dict(DEFAULT_POLICY_DICT)
    policy = replace(
        policy,
        llm=LlmConfig(
            provider="openai",
            base_url="http://127.0.0.1:11434/v1",
            model="qwen3:8b",
            key_ref="",
            wire=wire,
            allow_local_http=True,
            options=options or LlmOptions.for_context(32_768),
        ),
    )
    return DeepSeekLlmProvider(policy, transport=httpx.MockTransport(handler))


class TestLocalLlmContextAndThinking:
    def test_llm_options_scales_cleanly_for_32k_and_64k_local_models(self) -> None:
        opt32 = LlmOptions(context_window=32_768)
        assert opt32.context_window == 32_768
        assert opt32.max_input_tokens == 24_576
        assert opt32.max_output_tokens == 8_192
        assert opt32.answer_max_tokens == 4_096
        assert opt32.review_max_tokens == 8_192
        assert (
            opt32.max_input_tokens + max(opt32.answer_max_tokens, opt32.review_max_tokens)
            <= 32_768
        )

        opt64 = LlmOptions.for_context(65_536)
        assert opt64.context_window == 65_536
        assert opt64.max_input_tokens == 49_152
        assert opt64.review_max_tokens == 16_384

        # Incoherent explicit values and impossibly tiny windows still fail validation.
        with pytest.raises(ValueError):
            LlmOptions(context_window=1_024)
        with pytest.raises(ValueError):
            LlmOptions(context_window=32_768, max_input_tokens=30_000, review_max_tokens=8_192)

    def test_cjk_token_estimate_allows_chinese_prompt_on_32k_and_rejects_oversized(self) -> None:
        # 2,000 Chinese chars is ~1,500 tokens (previously 6,000 UTF-8 bytes -> falsely rejected).
        assert 1_200 <= estimate_tokens("汉" * 2_000) <= 1_800
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "收到"}}]},
            )

        prov = _local_provider(
            handler,
            options=LlmOptions(
                context_window=8_192,
                max_input_tokens=4_096,
                max_output_tokens=4_096,
                answer_max_tokens=1_024,
                review_max_tokens=2_048,
                run_output_tokens=8_192,
            ),
        )
        doc = prov.agent_complete(
            [{"role": "user", "content": "汉" * 2_000}], tools=[], max_tokens=1_024
        )
        assert len(seen) == 1
        assert doc["choices"][0]["message"]["content"] == "收到"

        with pytest.raises(LlmError) as raised:
            prov.agent_complete(
                [{"role": "user", "content": "汉" * 6_000}], tools=[], max_tokens=1_024
            )
        assert raised.value.category == "input_limit"
        prov.close()

    def test_compatible_wire_allows_thinking_mode_without_model_forbidden(self) -> None:
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": "<think>内部推演</think>最终结论"},
                        }
                    ]
                },
            )

        prov = _local_provider(handler, wire="compatible")
        doc = prov.agent_complete(
            [{"role": "user", "content": "分析一下"}],
            tools=[],
            thinking_mode=True,
            effort="low",
        )
        assert len(captured) == 1
        assert "thinking" not in captured[0]
        assert captured[0]["reasoning_effort"] == "low"
        assert OmlxLlmProvider._extract_content(doc) == "最终结论"
        prov.close()

    def test_strip_thinking_tags_variants_and_agent_model_response(self) -> None:
        assert strip_thinking_tags("普通回复") == "普通回复"
        assert strip_thinking_tags("<think>step 1</think>\n真正答案") == "真正答案"
        assert strip_thinking_tags("前缀推演</think>模板关闭后答案") == "模板关闭后答案"
        assert strip_thinking_tags("正文前段<think>未闭合思考") == "正文前段"
        assert strip_thinking_tags("<think>a</think>中<think>b</think>尾") == "中尾"

        resp = _response(
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": "<think>先查库</think>",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "search_library",
                                        "arguments": '{"query":"x"}',
                                    },
                                }
                            ],
                        },
                    }
                ]
            },
            "qwen3:8b",
        )
        assert len(resp.parts) == 1
        assert resp.parts[0].tool_name == "search_library"


class TestEvidenceFidelityFixes:
    def test_adjacent_window_enforces_backward_gap_limit(self) -> None:
        spans = [
            SpanRef("s0", 0, 5_000, "早期片段：无关背景故事。"),
            SpanRef("s1", 65_000, 70_000, "一分钟后的核心技术结论。"),
            SpanRef("s2", 71_000, 75_000, "紧接着的补充说明。"),
        ]
        # s0 -> s1 gap is 60s (> 5s): s0 must NOT be included in s1's backward window!
        assert _adjacent_window(spans, 1) == [1, 2]
        # Quote from 60s earlier span s0 while citing s1 must be dropped!
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "提到无关背景故事。",
                        "doc_id": "s1",
                        "quote": "无关背景故事",
                    }
                ]
            )
        )
        check = bind_evidence(parsed, spans, template=TEMPLATE_VIDEO)
        assert not check.bound
        assert check.dropped[0].reason == DROP_QUOTE_NOT_IN_SPAN

    def test_numbered_markdown_lists_and_inline_code_do_not_void_qa_answers(self) -> None:
        evidence = [
            "系统采用本地 SQLite 索引与混合检索架构，支持离线运行。",
            "缓存失效使用轻量级代数签名，避免无关写入触发重建。",
        ]
        answer = (
            "### 1. 核心机制\n"
            "1. 系统采用本地 SQLite 索引与 `vec_docs_v2` 混合架构 [来源1]。\n"
            "2. 缓存使用代数签名，配置如下：\n"
            "```python\n"
            "CACHE_LIMIT = 4096\n"
            "```\n"
            "2) 从而避免无关表写入触发重建 [来源2]。\n"
            "3、支持完整离线运行 [来源1]。"
        )
        assert answer_evidence_failures(answer, evidence) == ()

        # Genuine fabricated prose number STILL fails!
        bad_answer = "1. 系统将延迟降低了 95% [来源1]。"
        failures = answer_evidence_failures(bad_answer, evidence)
        assert failures and any("95%" in f for f in failures)

    def test_kuai_classifier_no_longer_false_cny_while_kuaiqian_stays_cny(self) -> None:
        # "12 块显卡" is a quantifier, NOT CNY currency!
        spans = [SpanRef("g1", None, None, "集群共部署了十二块显卡用于本地推理。")]
        parsed = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "集群部署了 12 块显卡用于本地推理。",
                        "doc_id": "g1",
                        "quote": "十二块显卡用于本地推理",
                    }
                ]
            )
        )
        assert bind_evidence(parsed, spans, template=TEMPLATE_ARTICLE).bound

        # Real currency "12 块钱" vs "12 美元" MUST still mismatch!
        money_spans = [SpanRef("m1", None, None, "单月订阅费用为 12 美元。")]
        bad_money = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "单月订阅费用为 12 块钱。",
                        "doc_id": "m1",
                        "quote": "订阅费用为 12 美元",
                    }
                ]
            )
        )
        check = bind_evidence(bad_money, money_spans, template=TEMPLATE_ARTICLE)
        assert not check.bound
        assert check.dropped[0].reason == DROP_NUMBER_MISMATCH

    def test_neutral_negation_words_do_not_false_trigger_negation_flip(self) -> None:
        cases = [
            (
                "系统针对不同场景提供扩展接口。",
                "系统按场景类型提供扩展接口。",
                "针对不同场景提供扩展接口",
            ),
            (
                "该方案不仅节省内存，还加快启动。",
                "该方案同时节省内存并加快启动。",
                "不仅节省内存，还加快启动",
            ),
            (
                "这项改动无疑提升了检索准确度。",
                "这项改动显著提升了检索准确度。",
                "无疑提升了检索准确度",
            ),
            ("本地模式无需联网即可检索。", "本地模式支持离线检索。", "无需联网即可检索"),
            ("团队不得不重写旧版索引器。", "团队最终重写了旧版索引器。", "不得不重写旧版索引器"),
        ]
        for idx, (src, pt, qt) in enumerate(cases):
            spans = [SpanRef(f"n{idx}", None, None, src)]
            parsed = parse_model_output(
                points_payload(points=[{"point": pt, "doc_id": f"n{idx}", "quote": qt}])
            )
            check = bind_evidence(parsed, spans, template=TEMPLATE_ARTICLE)
            assert check.bound, f"unexpected drop for {src!r}: {check.dropped}"

        # Hedged "未必" rephrased passes; stripped to affirmation still drops.
        wb_spans = [SpanRef("wb1", None, None, "新算法未必比旧版更快。")]
        ok_rephrase = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "新算法很难说比旧版更快。",
                        "doc_id": "wb1",
                        "quote": "未必比旧版更快",
                    }
                ]
            )
        )
        assert bind_evidence(ok_rephrase, wb_spans, template=TEMPLATE_ARTICLE).bound
        bad_drop = parse_model_output(
            points_payload(
                points=[{"point": "新算法比旧版更快。", "doc_id": "wb1", "quote": "未必比旧版更快"}]
            )
        )
        drop_check = bind_evidence(bad_drop, wb_spans, template=TEMPLATE_ARTICLE)
        assert not drop_check.bound
        assert drop_check.dropped[0].reason == DROP_HEDGED_NEGATION

        # Real negation flip still intercepted!
        real_neg = [SpanRef("rn1", None, None, "官方不建议在生产环境开启调试开关。")]
        flipped = parse_model_output(
            points_payload(
                points=[
                    {
                        "point": "官方建议在生产环境开启调试开关。",
                        "doc_id": "rn1",
                        "quote": "不建议在生产环境开启",
                    }
                ]
            )
        )
        flip_check = bind_evidence(flipped, real_neg, template=TEMPLATE_ARTICLE)
        assert not flip_check.bound
        assert flip_check.dropped[0].reason == DROP_NEGATION_FLIP


class TestPipelineFixes:
    def test_capture_id_desc_tiebreaker_picks_newest_capture(self, tmp_path: Path) -> None:
        seed = seed_article_resource(tmp_path)
        same_ts = seed.conn.execute(
            "SELECT captured_at FROM captures WHERE capture_id=?", (seed.capture_id,)
        ).fetchone()["captured_at"]
        # Create a strictly greater capture_id with the EXACT same captured_at timestamp.
        newer_cid = "99ZZZZZZZZZZZZZZZZZZZZZZZZ"
        newer_doc = "99DOCZZZZZZZZZZZZZZZZZZZZZ"
        newer_dir = seed.library_root / "objects" / seed.resource_id / "captures" / newer_cid
        newer_dir.mkdir(parents=True, exist_ok=True)
        seed.conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES (?, ?, 'https://example.com/a', ?, 'public', 'web', '1', 'full_text', 1, ?)",
            (
                newer_cid,
                seed.resource_id,
                same_ts,
                f"objects/{seed.resource_id}/captures/{newer_cid}",
            ),
        )
        seed.conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) VALUES (?, ?, 0, ?)",
            (newer_doc, newer_cid, "最新同时间戳版本独有内容。"),
        )
        seed.conn.commit()
        payload = points_payload(
            one_line="最新同时间戳版本。",
            points=[
                {
                    "point": "最新同时间戳版本独有内容。",
                    "doc_id": newer_doc,
                    "quote": "最新同时间戳版本独有内容",
                }
            ],
        )
        provider = FakeLlmProvider([payload])
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=provider,
            resource_id=seed.resource_id,
            semantic_review=False,
        )
        assert outcome.ok
        assert newer_cid in (outcome.summary_path or "")
        # 1-batch short article collapsed extract+integrate into a single call!
        assert len(provider.calls) == 1

    def test_parallel_prescreen_preserves_order_and_runs_concurrently(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from siftark.policy.local_decision_model import LocalDecisionModelOptions

        barrier = threading.Barrier(2, timeout=2.0)
        overlapped = threading.Event()

        class _ParallelFakeDecisionClient:
            def __init__(self, options, *, library_root, scenario) -> None:
                del options, library_root, scenario

            def noul(self, *, state: str, question_id: str, instructions: str):
                del question_id, instructions
                try:
                    barrier.wait()
                    overlapped.set()
                except threading.BrokenBarrierError:
                    pass
                if "跳过" in state:
                    return (0.05, 0.9, 1.0, True)
                return (0.9, 0.8, 1.0, False)

        monkeypatch.setattr("siftark.decision.LocalDecisionClient", _ParallelFakeDecisionClient)
        policy = replace(
            Policy.from_dict(DEFAULT_POLICY_DICT),
            local_decision_model=LocalDecisionModelOptions(enabled=True),
        )
        spans = [
            SpanRef("d0", None, None, "实质内容零"),
            SpanRef("d1", None, None, "口头客套跳过一"),
            SpanRef("d2", None, None, "实质内容二"),
            SpanRef("d3", None, None, "   "),
            SpanRef("d4", None, None, "口头客套跳过三"),
        ]
        kept, skipped = _prescreen_spans_with_local_decision(policy, tmp_path, spans)
        assert overlapped.is_set(), "prescreen calls should execute concurrently"
        assert skipped == 2
        assert [s.doc_id for s in kept] == ["d0", "d2", "d3"]
