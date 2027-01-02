"""摘要证据绑定（R02-T09）：结构化要点 → doc_id 绑定 → 程序化校验与渲染。

管道分工（契约 §2.5）：

- **模型**只输出结构化要点 ``{"one_line": …, "points": [{point, doc_id,
  quote}]}``——选哪个 span 支撑哪个要点是语义判断，归模型；定位（时间码
  /段落号）**不由模型自写**，由本模块从 span 元数据生成（模型输出的任何
  ``[[mm:ss]]`` 都会导致该要点被删除）；
- **程序**（本模块，确定性、不依赖模型自评）逐要点校验：

  1. ``doc_id`` 必须属于当前 capture 的 span 集合（不存在 / 错 capture
     一律拦截——绑定集合由调用方传入，天然不含其他 capture 的 doc）；
  2. ``quote`` 必须落在所指 span 或其**邻接窗口**内（视频=时间邻接
     ≤:data:`NEIGHBOR_MAX_GAP_MS`；文章=相邻 span）——字幕 cue 是秒级
     短句，忠实引文横跨相邻 cue 属常态；但 R01 反例的「时间码配 60 秒
     外引文」错位不邻接，被拦；
  3. 要点里的**全部**数字/单位/日期/金额与所指窗口做全量比对（不再是
     抽样警示）：单一错误数字即拦（``0.5%``→``99.9%`` 翻转、万↔亿、
     丢百分号、货币错配、日期日月对调均拦）；
  4. **否定翻转**检测：要点与引文所在句子的否定极性必须一致（span 有
     否定词而要点肯定、或反之 → 拦——「不建议」被摘成「建议」、摘引
     时丢掉「不」字两类手法都拦）；
  5. 模型在要点/引文里自写 ``[[mm:ss]]`` 时间码 → 拦（定位只能由程序
     生成，模型写的一律视为编造）。

- **保守失败**：校验不过的要点删除并记录（:class:`DroppedPoint`），
  不因「引文存在」通过；全部要点被删 / 输出不可解析 → 整篇作废（调用
  方 pipeline 决定）。一句话摘要是 capture 级陈述，数字对全部 span 并集
  校验，未过只省略自身、不牵连要点。
- **两层分离**（P11）：叙述层（point）纠专有名词，引文层（quote）逐字
  保真——纠名不改变逐字引文；本模块只校验引文与原文一致，不要求叙述
  用词与原文一致。
- **R03-T10 确定性补强**（复核层之前先挡明显形态）：

  6. **大写汉字数字**（壹贰叁…玖、拾佰仟量级）纳入汉字数字折算——
     「壹佰」↔「100」互认，「壹佰」↔「叁佰」翻转拦截；
  7. **「百分之X」短语**（阿拉伯/汉字/大写汉字）折算为 pct 标记——
     「百分之三」↔「3%」互认放行（T10prep 实证的误拒形态修复）；
  8. **委婉否定词表**（很难说/未必/不见得）：引文所在句含委婉否定而
     要点既无委婉否定也无直白否定 → 拦（「很难说取得了成功」被摘成
     「取得了成功」）；
  9. **比较方向配对（保守版）**：封闭比较词表（优于/劣于/领先/落后）
     ——**仅当要点与引文出现相同比较词、且两侧主体词恰好精确互换**
     时拦（「青松优于白鹭」被摘成「白鹭优于青松」）；改写措辞（比…
     更好）不含同表比较词时不拦（语义改写交复核层）。
- **受控语义复核（R03-T10，同一 provider）**：:func:`run_semantic_review`
  对**通过确定性校验的要点**做一次「要点↔引文窗口」忠实性判定（结构化
  输出 faithful yes/no + 短理由）。绝不引入第二模型/Pro/本地兜底（铁律）；
  provider 失败/未授权 → 跳过并如实标注（``status=skipped``，要点保留
  确定性结论，不冒充已复核）。主体交换/条件遗漏/因果倒置/推荐对象/
  引用归属/跨段作用域拼接六类语义风险由该层覆盖——**其判定质量取决于
  同一模型的语义能力，评价集结论是「正确复核器假设下」的管道证明**，
  不宣称 100% 语义正确（契约 §5）。
- **文章模板**：无时间码不编造定位——渲染用段落（ord）定位，绝不输出
  ``[[mm:ss]]``（P11 句切分的安全网不冒充逐句时间码）；视频模板的时间码
  由程序从 ``start_ms`` 生成。

**能力边界（如实声明：确定性校验不证明所有自然语言推断）**：

- 数字比对覆盖：阿拉伯数字（千分位、小数、前导/尾零归一）、``%`` 与
  「百分之X」短语、万/亿/万亿/千量级折叠、常见货币（$/美元、¥/￥/元/
  人民币、€/欧元）、``年-月-日``/``年 月 日``/``月 日`` 日期整体比对、
  常用汉字数字（零〇一…九两、**壹贰叁…玖拾佰仟大写**、十/百/千量级、
  万/亿分组、"点"小数；「三个」↔「3 个」互认）。**不覆盖**：分数
  （二分之一）、概数（几十、上百）、异写货币（萬/圓）、日期书写顺序
  重排（如 ``21/5/2026`` 对 ``2026-05-21`` 会被保守拦截）；量词「块」
  仍按人民币计（「12 块显卡」的块会折算为 CNY 标记——已知误杀源，
  沿用既有口径，写金额时避免该量词）；大写金额数字紧跟「元」折算
  CNY 标记（「壹佰万元」↔「100 万元」互认——窄口径只认大写形态，
  小写「N 元」不加标记，防「三元表达式」类普通词误杀）；
- 否定比对基于封闭否定词表 + 排除词表（未来/无论/不错/不断等不作否定
  计）与**封闭委婉否定词表（很难说/未必/不见得）**，作用域=引文所在
  句子（命中不到时退化为整窗）。**同句混合正反表述**（"没有下降而是
  上升"配任一单向要点）会被保守拦截（宁可错杀，铁律 6 的镜像：不把
  存疑包装成通过）；委婉否定表之外的弱化措辞（"难以""似乎"）不在
  覆盖内；
- 比较方向配对只识别封闭词表 + 主体精确互换的形态；主体部分改写、
  间接比较句（"比…更好"）不触发——交给语义复核层；
- 本模块只证明「要点携带的每一个可程序比对的事实标记都与所指 span 一致
  且引文逐字存在」，**不证明**要点的自然语言推断整体忠实（因果归因、
  语气强弱、跨段综合概括、专有名词纠错是否纠对——都不在校验范围）；
  这些由语义复核层（受控、非证明）、人工核对样本（:func:`render_review_sample`）
  与摘要内的覆盖程度声明兜底；
- 比对方向是单向包含（要点 ⊆ 证据）：一侧多出的数字/否定（概括性省略）
  不触发拦截。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from siftark.policy import PermissionDenied
from siftark.summarize.citations import (
    _ELLIPSIS_RE,
    _TIMECODE_RE,
    SpanRef,
    _normalize,
    _single_quote_maps,
    format_citation_timecode,
)
from siftark.summarize.llm import LlmError

if TYPE_CHECKING:  # 仅类型标注（运行时不导入，Protocol 结构注解用）
    from siftark.summarize.llm import LlmProvider

__all__ = [
    "DROP_COMPARISON_FLIP",
    "DROP_DOC_NOT_IN_CAPTURE",
    "DROP_HEDGED_NEGATION",
    "DROP_MISSING_FIELD",
    "DROP_MODEL_TIMECODE",
    "DROP_NEGATION_FLIP",
    "DROP_NUMBER_MISMATCH",
    "DROP_ONE_LINE_NUMBERS",
    "DROP_QUOTE_NOT_IN_SPAN",
    "DROP_REASONS",
    "DROP_SEMANTIC_REVIEW",
    "EVIDENCE_BOUND_PROMPT_VERSION",
    "NEIGHBOR_MAX_EXPAND",
    "NEIGHBOR_MAX_GAP_MS",
    "SEMANTIC_REVIEW_PROMPT_VERSION",
    "SYSTEM_SEMANTIC_REVIEW",
    "TEMPLATE_ARTICLE",
    "TEMPLATE_VIDEO",
    "BoundPoint",
    "DroppedPoint",
    "EvidenceCheck",
    "ModelPoint",
    "ParsedOutput",
    "ReviewItem",
    "SemanticReviewFootprint",
    "SemanticReviewResult",
    "SemanticVerdict",
    "answer_evidence_failures",
    "bind_evidence",
    "is_evidence_bound",
    "iter_inline_code_spans",
    "parse_model_output",
    "render_review_sample",
    "render_summary",
    "run_semantic_review",
    "semantic_review_keys",
    "semantic_review_prompt",
    "window_text",
]

#: 视频/文章模板标识（pipeline 按 span 数据选择：有时间码 → video）
TEMPLATE_VIDEO = "video"
TEMPLATE_ARTICLE = "article"

#: 邻接窗口的时间间隔上限（毫秒）：视频 span 与相邻 span 的空隙不超过
#: 该值才算「邻接」（字幕 cue 间空隙为 0 或百毫秒级；R01 反例的 55 秒
#: 空隙不邻接 → 引文错位被拦）。
NEIGHBOR_MAX_GAP_MS = 5_000

#: 邻接窗口最多向两侧各扩的 span 数（限制比对成本；跨更多 span 的引文
#: 应拆分引用或由模型归并到更长的 span——P11 重切后的段即此形态）
NEIGHBOR_MAX_EXPAND = 1

# --- 删除原因（封闭集合；测试与人工核对样本按码消费） ---------------------

DROP_DOC_NOT_IN_CAPTURE = "doc_id_not_in_capture"
DROP_QUOTE_NOT_IN_SPAN = "quote_not_in_span"
DROP_NUMBER_MISMATCH = "number_mismatch"
DROP_NEGATION_FLIP = "negation_flip"
DROP_MODEL_TIMECODE = "model_wrote_timecode"
DROP_MISSING_FIELD = "missing_field"
DROP_ONE_LINE_NUMBERS = "one_line_number_mismatch"
# --- R03-T10 新增（封闭集合扩展；测试与人工核对样本按码消费） ---
DROP_HEDGED_NEGATION = "hedged_negation_removed"  # 委婉否定被抹成肯定
DROP_COMPARISON_FLIP = "comparison_direction_flip"  # 相同比较词 + 主体精确互换
DROP_SEMANTIC_REVIEW = "semantic_review_unfaithful"  # 同一 provider 复核判不忠实

DROP_REASONS = frozenset(
    {
        DROP_DOC_NOT_IN_CAPTURE,
        DROP_QUOTE_NOT_IN_SPAN,
        DROP_NUMBER_MISMATCH,
        DROP_NEGATION_FLIP,
        DROP_MODEL_TIMECODE,
        DROP_MISSING_FIELD,
        DROP_ONE_LINE_NUMBERS,
        DROP_HEDGED_NEGATION,
        DROP_COMPARISON_FLIP,
        DROP_SEMANTIC_REVIEW,
    }
)

#: 证据绑定生效的 prompt 版本下限（v5 起产物才可标「新校验通过」；v4 及
#: 更早的旧摘要只保留「当时通过旧校验」的原信息，未经重验不得升级标记）
EVIDENCE_BOUND_PROMPT_VERSION = 5


# ---------------------------------------------------------------------------
# 数据类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelPoint:
    """模型输出的一条要点（语义层字段，尚未校验）。"""

    point: str
    doc_id: str
    quote: str


@dataclass(frozen=True)
class ParsedOutput:
    """模型结构化输出的解析结果（one_line 可缺省）。"""

    one_line: str | None
    points: tuple[ModelPoint, ...]


@dataclass(frozen=True)
class BoundPoint:
    """通过全部证据校验的要点：绑定 + 程序生成的定位元数据。"""

    point: str
    doc_id: str
    quote: str
    start_ms: int | None
    end_ms: int | None
    ord: int | None


@dataclass(frozen=True)
class DroppedPoint:
    """被保守删除的要点：封闭原因码 + 人读明细（脱敏，无凭证类内容）。"""

    reason: str
    detail: str
    point_head: str
    doc_id: str | None


# ---------------------------------------------------------------------------
# 受控语义复核（R03-T10）：同一 provider 的一次「要点↔引文」忠实性判定
# ---------------------------------------------------------------------------

#: 复核提示词版本（复核判定语义变更时递增；缓存条目携带，不匹配即弃用
#: 存量复核结论——不参与生成缓存键，避免复核词改动牵动全部摘要重生成）
SEMANTIC_REVIEW_PROMPT_VERSION = 1

#: 复核 system 提示（受控：只判给定材料，不引入外部知识；结构化输出）
SYSTEM_SEMANTIC_REVIEW = (
    "你是摘要忠实性复核器。对每个编号条目，判定「要点」是否被「证据」"
    "文本支持且不与之矛盾：比较方向、动作主体、条件前提、因果关系、"
    "推荐对象、观点归属、适用范围任一被反转、交换、遗漏或拼接，或要点"
    "断言了证据中没有的结论，都判 no。措辞改写、语序调整、同义替换但"
    "语义一致的判 yes。只依据给出的证据文本判定，不引入外部知识，"
    "不猜测证据未提及的内容。"
    '只输出 JSON（可带 ```json 围栏）：{"items":[{"key":"条目编号",'
    '"faithful":"yes 或 no","reason":"不超过 30 字的判定依据"}]}'
)

#: 复核 user 提示里的条目标记行（``==== 条目 <key> ====``）；键解析
#: （:func:`semantic_review_keys`）与假 provider 的脚本化应答共用此形态
_REVIEW_ITEM_LINE_RE = re.compile(r"^==== 条目 (?P<key>\S+) ====$", re.MULTILINE)


@dataclass(frozen=True)
class ReviewItem:
    """一条待复核项：claim（要点/一句话速览）+ evidence（引文窗口/要点集）。

    ``key`` 在同一次复核调用内唯一（管道用 ``p0/p1/…`` 与 ``one_line``）；
    ``scope`` 记判定范围（契约 §5 semantic_review.scope 的取值来源）。
    """

    key: str
    claim: str
    evidence: str
    scope: str


@dataclass(frozen=True)
class SemanticVerdict:
    """单条复核判定：faithful + 短理由（模型原样，截断到 60 字）。"""

    faithful: bool
    reason: str


@dataclass(frozen=True)
class SemanticReviewResult:
    """一次复核调用的结论（全部如实，不把跳过/不可解析包装成通过）。

    - ``status="ok"``：全部条目都有判定（verdicts 覆盖每个 item.key）；
    - ``status="skipped"``：未发起或未完成调用（无待复核条目 / provider
      失败 / cloud_processing 未授权）——零计费调用消耗（装饰器在 HTTP
      前拦截），要点保留确定性结论；
    - ``status="unparsed"``：调用完成但输出不可解析/条目不完整——verdicts
      只含已解析部分，消费方按「待复核」处理（不据此删点也不标已复核）；
    - ``model``：provider 自报模型 ID（未解析到时 None，不猜）。
    """

    status: str  # "ok" | "skipped" | "unparsed"
    model: str | None
    verdicts: dict[str, SemanticVerdict]
    note: str  # 跳过/不可解析的脱敏原因（短串，不含正文与凭证）


@dataclass(frozen=True)
class SemanticReviewFootprint:
    """EvidenceCheck 携带的复核足迹（渲染与展示层消费，明细看缓存条目）。"""

    status: str  # 同 SemanticReviewResult.status
    model: str | None
    reviewed: int  # 实际得到判定的条目数（ok 时 = len(verdicts)）
    flagged: int  # 判为不忠实的条目数（这些要点已被保守删除）
    note: str = ""


def semantic_review_prompt(items: Sequence[ReviewItem]) -> str:
    """复核 user 提示（纯函数：只嵌入调用方给定的条目文本）。"""
    blocks = []
    for it in items:
        blocks.append(f"==== 条目 {it.key} ====")
        blocks.append(f"要点：{it.claim}")
        blocks.append(f"证据：{it.evidence}")
    return "\n".join(blocks)


def semantic_review_keys(user_prompt: str) -> tuple[str, ...]:
    """从复核 user 提示解析条目键（与 :func:`semantic_review_prompt` 对称；
    假 provider 的脚本化应答据此构造——测试基建与提示词形态锁步）。"""
    return tuple(m.group("key") for m in _REVIEW_ITEM_LINE_RE.finditer(user_prompt))


def _parse_review_output(raw: str) -> dict[str, SemanticVerdict] | None:
    """解析复核输出 → {key: verdict}；不可解析/条目非法 → None。"""
    if not raw or not raw.strip():
        return None
    body = raw.strip()
    if body.startswith("```"):
        body = _FENCE_RE.sub("", body).strip()
    if not body.startswith("{"):
        start, end = body.find("{"), body.rfind("}")
        if start < 0 or end <= start:
            return None
        body = body[start : end + 1]
    try:
        doc = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return None
    items = doc.get("items") if isinstance(doc, dict) else None
    if not isinstance(items, list) or not items:
        return None
    verdicts: dict[str, SemanticVerdict] = {}
    for entry in items:
        if not isinstance(entry, dict):
            return None
        key, faithful, reason = entry.get("key"), entry.get("faithful"), entry.get("reason")
        if not isinstance(key, str) or not key.strip():
            return None
        if faithful not in ("yes", "no"):
            return None
        reason = reason if isinstance(reason, str) else ""
        verdicts[key] = SemanticVerdict(faithful=(faithful == "yes"), reason=reason[:60])
    return verdicts


def run_semantic_review(
    provider: LlmProvider,
    items: Sequence[ReviewItem],
    *,
    timeout_s: float = 600,
) -> SemanticReviewResult:
    """受控语义复核：同一 provider、单次调用、结构化判定（契约 §5/§8）。

    纪律（铁律 1/6 + 任务卡 R03-T10）：

    - **同一 provider**：复核就是生成用的那个 provider（通常为云端 Flash），
      绝不引入第二模型/Pro/本地兜底——调用方传入，本函数不构造；
    - **计费调用 ≤1**：全部条目并入一次 ``complete``（§8「含语义复核」
      预算的复核份额）；计费计数归调用方（pipeline 计入 cost_calls）；
    - **未授权/失败如实跳过**：``PermissionDenied``（cloud_processing 未
      授权，装饰器在发 HTTP 前拦截 → 零云调用）与 ``LlmError``（脱敏
      类别）都转 ``status="skipped"``——复核是增强层，不因它失败作废
      已过确定性校验的摘要，也绝不把跳过冒充成已复核；
    - **不可解析如实标注**：输出解析失败/条目缺失 → ``status="unparsed"``
      （待复核），消费方不据此删点、不标已复核。
    """
    keys = [it.key for it in items]
    if not keys or len(set(keys)) != len(keys):
        return SemanticReviewResult(
            status="skipped", model=None, verdicts={}, note="无待复核条目或键重复"
        )
    try:
        raw = provider.complete(
            SYSTEM_SEMANTIC_REVIEW, semantic_review_prompt(items), timeout_s=timeout_s
        )
    except PermissionDenied as exc:
        return SemanticReviewResult(
            status="skipped",
            model=None,
            verdicts={},
            note=f"cloud_processing 未授权（{type(exc).__name__}）",
        )
    except LlmError as exc:
        return SemanticReviewResult(
            status="skipped", model=None, verdicts={}, note=f"provider 失败（{exc.category}）"
        )
    model_id = provider.caps().model_id
    verdicts = _parse_review_output(raw)
    if verdicts is None or set(verdicts) != set(keys):
        return SemanticReviewResult(
            status="unparsed",
            model=model_id,
            verdicts=verdicts or {},
            note="复核输出不可解析或条目不完整",
        )
    return SemanticReviewResult(
        status="ok", model=model_id, verdicts=verdicts, note=""
    )


@dataclass(frozen=True)
class EvidenceCheck:
    """一次绑定的完整结论（全部如实：存活、删除、模板、span 总数）。

    R03-T10 起附两个可选注记（缺省 None = 未启用，旧调用方不受影响）：

    - ``semantic_review``：受控语义复核的足迹（状态/模型/复核数/标记数）；
      None=本管道未启用复核；``status="skipped"``=尝试过但跳过（未授权/
      provider 失败），要点保留确定性结论、不冒充已复核；
    - ``input_coverage``：``(blocks_used, total_blocks, chars)``——摘要
      实际读取的输入块范围（契约 §5 input_coverage；超预算分层时
      blocks_used < total_blocks）。
    """

    template: str
    one_line: str | None
    bound: tuple[BoundPoint, ...]
    dropped: tuple[DroppedPoint, ...]
    spans_total: int
    semantic_review: SemanticReviewFootprint | None = None
    input_coverage: tuple[int, int, int] | None = None


# ---------------------------------------------------------------------------
# 解析层
# ---------------------------------------------------------------------------

#: ```json 围栏剥离（首行围栏头 / 末行围栏尾）
_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def parse_model_output(text: str) -> ParsedOutput | None:
    """解析模型结构化输出 → :class:`ParsedOutput`；不可解析 → None。

    保守口径：顶层非对象 / points 非列表 / 条目非对象 / 字段类型不对，
    一律整体不可解析（调用方作废整篇）——不静默跳过可疑条目，防止
    「解析层宽容 → 绑定层缺证据」的旁路。字段值缺失或为空串不在此拦
    （bind 阶段按 missing_field 逐点删除并记录）。
    """
    if not text or not text.strip():
        return None
    body = text.strip()
    if body.startswith("```"):
        body = _FENCE_RE.sub("", body).strip()
    if not body.startswith("{"):
        # 模型偶发在 JSON 前后缀说明文字：截取首个 { 到末个 } 之间再试
        start, end = body.find("{"), body.rfind("}")
        if start < 0 or end <= start:
            return None
        body = body[start : end + 1]
    try:
        doc = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("points", []), list):
        return None
    points: list[ModelPoint] = []
    for entry in doc["points"]:
        if not isinstance(entry, dict):
            return None
        point, doc_id, quote = entry.get("point"), entry.get("doc_id"), entry.get("quote")
        if not all(isinstance(v, str) for v in (point, doc_id, quote)):
            return None
        points.append(ModelPoint(point=point, doc_id=doc_id, quote=quote))
    one_line = doc.get("one_line")
    if one_line is not None and not isinstance(one_line, str):
        return None
    return ParsedOutput(one_line=one_line or None, points=tuple(points))


# ---------------------------------------------------------------------------
# 数字 / 单位 / 日期 / 金额比对（qa 共用核心）
# ---------------------------------------------------------------------------

#: 数字 token（千分位 / 小数），后随可选间隔的量级（万亿/亿/万/千）与
#: 百分号，前缀或后缀可选货币
_FIGURE_RE = re.compile(
    r"(?P<cur1>[$€¥￥])?\s*"
    r"(?P<num>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)"
    r"\s*(?P<mult>万亿|亿|万|千)?\s*(?P<pct>%|％)?"
    r"\s*(?P<cur2>美元|人民币|欧元|美分|块钱|块人民币|元)?"
)

#: 日期三形态（整体比对，防止日/月数字对调在纯数字比对下漏过）
_DATE_FULL_RE = re.compile(r"\d{4}\s*[年./-]\s*\d{1,2}\s*[月./-]\s*\d{1,2}\s*日?")
_DATE_YM_RE = re.compile(r"\d{4}\s*[年./-]\s*\d{1,2}\s*月")
_DATE_MD_RE = re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*日?")

#: 汉字数字 run（连续数字字 + 十/百/千/万/亿量级 + "点"小数；R03-T10 起
#: 含大写金额数字 壹贰叁肆伍陆柒捌玖/拾佰仟——「壹佰」↔「100」互认）
_CJK_RUN_RE = re.compile(r"[零〇一二三四五六七八九两十百千万亿点壹贰叁肆伍陆柒捌玖拾佰仟]+")
_CJK_DIGITS = "零〇一二三四五六七八九两壹贰叁肆伍陆柒捌玖"
_CJK_DIGIT_MAP = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
                  "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
                  "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5,
                  "陆": 6, "柒": 7, "捌": 8, "玖": 9}
_CJK_MAG_MAP = {"十": 10, "百": 100, "千": 1_000, "拾": 10, "佰": 100, "仟": 1_000}
#: 大写金额数字字集（紧跟「元」时折算 CNY 标记的窄口径判据——大写
#: 形态几乎只在金额语境，小写「N元」不加标记防「三元表达式」类误杀）
_CJK_UPPER_DIGITS = "壹贰叁肆伍陆柒捌玖拾佰仟"

#: 「百分之X」短语（X = 阿拉伯/常用/大写汉字数字）→ (X, "pct")——
#: 「百分之三」↔「3%」互认（T10prep 实证误拒形态的修复）；匹配段整体
#: 掩蔽，防止 X 里的数字再落一次普通比对
_PCT_PHRASE_RE = re.compile(
    r"百分之(\d+(?:\.\d+)?|[零〇一二三四五六七八九两十百千万亿点壹贰叁肆伍陆柒捌玖拾佰仟]+)"
)

#: 货币符号/词 → 统一码（美分按 USD 计，粒度差异由数值承担；
#: 仅「块钱/块人民币」按 CNY 计，避免把量词「12 块显卡」误标成货币）
_CURRENCY_MAP = {
    "$": "USD",
    "€": "EUR",
    "¥": "CNY",
    "￥": "CNY",
    "美元": "USD",
    "人民币": "CNY",
    "欧元": "EUR",
    "美分": "USD",
    "元": "CNY",
    "块钱": "CNY",
    "块人民币": "CNY",
}
_CJK_MULT_MAP = {"万亿": Decimal("1e12"), "亿": Decimal("1e8"),
                 "万": Decimal("1e4"), "千": Decimal("1e3")}

#: Long ASCII identifiers can be metadata; an unpunctuated Chinese transcript
#: containing e.g. PTSD and 12 must never be swallowed as one identifier.
_ULID_LIKE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])"
    r"[A-Za-z0-9]{20,}(?![A-Za-z0-9])"
)

#: 钟点/区间（mm:ss / h:mm:ss / mm:ss-mm:ss）与 [来源N]——定位标记非内容数字
_CLOCK_RE = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?(?:-\d{1,2}:\d{2}(?::\d{2})?)?")
_QA_MARKER_RE = re.compile(r"\[来源\d+\]")

#: 段落序定位标记（段落 N / 第 N 段/章/节）——qa 回答回显证据位置元数据，
#: 不是内容数字（两侧同剥，内容里的章节引用损失为 documented boundary）
_ORDINAL_POS_RE = re.compile(r"第\s*\d+\s*[段章节]|段落\s*\d+")


def _parse_decimal(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return None


def _parse_cjk_run(run: str) -> Decimal | None:
    """汉字数字 run → 数值；不可解析 → None。

    覆盖：连续数字（二〇二六）、量级（十五/三百）、万/亿分组（三万/
    三万亿=3e12）、"点"小数（两点五）。run 必须含数字字或以十/百/千
    开头（「万」单独出现视为普通词，避免「万事如意」误杀）；首尾为
    "点"（五点法/点五）不解析。
    """
    if not run or len(run) > 16:
        return None
    if not any(ch in _CJK_DIGITS for ch in run) and run[0] not in _CJK_MAG_MAP:
        return None
    if run.startswith("点") or run.endswith("点"):
        return None
    total = Decimal(0)
    section = Decimal(0)
    num: int | None = None
    decimal_digits: list[int] = []
    decimal_mode = False
    for ch in run:
        if ch == "点":
            if decimal_mode:
                return None
            decimal_mode = True
            continue
        if ch in _CJK_DIGIT_MAP:
            d = _CJK_DIGIT_MAP[ch]
            if decimal_mode:
                decimal_digits.append(d)
            elif num is None:
                num = d
            else:
                num = num * 10 + d  # 连续数字（二〇二六 → 2026）
            continue
        if ch in _CJK_MAG_MAP:
            section += Decimal((num or 1) * _CJK_MAG_MAP[ch])
            num = None
            continue
        if ch == "万":
            section = (section + Decimal(num or 0)) * Decimal("1e4")
            num = None
            continue
        if ch == "亿":
            total = (total + section + Decimal(num or 0)) * Decimal("1e8")
            section = Decimal(0)
            num = None
            continue
        return None
    value = total + section + Decimal(num or 0)
    if decimal_mode and decimal_digits:
        frac = sum(Decimal(d) / (Decimal(10) ** (i + 1)) for i, d in enumerate(decimal_digits))
        value += frac
    return value


def _dates_in(text: str) -> tuple[set[tuple[int | None, int, int]], str]:
    """提取日期三形态 → ((年|None, 月, 日) 集合, 掩蔽后文本)。

    匹配段以空格掩蔽，防止日期分量再落入普通数字比对（否则日月对调
    会在纯数字集合比对下漏过）。
    """
    dates: set[tuple[int | None, int, int]] = set()
    chars = list(text)

    def _mask(start: int, end: int) -> None:
        for i in range(start, end):
            chars[i] = " "

    for regex, shape in (
        (_DATE_FULL_RE, "full"),
        (_DATE_YM_RE, "ym"),
        (_DATE_MD_RE, "md"),
    ):
        for m in regex.finditer(text):
            nums = [int(n) for n in re.findall(r"\d+", m.group(0))]
            if shape == "full":
                dates.add((nums[0], nums[1], nums[2]))
            elif shape == "ym":
                dates.add((nums[0], nums[1], 0))
            else:
                dates.add((None, nums[0], nums[1]))
            _mask(m.start(), m.end())
    return dates, "".join(chars)


def _figures_in(
    text: str, *, with_cjk: bool = True
) -> tuple[set[tuple[Decimal, str | None]], set[tuple[int | None, int, int]]]:
    """提取 ((数值, 单位码) 集合, 日期集合)。

    先剥离非内容数字：时间码标记 / 钟点区间 / [来源N] / 段落序标记 /
    ulid 回显（定位元数据与 id 不是内容数字）。

    with_cjk：是否把汉字数字折算为数值（摘要要点与 span 两侧都开——
    「三个」↔「3 个」互认；qa 回答侧只查阿拉伯数字，证据侧含汉字折算，
    见 :func:`answer_evidence_failures`）。
    """
    text = _TIMECODE_RE.sub(" ", text)
    text = _CLOCK_RE.sub(" ", text)
    text = _QA_MARKER_RE.sub(" ", text)
    text = _ORDINAL_POS_RE.sub(" ", text)
    text = _ULID_LIKE_RE.sub(" ", text)
    dates, masked = _dates_in(text)

    figures: set[tuple[Decimal, str | None]] = set()
    # 「百分之X」短语先行折算为 pct 标记并掩蔽（先于普通数字与汉字 run，
    # 防止 X 再落一次比对）；不可解析的形态（如百分之几十）也掩蔽——
    # 短语整体不拆给普通比对（保守）
    chars = list(masked)
    for m in _PCT_PHRASE_RE.finditer(masked):
        raw = m.group(1)
        value = _parse_decimal(raw) if raw[0].isdigit() else _parse_cjk_run(raw)
        if value is not None:
            figures.add((value, "pct"))
        for i in range(m.start(), m.end()):
            chars[i] = " "
    masked = "".join(chars)
    for m in _FIGURE_RE.finditer(masked):
        value = _parse_decimal(m.group("num"))
        if value is None:
            continue
        mult = _CJK_MULT_MAP.get(m.group("mult") or "")
        if mult is not None:
            value *= mult
        tag: str | None = None
        if m.group("pct"):
            tag = "pct"
        else:
            cur = m.group("cur1") or m.group("cur2")
            if cur:
                tag = _CURRENCY_MAP.get(cur)
        figures.add((value, tag))

    if with_cjk:
        for m in _CJK_RUN_RE.finditer(masked):
            value = _parse_cjk_run(m.group(0))
            if value is None:
                continue
            # 大写金额数字紧跟「元」→ 记 CNY 标记（R03-T10fix 顺带：
            # 「壹佰万元」↔「100 万元」互认——大写形态几乎只在金额语境，
            # 窄口径不碰「三元表达式」等小写普通词）。小写 run 不加货币
            # 标记（「十二块显卡」的量词陷阱沿用既有口径，见模块 docstring）。
            nxt = masked[m.end() : m.end() + 1]
            has_upper = any(ch in _CJK_UPPER_DIGITS for ch in m.group(0))
            tag = "CNY" if nxt == "元" and has_upper else None
            figures.add((value, tag))
    return figures, dates


def _figure_misses(
    side_a: set[tuple[Decimal, str | None]], side_b: set[tuple[Decimal, str | None]]
) -> list[str]:
    """side_a 中未在 side_b 出现的数值（人读形态，排序稳定）。"""
    return [
        f"{v}{'%' if t == 'pct' else (t or '')}"
        for v, t in sorted(side_a - side_b, key=lambda item: (str(item[0]), item[1] or ""))
    ]


# ---------------------------------------------------------------------------
# 否定翻转检测
# ---------------------------------------------------------------------------

#: 否定词（先剥排除词再匹配；英文按词边界）
_NEGATION_TOKENS = ("不", "没", "未", "无", "并非", "而不是",
                    "无法", "从不", "绝不", "毫不", "毫无")
#: 含否定字但语义非直白否定的常见词（按长度降序剥除后再匹配否定词；
#: 「未必」另由 _HEDGED_NEGATION_TOKENS 处理，避免单字「未」触发直白否定误杀）
_NEGATION_EXCLUDE = (
    "不可避免", "不可或缺", "必不可少", "无一例外", "无独有偶",
    "不得不", "不外乎", "不亚于", "无异于", "未尝不",
    "未来", "无论", "无数", "无缝", "无线", "无穷", "未免", "未必",
    "不错", "不断", "不久", "不禁", "不由",
    "不同", "不仅", "不但", "不止", "不光", "不只", "不乏", "不妨",
    "不难", "不失", "不逊", "不愧", "不免", "不时", "不俗", "不菲", "不凡",
    "无疑", "无需", "无须", "无妨", "无非", "无愧",
)
#: 委婉否定词（R03-T10 封闭表——任务卡点名的三个；「难以/似乎」类弱化
#: 措辞歧义大（"难以置信"），不入表，交语义复核层）
_HEDGED_NEGATION_TOKENS = ("很难说", "未必", "不见得")
_NEGATION_EN_RE = re.compile(r"\b(?:not|no|never|cannot|without)\b|n't\b")
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?;；\n]+")


def _has_negation(text: str) -> bool:
    if not text:
        return False
    for ex in _NEGATION_EXCLUDE:
        text = text.replace(ex, " ")
    if any(tok in text for tok in _NEGATION_TOKENS):
        return True
    return bool(_NEGATION_EN_RE.search(text))


def _has_hedged_negation(text: str) -> bool:
    """委婉否定词命中（封闭表；无排除词处理——表内三词无歧义用例）。"""
    if not text:
        return False
    return any(tok in text for tok in _HEDGED_NEGATION_TOKENS)


# ---------------------------------------------------------------------------
# 比较方向配对（R03-T10 保守版：同比较词 + 主体精确互换才拦）
# ---------------------------------------------------------------------------

#: 比较词封闭表（任务卡点名 优于/劣于/领先/落后；「领先于/落后于」经
#: 右侧主体剥前导「于」兼容）
_COMPARISON_TOKENS = ("优于", "劣于", "领先", "落后")

#: 主体词的边界分隔符（左右两侧截取到此为止）
_SUBJECT_BOUNDARY_RE = re.compile(r"[，。；、！？：,;:!?\n\t（）()「」『』\"' ]+")


def _subject_left(raw: str) -> str:
    """比较词左侧的主体词：取最后一个分隔符之后、再剥尾随「的+属性」段
    （「青松方案的可靠性」→「青松方案」）。空 → ""。"""
    seg = _SUBJECT_BOUNDARY_RE.split(raw)[-1].strip()
    if not seg:
        return ""
    if "的" in seg:
        seg = seg.rsplit("的", 1)[0].strip()
    return seg


def _subject_right(raw: str) -> str:
    """比较词右侧的主体词：取第一个分隔符之前、剥前导「于」、再剥尾随
    「的+属性」段（「白鹭方案，适合…」→「白鹭方案」）。空 → ""。"""
    seg = _SUBJECT_BOUNDARY_RE.split(raw, 1)[0].strip()
    if seg.startswith("于"):
        seg = seg[1:].strip()
    if not seg:
        return ""
    if "的" in seg:
        seg = seg.rsplit("的", 1)[0].strip()
    return seg


def _comparison_pairs(text: str, word: str) -> list[tuple[str, str]]:
    """text 中每个 ``word`` 出现处的 (左主体, 右主体) 对（短于 2 字的丢弃）。"""
    pairs: list[tuple[str, str]] = []
    start = 0
    while True:
        idx = text.find(word, start)
        if idx < 0:
            return pairs
        left = _subject_left(text[:idx])
        right = _subject_right(text[idx + len(word) :])
        if len(left) >= 2 and len(right) >= 2:
            pairs.append((left, right))
        start = idx + len(word)


def _comparison_flip_detail(point: str, scope_text: str) -> str | None:
    """相同比较词 + 两侧主体恰好精确互换 → 人读明细；否则 None（不拦）。

    保守边界（R03-T10fix P1-2 补）：

    - **原文本身双向主张**时不拦：scope 同一比较词同时含 ``(A,B)`` 与
      ``(B,A)``（"X 上 A 优于 B，但 Y 上 B 优于 A"）时，要点中的反向
      对是原文真实主张的忠实复述——该 (A,B) 对不参与互换判定（要点若
      丢掉一侧范围/条件属条件遗漏类，交语义复核层）；
    - 主体部分改写、间接比较句（"比…更好"）、要点不含同表比较词的
      任何形态都不触发——那些是语义改写，交语义复核层判定。
    """
    for word in _COMPARISON_TOKENS:
        scope_pairs = _comparison_pairs(scope_text, word)
        if not scope_pairs:
            continue
        scope_set = set(scope_pairs)
        point_pairs = _comparison_pairs(point, word)
        for sl, sr in scope_pairs:
            if (sr, sl) in scope_set:
                continue  # 原文本身含反向主张——要点反向对有原文背书
            for pl, pr in point_pairs:
                if sl != sr and pl == sr and pr == sl:
                    return (
                        f"引文为「{sl} {word} {sr}」，要点反转为「{pl} {word} {pr}」"
                        f"（相同比较词、主体顺序相反）"
                    )
    return None


def _sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_SPLIT_RE.split(text) if s.strip()]


# ---------------------------------------------------------------------------
# 绑定
# ---------------------------------------------------------------------------


def _adjacent_window(spans: list[SpanRef], index: int) -> list[int]:
    """所指 span 的邻接窗口下标集合（含自身，两侧各 ≤ NEIGHBOR_MAX_EXPAND）。

    视频（两端均有时间码）：邻居须时间邻接（空隙 ≤ NEIGHBOR_MAX_GAP_MS，
    重叠算邻接）；任一端无时间码（文章/混合）：序列相邻即邻接。
    """
    window = {index}
    for step in (-1, 1):
        i = index
        for _ in range(NEIGHBOR_MAX_EXPAND):
            nxt = i + step
            if nxt < 0 or nxt >= len(spans):
                break
            cur, neighbor = spans[i], spans[nxt]
            both_timed = (
                cur.start_ms is not None
                and cur.end_ms is not None
                and neighbor.start_ms is not None
                and neighbor.end_ms is not None
            )
            if both_timed:
                gap = (
                    cur.start_ms - neighbor.end_ms
                    if step < 0
                    else neighbor.start_ms - cur.end_ms
                )
                if gap > NEIGHBOR_MAX_GAP_MS:
                    break
            window.add(nxt)
            i = nxt
    return sorted(window)


def _quote_parts(quote: str) -> list[str]:
    return [p for p in _ELLIPSIS_RE.split(quote) if _normalize(p)]


def _quote_in_window(quote: str, window_spans: list[SpanRef]) -> bool:
    """引文（可含省略号分段）是否落在窗口内（复用 citations 的归一化
    子串 + 滑窗相似口径，但比对范围限于窗口拼接文本）。"""
    parts = _quote_parts(quote)
    if not parts:
        return False
    normalized = [(s, _normalize(s.text)) for s in window_spans if s.text]
    full_text = "".join(n for _s, n in normalized)
    return all(_single_quote_maps(p, normalized, full_text) for p in parts)


def _quote_scope_text(quote: str, window_spans: list[SpanRef]) -> str:
    """引文所在的句子文本（多条命中拼接；句子命中不到时退化为整窗——
    保守）。否定极性 / 委婉否定 / 比较方向配对共用同一作用域口径。"""
    window_text = "".join(s.text for s in window_spans)
    parts = [_normalize(p) for p in _quote_parts(quote)]
    matched = [
        sentence
        for sentence in _sentences(window_text)
        if any(p and p in _normalize(sentence) for p in parts)
    ]
    return " ".join(matched) if matched else window_text


def _quote_scope_negation(quote: str, window_spans: list[SpanRef]) -> bool:
    """引文所在句子的否定极性（句子命中不到时退化为整窗——保守）。"""
    return _has_negation(_quote_scope_text(quote, window_spans))


def window_text(spans: Sequence[SpanRef], doc_id: str) -> str:
    """所指 doc 的邻接窗口文本（含自身；语义复核的「证据」侧取此范围）。

    doc_id 不在 spans 内 → ""（调用方不应对不存在的 doc 发起复核）。
    """
    span_list = list(spans)
    index = next((i for i, s in enumerate(span_list) if s.doc_id == doc_id), None)
    if index is None:
        return ""
    return "".join(
        span_list[i].text for i in _adjacent_window(span_list, index)
    )


def bind_evidence(
    parsed: ParsedOutput, spans: Sequence[SpanRef], *, template: str = TEMPLATE_VIDEO
) -> EvidenceCheck:
    """逐要点绑定 + 校验（五项校验与保守失败策略见模块 docstring）。"""
    span_list = list(spans)
    by_doc: dict[str, int] = {s.doc_id: i for i, s in enumerate(span_list)}
    dropped: list[DroppedPoint] = []

    # one_line：capture 级陈述 → 数字/日期对全部 span 并集校验，未过只省略自身
    one_line = parsed.one_line
    if one_line is not None:
        all_figures: set[tuple[Decimal, str | None]] = set()
        all_dates: set[tuple[int | None, int, int]] = set()
        for s in span_list:
            fig, dates = _figures_in(s.text)
            all_figures |= fig
            all_dates |= dates
        ol_figures, ol_dates = _figures_in(one_line)
        misses = _figure_misses(ol_figures, all_figures) + sorted(
            str(d) for d in ol_dates - all_dates
        )
        if misses:
            dropped.append(
                DroppedPoint(
                    reason=DROP_ONE_LINE_NUMBERS,
                    detail=f"一句话摘要未过证据校验（未在原文出现: {', '.join(misses)}），已省略",
                    point_head=one_line[:20],
                    doc_id=None,
                )
            )
            one_line = None

    bound: list[BoundPoint] = []
    for mp in parsed.points:
        head = mp.point[:20]
        if not mp.point.strip() or not mp.doc_id.strip() or not mp.quote.strip():
            dropped.append(
                DroppedPoint(
                    reason=DROP_MISSING_FIELD,
                    detail="point/doc_id/quote 存在空值（证据不足）",
                    point_head=head,
                    doc_id=mp.doc_id or None,
                )
            )
            continue
        if _TIMECODE_RE.search(mp.point) or _TIMECODE_RE.search(mp.quote):
            dropped.append(
                DroppedPoint(
                    reason=DROP_MODEL_TIMECODE,
                    detail="模型自写时间码（定位只能由程序从 span 数据生成）",
                    point_head=head,
                    doc_id=mp.doc_id,
                )
            )
            continue
        index = by_doc.get(mp.doc_id)
        if index is None:
            dropped.append(
                DroppedPoint(
                    reason=DROP_DOC_NOT_IN_CAPTURE,
                    detail=(
                        f"doc_id 不属于当前 capture 的 span 集合"
                        f"（不存在或来自其他 capture；当前共 {len(span_list)} 个 span）"
                    ),
                    point_head=head,
                    doc_id=mp.doc_id,
                )
            )
            continue
        window_spans = [span_list[i] for i in _adjacent_window(span_list, index)]

        reasons: list[str] = []
        if not _quote_in_window(mp.quote, window_spans):
            head = mp.quote[:20]
            reasons.append(
                f"{DROP_QUOTE_NOT_IN_SPAN}: 引文未落在所指 span 及其邻接窗口（head: {head}…）"
            )
        point_figures, point_dates = _figures_in(mp.point)
        if point_figures or point_dates:
            span_figures: set[tuple[Decimal, str | None]] = set()
            span_dates: set[tuple[int | None, int, int]] = set()
            for s in window_spans:
                fig, dates = _figures_in(s.text)
                span_figures |= fig
                span_dates |= dates
            misses = _figure_misses(point_figures, span_figures) + sorted(
                str(d) for d in point_dates - span_dates
            )
            if misses:
                reasons.append(
                    f"{DROP_NUMBER_MISMATCH}: 数字/单位/日期未在所指 span 出现: {', '.join(misses)}"
                )
        point_neg = _has_negation(mp.point)
        scope_neg = _quote_scope_negation(mp.quote, window_spans)
        if point_neg != scope_neg:
            p_mark = "含" if point_neg else "不含"
            s_mark = "含" if scope_neg else "不含"
            reasons.append(
                f"{DROP_NEGATION_FLIP}: 否定极性不一致（引文所在句{s_mark}否定词，要点{p_mark}）"
            )
        # R03-T10 委婉否定：引文所在句含委婉否定，要点既无委婉也无直白
        # 否定 → 委婉否定被抹成肯定（要点侧仍否定时上面极性规则已处理）
        scope_text = _quote_scope_text(mp.quote, window_spans)
        if (
            _has_hedged_negation(scope_text)
            and not _has_hedged_negation(mp.point)
            and not point_neg
        ):
            reasons.append(
                f"{DROP_HEDGED_NEGATION}: 引文所在句含委婉否定（很难说/未必/不见得），"
                f"要点抹成无条件肯定"
            )
        # R03-T10 比较方向配对（保守）：同比较词 + 主体精确互换
        flip_detail = _comparison_flip_detail(mp.point, scope_text)
        if flip_detail is not None:
            reasons.append(f"{DROP_COMPARISON_FLIP}: {flip_detail}")
        if reasons:
            dropped.append(
                DroppedPoint(
                    reason=reasons[0].split(":", 1)[0],
                    detail="；".join(reasons),
                    point_head=head,
                    doc_id=mp.doc_id,
                )
            )
            continue
        ref = span_list[index]
        bound.append(
            BoundPoint(
                point=mp.point.strip(),
                doc_id=mp.doc_id,
                quote=" ".join(mp.quote.split()),
                start_ms=ref.start_ms,
                end_ms=ref.end_ms,
                ord=ref.ord if ref.ord is not None else index,
            )
        )

    return EvidenceCheck(
        template=template,
        one_line=one_line,
        bound=tuple(bound),
        dropped=tuple(dropped),
        spans_total=len(span_list),
    )


# ---------------------------------------------------------------------------
# 渲染（定位由程序生成——「模型不自写时间码」的落点）
# ---------------------------------------------------------------------------


def _position_label(bp: BoundPoint) -> str:
    """要点的定位标记：有时间码 → ``[[mm:ss]]``；否则段落（不编造时间码）。"""
    if bp.start_ms is not None:
        return f"[[{format_citation_timecode(bp.start_ms)}]]"
    if bp.ord is not None:
        return f"（段落 {bp.ord}）"
    return f"（doc {bp.doc_id[:8]}）"


def render_summary(check: EvidenceCheck) -> str:
    """校验后的要点 → 摘要 Markdown（程序组装，定位元数据全部程序生成）。"""
    is_video = check.template == TEMPLATE_VIDEO
    unit = "转写段" if is_video else "段落"
    lines: list[str] = []
    lines.append("## 一句话摘要")
    lines.append(check.one_line or "（一句话摘要未通过证据校验，已省略）")
    lines.append("")
    lines.append("## 关键要点")
    for bp in check.bound:
        lines.append(f"- {bp.point} {_position_label(bp)}".rstrip())
        lines.append(f"  > {bp.quote}")
    if not check.bound:
        lines.append("（无通过证据校验的要点）")
    if check.dropped:
        lines.append("")
        lines.append(
            f"（保守失败：{len(check.dropped)} 条内容未通过证据绑定被删除，不因引文存在而保留）"
        )
    timed_bound = [b for b in check.bound if b.start_ms is not None]
    if is_video and timed_bound:
        lines.append("")
        lines.append("## 时间定位")
        for bp in sorted(timed_bound, key=lambda b: b.start_ms or 0):
            head = bp.point[:20] + ("…" if len(bp.point) > 20 else "")
            lines.append(f"- [[{format_citation_timecode(bp.start_ms)}]] {head}")
    lines.append("")
    lines.append("## 覆盖程度")
    cited = len({bp.doc_id for bp in check.bound})
    lines.append(
        f"本摘要共 {len(check.bound)} 条要点，引用 {cited}/{check.spans_total} 个{unit}；"
        f"未引用的{unit}不在本摘要声称覆盖范围内。"
    )
    if check.input_coverage is not None:
        used, total, chars = check.input_coverage
        if used < total:
            lines.append(
                f"输入分层：正文超出摘要输入预算，实际读取 {used}/{total} 个块"
                f"（{chars} 字符，标题与各节首块优先）；未读块不在本摘要覆盖范围内。"
            )
        else:
            lines.append(f"输入覆盖：读取全部 {total} 个块（{chars} 字符）。")
    # 校验脚注（展示层区分新旧校验口径的载体；不含 ASCII 数字——数字抽查
    # 警示层不把它当内容数字）：旧摘要（v4-）无此脚注=未过新校验。
    # R03-T10：脚注只列**实际检查过的维度**（契约 §5 禁标「事实全验证」），
    # 语义复核按实际状态如实标注（skipped/unparsed 不冒充已复核）。
    lines.append("")
    lines.append(
        "（校验：本摘要经证据绑定管道校验——要点绑定所属段落并全量比对数字、单位、"
        "日期、否定关系、比较方向配对（含大写汉字数字与「百分之X」换算），引文逐字"
        "核对；" + _semantic_footnote(check.semantic_review) + "；确定性校验的能力边界见库文档。）"
    )
    return "\n".join(lines) + "\n"


def _semantic_footnote(
    footprint: SemanticReviewFootprint | None, *, with_model: bool = False
) -> str:
    """校验脚注里的语义复核状态短句。

    ``with_model=True`` 时带模型 ID（人工核对样本场景；摘要脚注不带——
    模型 ID 里的数字会被数字抽查警示层当内容数字）。零 ASCII 数字。
    """
    if footprint is None:
        return "语义复核未启用"
    model_note = f"，模型 {footprint.model}" if with_model and footprint.model else ""
    if footprint.status == "ok":
        flagged = "全部通过" if footprint.flagged == 0 else "存在被判定不忠实并删除的要点"
        return f"语义复核已执行：同一模型逐条复核要点与引文的一致性（{flagged}{model_note}）"
    if footprint.status == "skipped":
        note = f"（{footprint.note}）" if footprint.note else ""
        return f"语义复核跳过{note}，本摘要仅经上述确定性校验"
    return "语义复核输出不可用（待复核），本摘要仅经上述确定性校验"


def render_review_sample(check: EvidenceCheck) -> str:
    """人工核对样本：存活绑定 + 保守失败明细（验收要求的可读证据）。"""
    lines = [f"证据绑定核对样本（模板={check.template}）", ""]
    lines.append(f"一句话摘要: {check.one_line or '（未通过证据校验，已省略）'}")
    lines.append(f"语义复核: {_semantic_footnote(check.semantic_review, with_model=True)}")
    if check.input_coverage is not None:
        used, total, chars = check.input_coverage
        lines.append(f"输入覆盖: {used}/{total} 块（{chars} 字符）")
    lines.append("")
    for i, bp in enumerate(check.bound, 1):
        if bp.start_ms is not None:
            pos = f"时间码 [[{format_citation_timecode(bp.start_ms)}]]"
        elif bp.ord is not None:
            pos = f"段落 {bp.ord}"
        else:
            pos = f"doc {bp.doc_id[:8]}"
        lines.append(f"要点 {i}: {bp.point}")
        lines.append(f"  绑定: doc_id={bp.doc_id}  定位: {pos}")
        lines.append(f"  引文: > {bp.quote}")
    lines.append("")
    lines.append(f"保守失败（{len(check.dropped)} 条，已删除）:")
    if not check.dropped:
        lines.append("  （无）")
    for d in check.dropped:
        lines.append(f"  - [{d.reason}] 「{d.point_head}…」 doc_id={d.doc_id or '-'}: {d.detail}")
    return "\n".join(lines)


def is_evidence_bound(prompt_version: int | str | None) -> bool:
    """该 prompt 版本的摘要产物是否经过证据绑定校验（v5 起 True）。

    旧摘要（v4 及更早）保留其「当时通过旧校验」的原信息——未经新规则
    重验不得展示为已通过新校验（展示层据此区分口径）。
    """
    try:
        return int(prompt_version) >= EVIDENCE_BOUND_PROMPT_VERSION  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# qa 共用校验（引用式问答同步收紧，无旁路）
# ---------------------------------------------------------------------------


def _extract_quote_blocks(text: str) -> list[str]:
    """``> 引文块`` 解析（与 citations.extract_quote_blocks 同口径，独立
    实现避免 qa 经由 citations 的公开符号绕行——行为锁步由 tests 钉住）。"""
    blocks: list[str] = []
    current: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(">"):
            piece = stripped.lstrip(">").strip()
            if piece:
                current.append(piece)
        elif current:
            blocks.append(" ".join(current))
            current = []
    if current:
        blocks.append(" ".join(current))
    return [_TIMECODE_RE.sub(" ", b).strip() for b in blocks]


_INLINE_DIRECT_QUOTE_RE = re.compile(
    r'「([^「」\n]+)」|“([^“”\n]+)”|『([^『』\n]+)』|"([^"\n]+)"'
)
_DIRECT_QUOTE_CONTEXT_RE = re.compile(
    r"(?:引述|原话|原句|原文(?:说|写道|写|提到|指出|表示)|逐字(?:引用|引述|摘录))"
    r"[^。！？?!；;\n]{0,80}$"
)


_BLANK_LINE_SPLIT_RE = re.compile(r"\r?\n[ \t]*\r?\n+")
_CITATION_GROUP_RE = re.compile(r"\[来源\d+\](?:[\s,，、]*\[来源\d+\])*")
_CITATION_NUM_RE = re.compile(r"\[来源(\d+)\]")
_EPISTEMIC_ABSENCE_RE = re.compile(
    r"证据不足|无法确定|无相关|并未提及|未提及|未提到|未说明|未给出|"
    r"没有提及|没有提到|没有说明|没有给出|未能|未发现|不含|并无|"
    r"没说|不支持|否认|依据|尚未核实|别推断|不能据此|不应视为|无证据"
)
_VALUE_NEG_RE = re.compile(
    r"(?:并不是|并非|不是|不为|不等于|未达到|并未达到|没有达到|"
    r"\b(?:is|are|was|were)\s+not\b|\b(?:isn't|aren't|wasn't|weren't)\b|\bnot\s+equal\s+to\b)"
    r"\s*(?!(?:不到|不超过|不足|少于|多于|低于|高于|小于|大于|至少|至多|超过))"
    r"(?:大约|约|近|恰好|正好|整整|超过(?=$)|[$€£¥￥])?\s*\d",
    re.I,
)


def iter_inline_code_spans(text: str) -> list[tuple[int, int]]:
    """CommonMark §6.1 paragraph-scoped inline code span scanner (strict O(n)).

    Allows soft line breaks within a paragraph while never spanning blank lines.
    """
    if "`" not in text:
        return []
    spans: list[tuple[int, int]] = []
    cursor = 0
    for sep in list(_BLANK_LINE_SPLIT_RE.finditer(text)) + [None]:
        chunk_end = sep.start() if sep is not None else len(text)
        chunk = text[cursor:chunk_end]
        if "`" in chunk:
            by_len: dict[int, list[tuple[int, int]]] = {}
            runs: list[tuple[int, int, int]] = []
            i = 0
            n = len(chunk)
            while i < n:
                if chunk[i] != "`":
                    i += 1
                    continue
                start = i
                while i < n and chunk[i] == "`":
                    i += 1
                tick_len = i - start
                by_len.setdefault(tick_len, []).append((start, i))
                runs.append((start, i, tick_len))
            pos_by_len: dict[int, int] = dict.fromkeys(by_len, 0)
            limit = 0
            for start, end, tick_len in runs:
                if start < limit:
                    continue
                bucket = by_len[tick_len]
                p = pos_by_len[tick_len]
                while p < len(bucket) and bucket[p][0] < end:
                    p += 1
                if p < len(bucket):
                    _, close_end = bucket[p]
                    spans.append((cursor + start, cursor + close_end))
                    limit = close_end
                    pos_by_len[tick_len] = p + 1
                else:
                    pos_by_len[tick_len] = len(bucket)
        if sep is None:
            break
        cursor = sep.end()
    return spans


def _strip_inline_code_spans(text: str, repl: str = "") -> str:
    spans = iter_inline_code_spans(text)
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            parts.append(text[cursor:start])
        if repl:
            parts.append(repl)
        cursor = end
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


def _extract_direct_inline_quotes(text: str) -> list[str]:
    """Only explicitly introduced quotations, not quoted terms or headings.

    This is a narrow attribution guard. Ordinary paraphrases still require
    semantic review; quotation marks alone do not imply a verbatim claim.
    """
    lines: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not line[marker.end():].strip()):
                fence = None
            continue
        if marker:
            fence = marker[1]
            lines.append("")
        else:
            lines.append(line)
    text = _strip_inline_code_spans("\n".join(lines), "")
    quotes = []
    previous_end = 0
    for match in _INLINE_DIRECT_QUOTE_RE.finditer(text):
        prefix = text[max(previous_end, match.start() - 90):match.start()]
        if _DIRECT_QUOTE_CONTEXT_RE.search(prefix):
            quote = next(group for group in match.groups() if group is not None)
            quotes.append(_TIMECODE_RE.sub(" ", quote).strip())
        previous_end = match.end()
    return quotes


def _claim_figure_sentences(
    cited_texts: Sequence[str], claim_figures: set[tuple[Decimal, str | None]]
) -> list[str]:
    matched: list[str] = []
    for text in cited_texts:
        sents = _sentences(text)
        for sent in sents:
            s_figs, _ = _figures_in(sent, with_cjk=True)
            if s_figs & claim_figures:
                matched.append(sent)
    return matched


_MD_ORDERED_LIST_RE = re.compile(
    r"(?m)^([ \t>]*)\d{1,3}(?:[.)](?=\s)|、)"
)
_MD_HEADING_ORDINAL_RE = re.compile(
    r"(?m)^([ \t>]*#{1,6}[ \t]+)\d{1,3}(?:[.)](?=\s)|、)"
)


def _strip_fenced_code_blocks(text: str) -> str:
    """Replace fenced code blocks with blank lines so code tokens are not counted as figures."""
    lines: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        marker = re.match(r"^\s{0,3}(`{3,}|~{3,})", line)
        if fence:
            if (
                marker
                and marker[1][0] == fence[0]
                and len(marker[1]) >= len(fence)
                and not line[marker.end() :].strip()
            ):
                fence = None
            lines.append("")
            continue
        if marker:
            fence = marker[1]
            lines.append("")
        else:
            lines.append(line)
    return "\n".join(lines)


def _strip_markdown_non_prose_for_figures(text: str) -> str:
    """Strip fenced code, inline code, and Markdown numbered list/heading ordinals."""
    cleaned = _strip_fenced_code_blocks(text)
    cleaned = _strip_inline_code_spans(cleaned, " ")
    cleaned = _MD_ORDERED_LIST_RE.sub(r"\1 ", cleaned)
    cleaned = _MD_HEADING_ORDINAL_RE.sub(r"\1 ", cleaned)
    return cleaned


def _per_source_answer_failures(
    answer_md: str, evidence_texts: Sequence[str]
) -> list[str]:
    """Validate each ``[来源N]`` claim's figures, dates, and negation polarity per source."""
    if not evidence_texts:
        return []
    per_source_figs: list[set[tuple[Decimal, str | None]]] = []
    per_source_dates: list[set[tuple[int | None, int, int]]] = []
    for text in evidence_texts:
        figs, dates = _figures_in(text, with_cjk=True)
        per_source_figs.append(figs)
        per_source_dates.append(dates)

    failures: list[str] = []
    clean = _strip_markdown_non_prose_for_figures(answer_md)
    for paragraph in _BLANK_LINE_SPLIT_RE.split(clean):
        start = 0
        for group in _CITATION_GROUP_RE.finditer(paragraph):
            cited = sorted({int(n) for n in _CITATION_NUM_RE.findall(group.group(0))})
            claim = paragraph[start : group.start()].strip()
            start = group.end()
            if not claim or not cited or any(i < 1 or i > len(evidence_texts) for i in cited):
                continue
            cited_texts = [evidence_texts[i - 1] for i in cited]
            allowed_figs: set[tuple[Decimal, str | None]] = set()
            allowed_dates: set[tuple[int | None, int, int]] = set()
            for i in cited:
                allowed_figs |= per_source_figs[i - 1]
                allowed_dates |= per_source_dates[i - 1]
            c_figs, c_dates = _figures_in(claim, with_cjk=False)
            if c_figs or c_dates:
                misses = _figure_misses(c_figs, allowed_figs) + sorted(
                    str(d) for d in c_dates - allowed_dates
                )
                label = "".join(f"[来源{i}]" for i in cited)
                if misses:
                    failures.append(
                        f"numbers not in cited source {label}: {', '.join(misses)}"
                    )
                    continue
                if not _EPISTEMIC_ABSENCE_RE.search(claim):
                    claim_neg = bool(_VALUE_NEG_RE.search(claim))
                    fig_sents = _claim_figure_sentences(cited_texts, c_figs)
                    scope_sents = fig_sents if fig_sents else list(cited_texts)
                    src_any_neg = any(
                        _has_negation(s) or _has_hedged_negation(s) for s in scope_sents
                    )
                    src_all_value_neg = bool(fig_sents) and all(
                        _VALUE_NEG_RE.search(s) for s in fig_sents
                    )
                    if (claim_neg and not src_any_neg) or (src_all_value_neg and not claim_neg):
                        failures.append(f"negation mismatch with cited source {label}")
    return failures


