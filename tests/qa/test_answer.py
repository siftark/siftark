"""P3-5 问答管道核心测试（全离线：tmp 库 + Fake LLM，零真实网络零真实模型）。

覆盖任务卡测试要求：检索-证据链（时间码/ord 区分、截断注明）、零命中
不联网（grep 断言模块零 httpx）、llm=None 证据包模式、回答生成与引用
校验、引用越界作废、矛盾并列 prompt 关键词、限额纪律。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from qa_support import (
    ART_CAPTURE,
    LONG_PARAGRAPH,
    RES_ART,
    RES_TS,
    ExplodingLlm,
    FakeLlm,
)

from siftark.jobs import new_ulid
from siftark.qa import (
    ASK_PROMPT_VERSION,
    ASK_SYSTEM_PROMPT,
    MAX_SPAN_CHARS,
    MAX_SPANS_PER_RESOURCE,
    EvidenceSpan,
    ask_library,
    ask_user_prompt,
    position_label,
)
from siftark.qa.answer import NO_HIT_ACTION
from siftark.search.embeddings import FakeEmbeddingProvider
from siftark.summarize.llm import LlmError

#: qa/answer.py 源码路径（零联网 grep 断言用）
ANSWER_SOURCE = Path(__file__).parents[2] / "src" / "siftark" / "qa" / "answer.py"


# ---------------------------------------------------------------------------
# 检索-证据链：文章 ord 定位 / 转写时间码定位 / 截断注明
# ---------------------------------------------------------------------------


def test_evidence_chain_article_and_transcript(corpus) -> None:
    """文章 + 转写双命中 → 证据结构正确（ord 与时间码区分定位）。"""
    llm = FakeLlm("苔原内容概览 [来源1] [来源2]。")
    outcome = ask_library(corpus.conn, "苔原", llm=llm)
    assert outcome.question == "苔原"
    assert outcome.error_category is None
    assert outcome.answer_md == "苔原内容概览 [来源1] [来源2]。"
    by_resource = {span.resource_id: span for span in outcome.evidence}
    assert RES_ART in by_resource and RES_TS in by_resource
    art, ts = by_resource[RES_ART], by_resource[RES_TS]
    # 文章 span：ord 定位、无时间码
    assert art.ord is not None and art.start_ms is None
    assert art.title == "极地苔原观测手册" and art.platform == "web"
    assert art.content_type == "article"
    assert art.doc_id in corpus.art_doc_ids
    # 转写 span：start_ms/end_ms 时间码定位
    assert ts.start_ms is not None and ts.end_ms is not None
    assert ts.platform == "bilibili" and ts.content_type == "video"
    assert ts.doc_id in corpus.ts_doc_ids
    # 检索单字段：channels 来自命中（无 embedder → keyword 单通道）
    assert all(span.channels for span in outcome.evidence)
    assert outcome.prompt_version == ASK_PROMPT_VERSION
    # R03-T08：QA 走统一出口，无 embedder 时 mode=keyword 引擎通道口径
    # （「苔原」两字词 → LIKE 回退；不再是 hybrid 的 keyword_only 注记）
    assert outcome.mode == "like"


def test_span_truncation_noted(corpus) -> None:
    """>800 字符的 span：截断到上限并注明（不注明就是冒充全文）。"""
    outcome = ask_library(corpus.conn, "观测日志", llm=None)
    long_spans = [s for s in outcome.evidence if s.doc_id == corpus.art_doc_ids[1]]
    assert long_spans, "长段应作为证据命中"
    text = long_spans[0].text
    assert len(text) <= MAX_SPAN_CHARS + 80  # 800 正文 + 截断注记余量
    assert "截断" in text
    assert "read_source_span" in text
    assert text.startswith("苔原观测日志：")
    assert len(LONG_PARAGRAPH) > MAX_SPAN_CHARS  # 语料前提自检


def test_position_label_formats() -> None:
    """位置标签：视频时间码区间 / 文章段落序 / 兜底 '-'。"""

    def span(**kwargs) -> EvidenceSpan:
        base: dict = dict(
            doc_id="d", resource_id="r", title=None, platform=None,
            content_type=None, start_ms=None, end_ms=None, ord=None,
            text="t", score=None, channels=(),
        )
        base.update(kwargs)
        return EvidenceSpan(**base)

    assert position_label(span(start_ms=12000, end_ms=41000)) == "00:12-00:41"
    assert position_label(span(start_ms=340000)) == "05:40"
    assert position_label(span(start_ms=3_720_500, end_ms=3_721_000)) == "1:02:00-1:02:01"
    assert position_label(span(ord=3)) == "段落 3"
    assert position_label(span()) == "-"


# ---------------------------------------------------------------------------
# 零命中：不联网（grep 断言）+ 文案
# ---------------------------------------------------------------------------


def test_zero_hits_offline_and_copy(corpus) -> None:
    """零命中：answer None + 证据空 + next_action 文案；llm 零调用。"""
    llm = FakeLlm("不该被调用")
    outcome = ask_library(corpus.conn, "紫麒麟凤凰不存在的词", llm=llm)
    assert outcome.answer_md is None
    assert outcome.evidence == ()
    assert outcome.error_category is None
    assert "本地库无命中" in outcome.next_action
    assert "不联网补答" in outcome.next_action
    assert outcome.next_action == NO_HIT_ACTION
    assert llm.calls == []  # 零命中短路，模型不被调用


def test_qa_module_has_no_network_imports() -> None:
    """§10.3 铁律的代码层体现：qa/answer.py 源码零 httpx/requests 引用。"""
    source = ANSWER_SOURCE.read_text(encoding="utf-8")
    assert "httpx" not in source
    assert "requests" not in source
    assert "urlopen" not in source


def test_metadata_only_hits_have_no_evidence(corpus) -> None:
    """仅元数据命中（标题命中不造 span，P3-2 语义沿用）：证据空 + 如实说明。"""
    outcome = ask_library(corpus.conn, "元数据登记专用样本", llm=None)
    assert outcome.answer_md is None
    assert outcome.evidence == ()
    assert "元数据" in outcome.next_action


# ---------------------------------------------------------------------------
# llm=None 证据包模式（D7）
# ---------------------------------------------------------------------------


def test_llm_none_returns_evidence_pack(corpus) -> None:
    """llm=None → 只返回证据包，answer_md None + D7 文案。"""
    outcome = ask_library(corpus.conn, "苔原", llm=None)
    assert outcome.answer_md is None
    assert len(outcome.evidence) >= 2
    assert "未配置 LLM" in outcome.next_action
    assert "read_source_span" in outcome.next_action
    assert outcome.prompt_version == ASK_PROMPT_VERSION


def test_embedder_passthrough_to_hybrid(corpus) -> None:
    """embedder 透传 search_hybrid：vec 表未建 → 透明降级 keyword_only
    （mode 注记），问答不炸、证据不丢。"""
    outcome = ask_library(
        corpus.conn, "苔原", embedder=FakeEmbeddingProvider(dim=8), llm=None
    )
    assert outcome.answer_md is None
    assert outcome.evidence  # 降级后 keyword 命中仍进证据包
    assert outcome.mode and outcome.mode.startswith("keyword_only(")


# ---------------------------------------------------------------------------
# 回答生成：prompt 契约 + 引用校验
# ---------------------------------------------------------------------------


def test_answer_generation_with_valid_citations(corpus) -> None:
    """Fake LLM 返回带 [来源1][来源2] 的回答 → answer 原样 + 单次调用。"""
    answer = "北极狐会换毛 [来源1]；采样用五点法 [来源2]。"
    llm = FakeLlm(answer)
    outcome = ask_library(corpus.conn, "苔原", llm=llm)
    assert outcome.answer_md == answer
    assert outcome.error_category is None
    assert len(llm.calls) == 1  # 单次调用（非多轮）
    system, user = llm.calls[0]
    assert system == ASK_SYSTEM_PROMPT
    # user：问题 + 编号证据全文（read_span 通道读取的 span 原文在内）
    assert "问题：苔原" in user
    assert "[来源1]" in user and "[来源2]" in user
    assert "北极狐在冬季换毛" in user
    assert "resource_id=" in user
    assert ask_user_prompt("苔原", outcome.evidence) == user


def test_prompt_requires_parallel_contradictions() -> None:
    """矛盾并列指令进 system prompt（任务卡：不合并成共识）。"""
    assert "矛盾" in ASK_SYSTEM_PROMPT
    assert "不合并成共识" in ASK_SYSTEM_PROMPT
    assert "证据不足" in ASK_SYSTEM_PROMPT
    assert "[来源N]" in ASK_SYSTEM_PROMPT


def test_citation_out_of_range_voids_answer(corpus) -> None:
    """引用越界（[来源99]）：answer 作废 + error 类别 + 证据包保留。"""
    llm = FakeLlm("编造的内容 [来源99]。")
    outcome = ask_library(corpus.conn, "苔原", llm=llm)
    assert outcome.answer_md is None
    assert outcome.error_category == "citation_out_of_range"
    assert len(outcome.evidence) >= 2  # 证据包仍返回
    assert "越界" in outcome.next_action


def test_citation_boundary_is_inclusive(corpus) -> None:
    """[来源N] 的 N == len(evidence) 是合法上限（1 基闭区间）。"""
    n = len(ask_library(corpus.conn, "苔原", llm=None).evidence)
    assert n >= 2
    llm = FakeLlm(f"边界引用 [来源{n}]。")
    outcome = ask_library(corpus.conn, "苔原", llm=llm)
    assert outcome.answer_md == f"边界引用 [来源{n}]。"
    assert outcome.error_category is None


def test_llm_error_degrades_to_evidence_pack(corpus) -> None:
    """LLM 调用失败（LlmError）→ 如实报类别，证据包不受影响。"""
    outcome = ask_library(corpus.conn, "苔原", llm=ExplodingLlm("timeout"))
    assert outcome.answer_md is None
    assert outcome.error_category == "timeout"
    assert len(outcome.evidence) >= 2
    assert "timeout" in outcome.next_action
    # LlmError 类别是封闭集（脱敏类别，不是上游原文）
    with pytest.raises(ValueError, match="unknown llm error category"):
        LlmError("not_a_category")


# ---------------------------------------------------------------------------
# 证据一致性校验（R02-T09：与摘要共用校验核心，问答侧无旁路）
# ---------------------------------------------------------------------------


def test_number_not_in_evidence_voids_answer(corpus) -> None:
    """数字翻转/编造数字：引用标记在界内也不通过（不因引文存在而放行）。"""
    llm = FakeLlm("驯鹿迁徙北移了 300 公里 [来源1]。")
    outcome = ask_library(corpus.conn, "驯鹿", llm=llm)
    assert outcome.answer_md is None
    assert outcome.error_category == "evidence_inconsistent"
    assert len(outcome.evidence) >= 1  # 证据包仍返回
    assert "不一致" in outcome.next_action


def test_number_in_evidence_passes(corpus) -> None:
    """证据里的数字如实转述（两百公里 ↔ 200 公里互认）→ 正常返回。"""
    llm = FakeLlm("迁徙路线整体北移约 200 公里 [来源1]。")
    outcome = ask_library(corpus.conn, "驯鹿", llm=llm)
    assert outcome.answer_md is not None
    assert outcome.error_category is None


def test_cjk_count_words_in_answer_not_flagged(corpus) -> None:
    """回答里的汉字计数词（两个/三方面）不触发拦截——qa 口径只查阿拉伯
    数字（与摘要的已知口径差，documented boundary）。"""
    llm = FakeLlm("两个来源都提到苔原生态 [来源1] [来源2]。")
    outcome = ask_library(corpus.conn, "苔原", llm=llm)
    assert outcome.answer_md is not None


def test_quote_block_not_in_evidence_voids_answer(corpus) -> None:
    """回答里的引文块必须能在证据中找到（旧路径不查=旁路，R02-T09 收口）。"""
    llm = FakeLlm("原话是：\n> 这句话在任何证据文本里都不存在 [来源1]。")
    outcome = ask_library(corpus.conn, "苔原", llm=llm)
    assert outcome.answer_md is None
    assert outcome.error_category == "evidence_inconsistent"


def test_quote_block_in_evidence_passes(corpus) -> None:
    llm = FakeLlm("原文指出：\n> 北极狐在冬季换毛，以适应苔原的严寒气候 [来源1]。")
    outcome = ask_library(corpus.conn, "苔原", llm=llm)
    assert outcome.answer_md is not None


def test_position_metadata_echo_not_flagged(corpus) -> None:
    """定位元数据回显（钟点/段落序/来源标记）不是内容数字——不误杀。"""
    llm = FakeLlm("在 00:12 处提到换毛（段落 1，见第 2 段）[来源1]。")
    outcome = ask_library(corpus.conn, "换毛", llm=llm)
    assert outcome.answer_md is not None


def test_shared_validator_source_no_bypass(corpus) -> None:
    """代码层钉住：qa.answer 与 summarize.evidence 共用同一校验函数
    （import 自 evidence——不是本地复刻，无旁路）。"""
    source = ANSWER_SOURCE.read_text(encoding="utf-8")
    assert "from siftark.summarize.evidence import answer_evidence_failures" in source
    assert "answer_evidence_failures(" in source


# ---------------------------------------------------------------------------
# 限额纪律：每资源 ≤2、总量 limit_spans
# ---------------------------------------------------------------------------


def test_per_resource_and_total_limits(corpus) -> None:
    """每资源证据 ≤2 段（该资源命中再多也裁）；limit_spans 截总量。"""
    # 给 ART 再加两段含「苔原」的段落（该资源共 4 段可命中）
    for text in ("苔原加测段落一。", "苔原加测段落二。"):
        corpus.conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text) "
            "VALUES (?, ?, 9, ?)",
            (new_ulid(), ART_CAPTURE, text),
        )
    corpus.conn.commit()
    outcome = ask_library(corpus.conn, "苔原", llm=None, limit_spans=8)
    art_spans = [s for s in outcome.evidence if s.resource_id == RES_ART]
    assert len(art_spans) == MAX_SPANS_PER_RESOURCE  # 每资源 ≤2（检索是 ≤3）

    tight = ask_library(corpus.conn, "苔原", llm=None, limit_spans=1)
    assert len(tight.evidence) == 1


def test_evidence_keeps_distinct_sources(corpus) -> None:
    """矛盾并列的结构前提：不同资源的证据各带自己的定位元数据，不丢来源。"""
    outcome = ask_library(corpus.conn, "苔原", llm=None)
    resources = {span.resource_id for span in outcome.evidence}
    assert len(resources) >= 2  # 多来源并列保留
    assert all(position_label(span) != "-" for span in outcome.evidence)
