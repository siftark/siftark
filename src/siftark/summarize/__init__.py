"""摘要管道（P2-S1 → R02-T09）：忠实摘要 + 证据绑定 + 程序化引文校验。

- llm：``LlmProvider`` Protocol（最小抽象）+ ``OmlxLlmProvider`` 本地实现
  （local_model 白名单闸门、key 脱敏、探测式选模；本地 LLM 不挂
  require_permission——云 Provider 必须挂，见 Protocol docstring）；
- prompts：结构化提取模板 v5（文章/视频分模板；模型输出
  ``[{point, doc_id, quote}]``、不自写时间码；``PROMPT_VERSION`` 常量，
  入库与缓存键成分）；
- citations：程序化引文校验（时间码 ``[[mm:ss]]`` + 引文块 ``> …`` 映射回
  documents span；数字一致性抽查）——Q05 的执行层落地，不依赖模型自评；
  R02-T09 起作为证据绑定之后的第二层防御保留；
- evidence：证据绑定（R02-T09 核心）——doc_id 属当前 capture、引文落在
  所指 span 邻接窗口、数字/单位/日期/金额全量比对、否定翻转检测、模型
  自写时间码拦截、保守失败删点、文章段落定位/视频程序生成时间码渲染、
  人工核对样本、qa 共用校验核心；
- pipeline：``summarize_resource`` 编排（两段结构化链、缓存
  verification_failed 语义、作废即不落正式文件、重跑不覆盖、
  manifest/catalog 登记带证据绑定注记）。
"""

from siftark.summarize.artifacts import KIND_SUMMARY, SummarizeOutcome
from siftark.summarize.citations import (
    NUMBER_WARNING_THRESHOLD,
    QUOTE_SIMILARITY_THRESHOLD,
    TIMECODE_TOLERANCE_MS,
    CitationCheck,
    SpanRef,
    check_citations,
    extract_quote_blocks,
    extract_timecodes,
)
from siftark.summarize.evidence import (
    DROP_REASONS,
    DROP_SEMANTIC_REVIEW,
    EVIDENCE_BOUND_PROMPT_VERSION,
    SEMANTIC_REVIEW_PROMPT_VERSION,
    SYSTEM_SEMANTIC_REVIEW,
    EvidenceCheck,
    ReviewItem,
    SemanticReviewFootprint,
    SemanticReviewResult,
    SemanticVerdict,
    is_evidence_bound,
    render_review_sample,
    run_semantic_review,
    semantic_review_keys,
    window_text,
)
from siftark.summarize.llm import (
    LLM_ERROR_CATEGORIES,
    DeepSeekLlmProvider,
    LlmCaps,
    LlmError,
    LlmProvider,
    OmlxLlmProvider,
    default_llm_provider,
)
from siftark.summarize.pipeline import (
    SUMMARY_CACHE_SCHEMA_VERSION,
    SUMMARY_INPUT_CHAR_BUDGET,
    summarize_resource,
)
from siftark.summarize.prompts import (
    ARTICLE_EXTRACT_SYSTEM,
    INTEGRATE_SYSTEM,
    PROMPT_VERSION,
    TEMPLATE_ARTICLE,
    TEMPLATE_VIDEO,
    VIDEO_EXTRACT_SYSTEM,
    integrate_prompt,
    segment_extract_prompt,
)

__all__ = [
    "ARTICLE_EXTRACT_SYSTEM",
    "CitationCheck",
    "DROP_REASONS",
    "DROP_SEMANTIC_REVIEW",
    "EVIDENCE_BOUND_PROMPT_VERSION",
    "ReviewItem",
    "SEMANTIC_REVIEW_PROMPT_VERSION",
    "SYSTEM_SEMANTIC_REVIEW",
    "SemanticReviewFootprint",
    "SemanticReviewResult",
    "SemanticVerdict",
    "EvidenceCheck",
    "INTEGRATE_SYSTEM",
    "KIND_SUMMARY",
    "LLM_ERROR_CATEGORIES",
    "LlmCaps",
    "LlmError",
    "LlmProvider",
    "DeepSeekLlmProvider",
    "NUMBER_WARNING_THRESHOLD",
    "OmlxLlmProvider",
    "PROMPT_VERSION",
    "QUOTE_SIMILARITY_THRESHOLD",
    "SUMMARY_CACHE_SCHEMA_VERSION",
    "SUMMARY_INPUT_CHAR_BUDGET",
    "SummarizeOutcome",
    "TEMPLATE_ARTICLE",
    "TEMPLATE_VIDEO",
    "TIMECODE_TOLERANCE_MS",
    "VIDEO_EXTRACT_SYSTEM",
    "SpanRef",
    "check_citations",
    "default_llm_provider",
    "extract_quote_blocks",
    "extract_timecodes",
    "integrate_prompt",
    "is_evidence_bound",
    "render_review_sample",
    "run_semantic_review",
    "segment_extract_prompt",
    "semantic_review_keys",
    "summarize_resource",
    "window_text",
]