def answer_evidence_failures(answer_md: str, evidence_texts: Sequence[str]) -> tuple[str, ...]:
    """回答文本 vs 证据文本的一致性失败项（空元组 = 通过）。

    与摘要共用同一套数字/引文比对核心（与 :func:`bind_evidence` 的差异
    如实注明）：

    - 引文块（``> …``），以及“引述/原话/原文说”等明确引出的行内引文，
      必须能在证据文本中找到；仅给术语或标题加引号不视作逐字引述；
    - 阿拉伯数字（千分位/小数/%/量级/货币/日期）必须出现在证据侧并集
      （证据侧含汉字数字折算：「两百公里」↔「200 公里」互认；**回答侧
      只查阿拉伯数字**——交互回答里的汉字计数词（两个来源/三方面）多为
      行文结构词，单向口径避免误杀；这是 qa 与摘要的已知口径差，
      documented boundary）；
    - 带 ``[来源N]`` 的陈述按所引来源单独核对数字/日期与否定极性；
    - ``[来源N]``、钟点、段落序等定位标记与 ulid 回显先剥离（定位元数
      据不是内容数字）。

    能力边界同模块 docstring：不证明自然语言推断整体忠实。
    """
    failures: list[str] = []
    normalized = [(None, _normalize(t)) for t in evidence_texts if t]
    full_text = "".join(n for _s, n in normalized)
    for quote in [*_extract_quote_blocks(answer_md), *_extract_direct_inline_quotes(answer_md)]:
        parts = _quote_parts(quote)
        if parts and not all(_single_quote_maps(p, normalized, full_text) for p in parts):
            failures.append(f"quote not found in evidence (head: {quote[:20]}…)")
    answer_figures, answer_dates = _figures_in(
        _strip_markdown_non_prose_for_figures(answer_md), with_cjk=False
    )
    evidence_figures: set[tuple[Decimal, str | None]] = set()
    evidence_dates: set[tuple[int | None, int, int]] = set()
    for text in evidence_texts:
        fig, dates = _figures_in(text, with_cjk=True)
        evidence_figures |= fig
        evidence_dates |= dates
    misses = _figure_misses(answer_figures, evidence_figures) + sorted(
        str(d) for d in answer_dates - evidence_dates
    )
    if misses:
        failures.append(f"numbers not in evidence: {', '.join(misses)}")
    failures.extend(_per_source_answer_failures(answer_md, evidence_texts))
    return tuple(failures)
