"""摘要管道（R02-T09 / R03-T10）：结构化提取 → 证据绑定 → 语义复核 → 落库。

编排（``summarize_resource``，对资源**最新 capture** 的当前集合块）：

1. **输入（R03-T10）**：``summary_input_blocks(conn, capture_id)`` 取当前
   extraction 集合全量块（含 kind/section 元数据；legacy capture 的
   NULL-derivation 行同路径返回）；无块 → ``no_transcript``（没有正文
   就没有摘要——不拿标题凑）；
2. **分层（契约 §8）**：块总字符 > :data:`SUMMARY_INPUT_CHAR_BUDGET`
   （60000）时分层裁剪——heading 块 → 各 section 首块优先，剩余按 ord
   序装满预算；``input_coverage:{blocks_used,total_blocks,chars}`` 记入
   缓存条目（机器侧 sidecar）、渲染文本（覆盖程度节）与 Outcome；
3. **模板选择（数据驱动）**：任一块带完整时间码 → 视频模板；全部无
   时间码 → 文章模板（P11 句切分不冒充逐字时间码，文章定位=段落）；
4. 缓存（``cache/summaries/``）：键 = **选中输入**全文 sha256 + 模型 +
   prompt 版本 [+ **extraction revision**（R03-T10：当前派生集合 revision，
   无派生集合的 legacy capture 省略该成分——键材料与旧实现逐字相同）]
   [代际]。**校验每次必重跑**（含缓存命中——绑定与渲染都基于当前块
   元数据，块时间戳变化自动反映到新渲染）；**失败条目带
   ``verification_failed`` 标记且不作为有效摘要复用**；extraction
   revision 变更 → 键变化 → 自动重新生成（历史摘要 artifact 不覆盖，
   新 revision 版本化文件名并存）；
5. 未命中 → 两段链：分批结构化提取（``[{point, doc_id, quote}]``）→
   整合（合并去重 + one_line）。模型不自写时间码（写了会被删点）；
6. **证据绑定（evidence.py，程序化不依赖模型自评）**：doc_id 属当前
   输入块集 / 引文落在所指块邻接窗口 / 数字单位日期金额全量比对（含
   大写汉字与「百分之X」）/ 否定与委婉否定 / 比较方向配对 / 模型时间码
   拦截。要点级失败 → **删点**（保守失败）；全部要点被删 / 输出不可
   解析 / 零要点 → **整篇作废**（ok=False，不落任何正式文件）；
7. **受控语义复核（R03-T10，默认开）**：对**通过确定性校验**的要点与
   一句话速览，用**同一 provider** 做一次「要点↔引文窗口」忠实性判定
   （单次计费调用，§8 预算内）；判不忠实 → 删点/省略 one_line（保守）；
   未授权/失败 → 跳过并如实标注（``semantic_review=null/skipped``，
   确定性结论保留，不冒充已复核）。复核结论存缓存条目——**同内容重跑
   零新调用**（缓存命中时确定性重放复核判定，不再调模型）；
8. 旧三类标记校验（citations.py）保留为第二层防御：程序渲染出的
   ``[[mm:ss]]``/引文块再过一次映射校验，不过同样作废；
9. 校验通过 → 写 capture 目录（kind='summary'）：首个摘要固定
   ``summary.md``；已有时（重跑/换模型/换 extraction revision）不覆盖，
   落 ``summary-<prompt_version>-<model_hash8>[-x<rev>].md``（铁律 4；
   同参数幂等重跑按盘上文件重建登记，字节不动）；manifest artifacts
   增补 + catalog 登记（model_revision / prompt_version 入库）。

计费计数（R03-T10/fix）：``Outcome.cost_calls`` = 本次运行实际发生/尝试
的 provider 调用数（提取批 + 整合 + 语义复核；经 :class:`_CountingProvider`
透传统计——成功与 LlmError 尝试各计 1，**PermissionDenied 闸门前拦截
不计**，中途失败已完成批次照计）；``cost_recorder`` 在**全部出口**（含
失败/作废/落库失败）以总数回调一次——已发生的付费调用必落账，失败重试
路径不得漏计（fix P1-1）。

数字抽查警示（§7.3）字段保留：新管道下要点数字已全量强校验，渲染文本
中的程序生成计数（要点数/覆盖数/段落序/输入覆盖数）不属内容数字，从
警示中剔除。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from siftark.objects.writer import atomic_write_bytes
from siftark.policy import PermissionDenied, Policy
from siftark.summarize.artifacts import (
    KIND_SUMMARY,
    SummarizeOutcome,
    failed_summary,
    persist_summary,
)
from siftark.summarize.citations import SpanRef, check_citations
from siftark.summarize.evidence import (
    DROP_SEMANTIC_REVIEW,
    SEMANTIC_REVIEW_PROMPT_VERSION,
    TEMPLATE_ARTICLE,
    TEMPLATE_VIDEO,
    DroppedPoint,
    EvidenceCheck,
    ReviewItem,
    SemanticReviewFootprint,
    SemanticReviewResult,
    SemanticVerdict,
    bind_evidence,
    parse_model_output,
    render_summary,
    run_semantic_review,
    window_text,
)
from siftark.summarize.llm import LlmCaps, LlmError, LlmProvider
from siftark.summarize.prompts import (
    ARTICLE_EXTRACT_SYSTEM,
    INTEGRATE_SYSTEM,
    PROMPT_VERSION,
    VIDEO_EXTRACT_SYSTEM,
    integrate_prompt,
    segment_extract_prompt,
)

__all__ = [
    "KIND_SUMMARY",
    "SUMMARY_CACHE_SCHEMA_VERSION",
    "SUMMARY_INPUT_CHAR_BUDGET",
    "SummarizeOutcome",
    "bump_auto_regenerates",
    "read_auto_regenerates",
    "summarize_resource",
    "summary_cache_key",
]

#: 摘要缓存文件格式版本。v5 未升号：键含 PROMPT_VERSION，v4 及更早的
#: 条目键不同、永不命中；v5 条目统一带 verification_failed 字段。
SUMMARY_CACHE_SCHEMA_VERSION = 1

#: 摘要单次输入字符预算（契约 §8 冻结值）：超限分层（heading → 各
#: section 首块优先）并记 input_coverage——不是截断丢弃后的沉默，而是
#: 「所读范围」的显式声明
SUMMARY_INPUT_CHAR_BUDGET = 60_000

#: 缓存键成分分隔符（各成分中不出现）
_KEY_SEP = "\x1f"


def _void(
    *,
    citations_total: int,
    citations_valid: int,
    model_revision: str | None,
    citation_failures: tuple[str, ...],
    dropped_points: tuple[str, ...] = (),
    semantic_review: str | None = None,
) -> SummarizeOutcome:
    """证据管道作废 Outcome（error_category 统一 citation_failed——
    orchestrator/CLI 的类别映射不变）。"""
    return SummarizeOutcome(
        ok=False,
        error_category="citation_failed",
        summary_path=None,
        citations_total=citations_total,
        citations_valid=citations_valid,
        prompt_version=PROMPT_VERSION,
        model_revision=model_revision,
        citation_failures=citation_failures,
        dropped_points=dropped_points,
        evidence_bound=True,
        semantic_review=semantic_review,
    )


# ---------------------------------------------------------------------------
# 基件
# ---------------------------------------------------------------------------


def _model_span_line(span: SpanRef) -> str:
    """span → ``[doc:…] 文本`` 行（不展示时间码——定位由程序生成，
    模型看不到时间码就不会抄时间码）。"""
    return f"[doc:{span.doc_id}] {span.text}"


def _batch_lines(lines: list[str], max_span_chars_per_call: int) -> list[list[str]]:
    """按累计字符量分批；单行超限独占一批。"""
    batches: list[list[str]] = []
    current: list[str] = []
    used = 0
    for line in lines:
        if current and used + len(line) > max_span_chars_per_call:
            batches.append(current)
            current, used = [], 0
        current.append(line)
        used += len(line)
    if current:
        batches.append(current)
    return batches


def _cache_key(
    transcript_sha256: str,
    model_component: str,
    generation: str | None = None,
    extraction_rev: int | None = None,
) -> str:
    """摘要缓存键 = sha256(输入全文哈希 ‖ 模型成分 ‖ prompt 版本
    [‖ extraction revision] [‖ 代际])。

    模型成分：provider.caps().model_id；探测式 provider（model_id=None，
    首次 complete 才解析）用 ``"default"`` 占位——同一配置的各次运行键
    一致（生成前后占位相同），服务端换默认模型不会自动失效（校验仍每次
    重跑兜底）；要精确失效就显式传 model_id。

    ``extraction_rev``（R03-T10）：当前 extraction 派生集合的 revision。
    非 None 时追加成分——派生重建（revision 递增）自动失效旧键重新生成；
    **无派生集合的 legacy capture 省略该成分**（键材料与旧实现逐字相同，
    存量 v5 缓存条目不受影响）。

    ``generation``（R02-T08 受控代际标记）：非 None 时追加成分——fresh
    重生成落在**独立的代际键**上，标准键的有效条目原样保留。generation
    为 None 且无 extraction 成分时的键材料与旧实现逐字相同。
    """
    parts = [transcript_sha256, model_component, str(PROMPT_VERSION)]
    if extraction_rev is not None:
        parts.append(f"xrev={extraction_rev}")
    if generation is not None:
        parts.append(f"generation={generation}")
    material = _KEY_SEP.join(parts)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _cache_path(library_root: Path, key: str) -> Path:
    return library_root / "cache" / "summaries" / f"{key}.json"


def _review_to_payload(
    review: SemanticReviewResult | None, item_digest: str | None
) -> dict | None:
    """复核结论 → 缓存条目载荷（机器侧 sidecar；None 保持缺省）。

    ``item_digest``（R03-T10fix P1-3）：复核时条目集 ``(key, claim)`` 的
    sha256 指纹——重放侧校验当前存活要点与存档判定逐条对齐，指纹不符
    （确定性规则演进改变了存活集）即弃用存量判定（不重调、不冒充）。
    """
    if review is None:
        return None
    verdicts = {
        key: {"faithful": v.faithful, "reason": v.reason}
        for key, v in review.verdicts.items()
    }
    return {
        "rev": SEMANTIC_REVIEW_PROMPT_VERSION,
        "status": review.status,
        "model": review.model,
        "note": review.note,
        "verdicts": verdicts,
        "item_digest": item_digest,
    }


def _review_from_payload(doc: object, expected_digest: str | None) -> SemanticReviewResult | None:
    """缓存载荷 → 复核结论；rev 不匹配/形状不符/**指纹不符** → None。

    弃用即弃用：不重调模型（同内容重跑零新调用优先），未复核如实标注。
    指纹校验（P1-3）只在 ``status=="ok"`` 时强制——skipped/unparsed 无
    判定可错位，重放无危害；ok 判定按 ``p{i}`` 索引对齐当前要点，指纹
    不符时旧判定可能挂到错误的要点上（含「已判不忠实要点冒充全部通过」），
    必须挡。"""
    if not isinstance(doc, dict) or doc.get("rev") != SEMANTIC_REVIEW_PROMPT_VERSION:
        return None
    status = doc.get("status")
    if status not in ("ok", "skipped", "unparsed"):
        return None
    model = doc.get("model")
    note = doc.get("note")
    raw = doc.get("verdicts")
    verdicts: dict[str, SemanticVerdict] = {}
    if isinstance(raw, dict):
        for key, entry in raw.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("faithful"), bool):
                return None
            reason = entry.get("reason")
            verdicts[str(key)] = SemanticVerdict(
                faithful=entry["faithful"],
                reason=reason if isinstance(reason, str) else "",
            )
    if status == "ok":
        if not verdicts:
            return None
        if not isinstance(expected_digest, str) or doc.get("item_digest") != expected_digest:
            return None  # 判定集与当前要点不对齐——弃用（不冒充已复核）
    return SemanticReviewResult(
        status=str(status),
        model=model if isinstance(model, str) else None,
        verdicts=verdicts,
        note=note if isinstance(note, str) else "",
    )


def _cache_get(
    library_root: Path, key: str
) -> tuple[str, str | None, object] | None:
    """读摘要缓存 → (模型输出, model_revision, 复核载荷原样)；未命中/
    损坏/版本不符/**verification_failed 标记条目** → None（失败条目不作
    为有效摘要复用，按未命中重新生成——语义归本卡；代际机制归 T08）。

    复核载荷**延迟解析**（R03-T10fix P1-3）：指纹校验需要 bind 之后的
    当前要点集，调用方在拿到 :class:`EvidenceCheck` 后用
    :func:`_review_from_payload` 按指纹解析；条目缺复核字段（旧条目）
    → None（未复核，如实标注，不触发补调——零新调用纪律优先）。"""
    try:
        doc = json.loads(_cache_path(library_root, key).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    if doc.get("schema_version") != SUMMARY_CACHE_SCHEMA_VERSION:
        return None
    if doc.get("prompt_version") != PROMPT_VERSION:
        return None
    if doc.get("verification_failed") is True:
        return None
    summary = doc.get("summary")
    model_revision = doc.get("model_revision")
    if not isinstance(summary, str) or not summary:
        return None
    if not isinstance(model_revision, str):
        model_revision = None
    return summary, model_revision, doc.get("semantic_review")


def _cache_put(
    library_root: Path,
    key: str,
    summary: str,
    model_revision: str | None,
    *,
    verification_failed: bool,
    generation: str | None = None,
    semantic_review: SemanticReviewResult | None = None,
    review_digest: str | None = None,
    input_coverage: dict[str, int] | None = None,
    extraction_rev: int | None = None,
) -> None:
    """原子写摘要缓存（缓存失败不炸主流程——重建成本只是 LLM 重调）。

    verification_failed=True 的条目是失败记录（ forensic 留档 +
    ``_cache_get`` 拒绝复用），重跑会重新生成——确定性的失败输出重跑
    仍会失败，代价权衡见任务报告。

    ``generation``（R02-T08）：fresh 代际条目的溯源标记（键已含代际成分，
    此处冗余记录便于人工核对）。

    ``semantic_review`` / ``review_digest`` / ``input_coverage`` /
    ``extraction_rev``（R03-T10/fix）：复核结论（机器侧 sidecar，要点级
    判定明细）与其条目集指纹（重放对齐护栏）、输入覆盖
    ``{blocks_used,total_blocks,chars}``（契约 §5）与键的 extraction
    revision 成分——同内容重跑零新调用的数据基础。

    ``auto_regenerates``（R02-T08 自动重采样记账）：重写条目时从盘上
    既有条目**原样携带**（本函数绝不重置计数；计数只经
    :func:`bump_auto_regenerates` 递增）。
    """
    path = _cache_path(library_root, key)
    carried = 0
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(existing, dict):
            value = existing.get("auto_regenerates")
            if isinstance(value, int) and value > 0:
                carried = value
    except (OSError, json.JSONDecodeError, ValueError):
        carried = 0
    payload = {
        "schema_version": SUMMARY_CACHE_SCHEMA_VERSION,
        "key": key,
        "summary": summary,
        "model_revision": model_revision,
        "prompt_version": PROMPT_VERSION,
        "verification_failed": verification_failed,
        "auto_regenerates": carried,
        "generation": generation,
        "extraction_rev": extraction_rev,
        "input_coverage": input_coverage,
        "semantic_review": _review_to_payload(semantic_review, review_digest),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    except OSError:
        return


# ---------------------------------------------------------------------------
# 输入（当前集合块 → §8 预算内分层）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SummaryInput:
    """当前集合块的全量视图（分层裁剪前）。"""

    spans: list[SpanRef]
    kinds: tuple[str | None, ...]
    sections: tuple[tuple[str, ...], ...]
    extraction_revision: int | None


def _section_of(raw: object) -> tuple[str, ...]:
    """documents.section 的 JSON 列 → 章节路径元组（NULL/坏 JSON → ()）。"""
    if not isinstance(raw, str) or not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return ()
    if isinstance(parsed, list) and all(isinstance(p, str) for p in parsed):
        return tuple(parsed)
    return ()


def _load_summary_input(conn: sqlite3.Connection, capture_id: str) -> _SummaryInput | None:
    """当前集合全量块（R03-T10 摘要输入的唯一供给入口）。

    - 块来源 = ``service.indexing.summary_input_blocks``（当前 extraction
      集合 + legacy NULL-derivation 行；含 kind/origin/section 元数据）。
      **延迟 import**：service 包 ``__init__`` 链上 orchestrator 反向
      import 本模块，模块级 import 会成环（运行期函数体 import 无环）；
    - extraction revision = 当前 extraction 集合的 revision（无集合 →
      None → 缓存键省略该成分，legacy 键兼容）；单一字面 SQL 直读，
      不经服务层额外封装；
    - 无块 → None（no_transcript）。
    """
    from siftark.service.indexing import summary_input_blocks  # 延迟：避免服务层环

    rows = summary_input_blocks(conn, capture_id)
    if not rows:
        return None
    spans: list[SpanRef] = []
    kinds: list[str | None] = []
    sections: list[tuple[str, ...]] = []
    for row in rows:
        spans.append(
            SpanRef(
                doc_id=row["doc_id"],
                start_ms=row["start_ms"],
                end_ms=row["end_ms"],
                text=row["text"],
                ord=row["ord"],
            )
        )
        kind = row["kind"]
        kinds.append(kind if isinstance(kind, str) else None)
        sections.append(_section_of(row["section"]))
    sql_rev = "SELECT MAX(revision) AS rev FROM derived_sets WHERE capture_id=? AND kind='extraction' AND is_current=1"  # noqa: E501
    rev_row = conn.execute(sql_rev, (capture_id,)).fetchone()
    extraction_rev = rev_row["rev"] if rev_row is not None else None
    return _SummaryInput(
        spans=spans,
        kinds=tuple(kinds),
        sections=tuple(sections),
        extraction_revision=int(extraction_rev) if extraction_rev is not None else None,
    )


def _joined_len(total_chars: int, count: int) -> int:
    """``len("\\n".join(texts))`` 的增量口径（换行 = count-1）。"""
    return total_chars if count <= 1 else total_chars + count - 1


def _select_within_budget(
    inp: _SummaryInput, budget: int
) -> tuple[list[SpanRef], dict[str, int]]:
    """§8 预算内选块：超预算时 heading 块 → 各 section 首块优先，剩余按
    ord 序装满预算；返回 (选中 span（ord 序）, input_coverage)。

    未超预算 = 全量选中（coverage.blocks_used == total_blocks）。单个
    块自身超预算也尽量保留（首块/标题优先序保证结构骨架在场）。

    预算口径 = 模型行（``_model_span_line`` 的 ``[doc:id] `` 前缀计入），
    与 ``_generate`` 分批切割同一把尺——T12 P1-2 教训：按裸文本计预算
    会让占满预算的输入在分批时必然溢出切 ≥2 批，击穿契约 §8 ≤3 次计费；
    ``chars`` 亦按模型行口径如实上报。
    """
    n = len(inp.spans)
    total_chars = sum(len(_model_span_line(s)) for s in inp.spans)
    if n == 0 or _joined_len(total_chars, n) <= budget:
        return list(inp.spans), {
            "blocks_used": n,
            "total_blocks": n,
            "chars": _joined_len(total_chars, n) if n else 0,
        }

    priority: list[int] = []
    seen_sections: set[tuple[str, ...]] = set()
    first_of_section: list[int] = []
    for i, kind in enumerate(inp.kinds):
        if kind == "heading":
            priority.append(i)
        elif inp.sections[i] not in seen_sections:
            seen_sections.add(inp.sections[i])
            first_of_section.append(i)
    chosen = set(priority)
    priority.extend(i for i in first_of_section if i not in chosen)
    chosen = set(priority)
    rest = [i for i in range(n) if i not in chosen]

    selected: list[int] = []
    used_chars = 0
    for i in (*priority, *rest):
        text_len = len(_model_span_line(inp.spans[i]))
        new_count = len(selected) + 1
        if _joined_len(used_chars + text_len, new_count) <= budget or not selected:
            selected.append(i)
            used_chars += text_len

    selected.sort()
    sel_spans = [inp.spans[i] for i in selected]
    return sel_spans, {
        "blocks_used": len(selected),
        "total_blocks": n,
        "chars": _joined_len(used_chars, len(selected)),
    }


def summary_cache_key(
    conn: sqlite3.Connection, capture_id: str, provider: LlmProvider
) -> str | None:
    """指定 capture 的**标准**摘要缓存键（无代际成分）。

    与 :func:`summarize_resource` 对该 capture 的键计算逐字同口径
    （输入选择、拼接、模型成分占位、extraction revision 成分）；无输入
    块 → None（无可摘要对象）。动作层（service/actions）用它定位自动
    重采样预算的记账条目。
    """
    from siftark.summarize.llm import DeepSeekLlmProvider

    if isinstance(provider, DeepSeekLlmProvider):
        from siftark.agent.summary import cache_key

        return cache_key(conn, capture_id, provider)
    inp = _load_summary_input(conn, capture_id)
    if inp is None:
        return None
    selected, _coverage = _select_within_budget(inp, SUMMARY_INPUT_CHAR_BUDGET)
    if not selected:
        return None
    sha = hashlib.sha256("\n".join(s.text for s in selected).encode("utf-8")).hexdigest()
    caps = provider.caps()
    return _cache_key(sha, caps.model_id or "default", None, inp.extraction_revision)


def read_auto_regenerates(library_root: str | Path, key: str) -> int:
    """读标准键条目上已消耗的自动重采样次数（无条目/损坏 → 0）。"""
    try:
        doc = json.loads(_cache_path(Path(library_root), key).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return 0
    if not isinstance(doc, dict):
        return 0
    value = doc.get("auto_regenerates")
    return value if isinstance(value, int) and value > 0 else 0


def bump_auto_regenerates(library_root: str | Path, key: str) -> int:
    """自动重采样计数 +1（读-改-写，保留条目其余字段；幂等键条目级）。

    条目不存在时写最小记账条目（summary 空 + verification_failed=True →
    读取语义等同「无有效摘要」）。返回递增后的计数。缓存 IO 失败时返回
    0（记账失败不炸动作层；代价只是预算可能多放行一次，如实可查）。
    """
    path = _cache_path(Path(library_root), key)
    try:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            doc = None
        if not isinstance(doc, dict):
            doc = {
                "schema_version": SUMMARY_CACHE_SCHEMA_VERSION,
                "key": key,
                "summary": "",
                "model_revision": None,
                "prompt_version": PROMPT_VERSION,
                "verification_failed": True,
                "generation": None,
            }
        current = doc.get("auto_regenerates")
        count = (current if isinstance(current, int) and current > 0 else 0) + 1
        doc["auto_regenerates"] = count
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, (json.dumps(doc, ensure_ascii=False) + "\n").encode("utf-8"))
        return count
    except OSError:
        return 0


def _structural_numbers(check: EvidenceCheck) -> set[str]:
    """渲染文本中程序生成的结构计数（要点数/覆盖数/总数/删除数/段落序/
    输入覆盖数——R03-T10）不是内容数字，从数字警示中剔除。"""
    numbers = {
        str(len(check.bound)),
        str(len({bp.doc_id for bp in check.bound})),
        str(check.spans_total),
        str(len(check.dropped)),
    }
    numbers |= {str(bp.ord) for bp in check.bound if bp.ord is not None}
    if check.input_coverage is not None:
        used, total, chars = check.input_coverage
        numbers |= {str(used), str(total), str(chars)}
    return numbers


# ---------------------------------------------------------------------------
# 受控语义复核接线（R03-T10：同一 provider、单次调用、结论可缓存重放）
# ---------------------------------------------------------------------------


def _review_items(check: EvidenceCheck, spans: list[SpanRef]) -> tuple[ReviewItem, ...]:
    """复核条目：每条存活要点（claim=要点，evidence=所指块邻接窗口文本）
    + 一句话速览（claim=one_line，evidence=存活要点集——速览只能主张
    要点已证实的范围；契约 §5「一句话速览与要点同受约束」）。

    要点键 ``p0/p1/…`` 按存活顺序编号——同一缓存条目（模型输出固定）的
    编号可重放；一句话速览键固定 ``one_line``。
    """
    items: list[ReviewItem] = []
    for i, bp in enumerate(check.bound):
        items.append(
            ReviewItem(
                key=f"p{i}",
                claim=bp.point,
                evidence=window_text(spans, bp.doc_id),
                scope="point_vs_window",
            )
        )
    if check.one_line is not None and check.bound:
        evidence_lines = [
            f"要点{i}：{bp.point}｜引文：{bp.quote}" for i, bp in enumerate(check.bound, 1)
        ]
        items.append(
            ReviewItem(
                key="one_line",
                claim=check.one_line,
                evidence="\n".join(evidence_lines),
                scope="one_line_vs_points",
            )
        )
    return tuple(items)


def _apply_review(
    check: EvidenceCheck, review: SemanticReviewResult | None
) -> EvidenceCheck:
    """把复核结论作用到绑定结果（确定性、可重放）：

    - ``ok``：判不忠实的要点/一句话速览保守删除（DROP_SEMANTIC_REVIEW，
      理由取模型短 reason）；忠实与无判定条目保留；
    - ``skipped``/``unparsed``：**不据此删点也不标已复核**（footprint
      如实记录状态；复核是增强层，不因它失败作废确定性结论）；
    - ``None``（未启用/未到复核环节）：footprint=None（渲染层标「未启用」）。
    """
    if review is None:
        return check
    flagged = 0
    reviewed = len(review.verdicts)
    if review.status == "ok":
        survivors = []
        extra_drops: list[DroppedPoint] = []
        for i, bp in enumerate(check.bound):
            verdict = review.verdicts.get(f"p{i}")
            if verdict is not None and not verdict.faithful:
                flagged += 1
                extra_drops.append(
                    DroppedPoint(
                        reason=DROP_SEMANTIC_REVIEW,
                        detail=f"语义复核判定不忠实（{verdict.reason}）",
                        point_head=bp.point[:20],
                        doc_id=bp.doc_id,
                    )
                )
            else:
                survivors.append(bp)
        one_line = check.one_line
        ol_verdict = review.verdicts.get("one_line")
        if one_line is not None and ol_verdict is not None and not ol_verdict.faithful:
            flagged += 1
            extra_drops.append(
                DroppedPoint(
                    reason=DROP_SEMANTIC_REVIEW,
                    detail=f"一句话速览语义复核不忠实（{ol_verdict.reason}），已省略",
                    point_head=one_line[:20],
                    doc_id=None,
                )
            )
            one_line = None
        check = replace(
            check,
            one_line=one_line,
            bound=tuple(survivors),
            dropped=tuple((*check.dropped, *extra_drops)),
        )
    footprint = SemanticReviewFootprint(
        status=review.status,
        model=review.model,
        reviewed=reviewed,
        flagged=flagged,
        note=review.note,
    )
    return replace(check, semantic_review=footprint)


def _review_items_digest(items: Sequence[ReviewItem]) -> str:
    """复核条目集 ``(key, claim)`` 的 sha256 指纹（重放对齐护栏）。

    claim 全文参与（不是 head——前缀相同的不同要点也会错位）；同一
    模型输出 + 同一代确定性规则 + 同一输入块 → 存活集与指纹逐字稳定。
    """
    material = _KEY_SEP.join(f"{it.key}\x1e{it.claim}" for it in items)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class _CountingProvider:
    """计费调用计数的透传代理（R03-T10fix P1-1）。

    真实 HTTP provider 按实际发出的请求计数：本地预检失败计 0，发出后
    的超时/上游失败仍计入，避免把未知计费误当作没有使用。
    脚本和第三方 provider 保留原保守口径：

    - **成功返回**的 complete 计 1；
    - **LlmError 的尝试**计 1 再上抛（超时/5xx 请求已上路，上游可能已
      实际计费——保守计入；含 ``_generate`` 中途失败时已完成的批次）；
    - **PermissionDenied 不计**（cloud_processing 闸门在发 HTTP 前拦截，
      调用从未上线——「未授权=零云调用」的计数镜像）；
    - 其余异常（编程错误/测试哨兵 AssertionError）原样上抛不计。
    """

    provider_name = "counting"

    def __init__(self, inner: LlmProvider) -> None:
        self._inner = inner
        self.count = 0

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        # Real HTTP providers distinguish preflight denial from an uncertain
        # sent request. Keep scripted/third-party provider counting compatible.
        from siftark.summarize.llm import DeepSeekLlmProvider, OmlxLlmProvider

        actual = isinstance(self._inner, (DeepSeekLlmProvider, OmlxLlmProvider))
        before = self._inner.http_requests if actual else None
        try:
            result = self._inner.complete(system, user, timeout_s=timeout_s)
        except PermissionDenied:
            raise
        except LlmError:
            self.count += self._inner.http_requests - before if actual else 1
            raise
        self.count += self._inner.http_requests - before if actual else 1
        return result

    def caps(self) -> LlmCaps:
        return self._inner.caps()


# ---------------------------------------------------------------------------
# 编排
# ---------------------------------------------------------------------------


def summarize_resource(
    conn: sqlite3.Connection,
    *,
    library_root: str | Path,
    policy: Policy,
    provider: LlmProvider,
    resource_id: str,
    max_span_chars_per_call: int = 12_000,
    capture_id: str | None = None,
    generation: str | None = None,
    semantic_review: bool = True,
    cost_recorder: Callable[[int], None] | None = None,
) -> SummarizeOutcome:
    """对一个资源跑完整摘要管道（见模块 docstring）。

    :param policy: 预留参数（与 asr 编排签名对齐；本地 LLM 无授权闸门，
        当前未用——D7 语义见 llm.py docstring）
    :param capture_id: R02-T08 起可显式指定 capture（regenerate_summary
        按 capture 精确动作）；缺省 None = 该资源最新 capture（既有语义
        逐字不变）。指定值必须属于该资源，否则 ValueError（调用方编程
        错误，不折算成 no_transcript 假结果）。
    :param generation: R02-T08 受控代际标记（fresh 重生成用）：非 None
        时缓存键追加代际成分——本次绕过标准键读写，标准键上的有效/失败
        条目原样保留；每次 fresh 由动作层生成新代际值，保证「仅绕过
        一次」。缺省 None = 标准键路径（T09 语义逐字不变）。
    :param semantic_review: R03-T10 受控语义复核开关（默认开）。复核用
        **同一 provider**（绝不引入第二模型/本地兜底）；未授权
        cloud_processing / provider 失败 → 跳过并如实标注
        （``Outcome.semantic_review="skipped"``），确定性结论保留。
        缓存命中的条目携带复核结论时确定性重放（零新调用）。
    :param cost_recorder: R03-T10 计费回调（如 ``lambda n: queue.record_cost(
        job_id, n)``——jobs.cost_calls 走 T02 既有机制，接线归调用方）。
        本次运行有计费调用（>0）时以总数调用一次——**含失败/作废路径**
        （fix P1-1：失败重试反复走作废路径，漏计会静默穿透预算）；计数
        口径=实际发生/尝试的调用（PermissionDenied 闸门前拦截不计）。
    :raises siftark.summarize.llm.LlmError: 意外路径（complete 的
        LlmError 已捕获并转为失败 Outcome）
    """
    from siftark.summarize.llm import DeepSeekLlmProvider

    if isinstance(provider, DeepSeekLlmProvider):
        from siftark.agent.summary import summarize_with_agent

        return summarize_with_agent(
            conn, library_root=Path(library_root), policy=policy, provider=provider,
            resource_id=resource_id, capture_id=capture_id, generation=generation,
            cost_recorder=cost_recorder,
        )
    root = Path(library_root)

    if capture_id is None:
        capture = conn.execute(
            "SELECT capture_id FROM captures WHERE resource_id = ? "
            "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
            (resource_id,),
        ).fetchone()
        if capture is None:
            return failed_summary("no_transcript")
        target_capture_id: str = capture["capture_id"]
    else:
        row = conn.execute(
            "SELECT capture_id FROM captures WHERE capture_id = ? AND resource_id = ?",
            (capture_id, resource_id),
        ).fetchone()
        if row is None:
            msg = f"capture {capture_id!r} 不存在或不属于资源 {resource_id!r}"
            raise ValueError(msg)
        target_capture_id = capture_id

    inp = _load_summary_input(conn, target_capture_id)
    if inp is None:
        # 没有正文块就没有摘要（不拿标题凑）；有 capture 无块 = 未深读/未写块
        return failed_summary("no_transcript")

    spans, coverage = _select_within_budget(inp, SUMMARY_INPUT_CHAR_BUDGET)
    if not spans:
        return failed_summary("no_transcript")
    coverage_tuple = (
        coverage["blocks_used"],
        coverage["total_blocks"],
        coverage["chars"],
    )

    template = (
        TEMPLATE_VIDEO
        if any(s.start_ms is not None and s.end_ms is not None for s in spans)
        else TEMPLATE_ARTICLE
    )

    transcript_sha = hashlib.sha256(
        "\n".join(s.text for s in spans).encode("utf-8")
    ).hexdigest()
    caps = provider.caps()
    key = _cache_key(
        transcript_sha, caps.model_id or "default", generation, inp.extraction_revision
    )

    counting = _CountingProvider(provider)

    def _exit(outcome: SummarizeOutcome) -> SummarizeOutcome:
        """统一出口（P1-1②）：计费计数落 Outcome + recorder——含失败/
        作废/落库失败路径，已发生的真实付费调用必须落账（失败重试恰
        反复走此路径，漏计会让预算被静默穿透）。缓存命中 count=0 →
        不触发 recorder（零新调用）。"""
        total = counting.count
        if cost_recorder is not None and total > 0:
            cost_recorder(total)
        return outcome if outcome.cost_calls == total else replace(outcome, cost_calls=total)

    cached = _cache_get(root, key)
    cached_review_payload: object = None
    if cached is not None:
        model_output, model_revision, cached_review_payload = cached
        skipped_low_value = 0
    else:
        try:
            model_output, model_revision, skipped_low_value = _generate(
                counting,
                spans,
                template=template,
                max_span_chars_per_call=max_span_chars_per_call,
                policy=policy,
                library_root=Path(root),
            )
        except LlmError as exc:
            # 脱敏异常如实转失败 Outcome（类别已封闭，消息零 key/响应体）；
            # 中途已完成的调用照常落账（P1-1③——失败重试路径不得漏计）
            return _exit(failed_summary(exc.category))
        if not model_output.strip():
            return _exit(failed_summary("empty_completion", model_revision=model_revision))

    def _put_cache(
        *,
        verification_failed: bool,
        review: SemanticReviewResult | None,
        review_digest: str | None = None,
    ) -> None:
        _cache_put(
            root, key, model_output, model_revision,
            verification_failed=verification_failed, generation=generation,
            semantic_review=review, review_digest=review_digest,
            input_coverage=coverage,
            extraction_rev=inp.extraction_revision,
        )

    # ------------------------------------------------- 解析 + 证据绑定（必跑）
    parsed = parse_model_output(model_output)
    if parsed is None:
        _put_cache(verification_failed=True, review=None)
        return _exit(
            _void(
                citations_total=0,
                citations_valid=0,
                model_revision=model_revision,
                citation_failures=(
                    "structured output unparseable（模型输出无法解析为结构化要点——保守作废）",
                ),
            )
        )
    if not parsed.points:
        _put_cache(verification_failed=True, review=None)
        return _exit(
            _void(
                citations_total=0,
                citations_valid=0,
                model_revision=model_revision,
                citation_failures=(
                    "model returned zero points（零要点=证据不足，保守作废）",
                ),
            )
        )

    check = bind_evidence(parsed, spans, template=template)
    check = replace(check, input_coverage=coverage_tuple)

    # --------------------------------------- 受控语义复核（R03-T10，默认开）
    review_items = _review_items(check, spans)
    review_digest = _review_items_digest(review_items)
    review_result: SemanticReviewResult | None = None
    if semantic_review and review_items:
        # 指纹护栏（P1-3）：存档 ok 判定须与当前存活条目集逐条对齐
        # （(key, claim) 全文指纹），不符即弃用——旧判定按 p{i} 索引重放
        # 会挂错要点（含已判不忠实要点冒充通过），绝不冒充已复核。
        cached_review = (
            _review_from_payload(cached_review_payload, review_digest)
            if cached_review_payload is not None
            else None
        )
        if cached_review is not None:
            # 缓存携带的复核结论：确定性重放（零新调用）
            review_result = cached_review
        elif cached is not None:
            # 命中的是**无可用复核记录**的条目（旧条目缺字段 / rev 或指纹
            # 不符）：如实标 skipped（不补调——同内容重跑零新调用纪律
            # 优先；未复核不冒充已复核）
            note = (
                "复核结论与当前要点指纹不匹配（已弃用，未补调）"
                if cached_review_payload is not None
                else "缓存条目无复核记录（未补调）"
            )
            review_result = SemanticReviewResult(
                status="skipped",
                model=None,
                verdicts={},
                note=note,
            )
        else:
            # 经计数代理发起：PermissionDenied（闸门前拦截）不计费，
            # 实际调用（含 LlmError 尝试）按代理口径计数（P1-1①）
            review_result = run_semantic_review(counting, review_items)
    check = _apply_review(check, review_result)

    dropped_strs = tuple(f"[{d.reason}] {d.detail}" for d in check.dropped)
    if not check.bound:
        # 全部要点被删（含复核判不忠实）→ 整篇作废（保守失败）：不落任何
        # 正式文件。复核结论仍入缓存（同一模型输出重跑结论一致，免重调）。
        _put_cache(verification_failed=True, review=review_result, review_digest=review_digest)
        return _exit(
            _void(
                citations_total=len(parsed.points),
                citations_valid=0,
                model_revision=model_revision,
                citation_failures=dropped_strs,
                dropped_points=dropped_strs,
                semantic_review=review_result.status if review_result else None,
            )
        )

    rendered = render_summary(check)

    # --------------------------------------- 旧三类标记校验（第二层防御，必跑）
    legacy = check_citations(rendered, spans)
    if legacy.citations_total < 1 or not legacy.ok:
        _put_cache(verification_failed=True, review=review_result, review_digest=review_digest)
        failures = legacy.failures
        if legacy.citations_total < 1:
            failures = ("zero citations（渲染结果未含任何时间码/引文块）",)
        return _exit(
            _void(
                citations_total=legacy.citations_total,
                citations_valid=legacy.citations_valid,
                model_revision=model_revision,
                citation_failures=tuple(failures),
                dropped_points=dropped_strs,
                semantic_review=review_result.status if review_result else None,
            )
        )

    # 成功：缓存条目标记为有效（覆盖此前可能的失败标记——例如 span 时间
    # 戳变化后同输出重新通过了绑定）
    _put_cache(verification_failed=False, review=review_result, review_digest=review_digest)

    structural = _structural_numbers(check)
    warnings = tuple(w for w in legacy.number_warnings if w not in structural)

    # ------------------------------------------------------------- 落库
    outcome = persist_summary(
        conn,
        root,
        resource_id=resource_id,
        capture_id=target_capture_id,
        summary_text=rendered,
        model_revision=model_revision,
        check=legacy,
        dropped_points=dropped_strs,
        number_warnings=warnings,
        extraction_rev=inp.extraction_revision,
        generation=generation,
    )
    if not outcome.ok:
        return _exit(outcome)
    return _exit(
        replace(
            outcome,
            semantic_review=review_result.status if review_result else None,
            input_coverage=coverage_tuple,
            skipped_low_value_segments=skipped_low_value,
        )
    )


def _prescreen_spans_with_local_decision(
    policy: Any,
    library_root: Path,
    spans: list[SpanRef],
) -> tuple[list[SpanRef], int]:
    """R12 D6：本地决策模型对span做"是否值得送云端摘要"预筛。

    满足以下**全部**条件才落地"跳过"：
    - policy 开启且本地服务可达（否则原表返回）
    - 模型对单条 span 返回高置信 P(worth)=false
    其余情况（含模型低置信、HTTP 异常、超时、enabled=False、span 空）一律不跳过，
    防止"该拦的被误放行""该进云的被误省略"。
    """
    try:
        ldm = policy.local_decision_model if policy else None
    except AttributeError:
        ldm = None
    if ldm is None or not ldm.enabled:
        return list(spans), 0
    try:
        from siftark.decision import DecisionClientError, LocalDecisionClient
        client = LocalDecisionClient(ldm, library_root=library_root, scenario="summarize_prescreen")
    except Exception:
        return list(spans), 0

    instructions = (
        "这段内容是否含有值得保留的实质信息（技术细节、数据、参数、观点、"
        "解决方案、叙事进展、历史事件、实用知识、概念定义），而不是口头过渡、"
        "闲聊客套、引导姿态？"
    )
    non_empty_indices = [i for i, span in enumerate(spans) if span.text.strip()]
    if not non_empty_indices:
        return list(spans), 0

    def _check_one(idx: int) -> tuple[int, bool]:
        try:
            p_true, _conf, _lat, automatable = client.noul(
                state=spans[idx].text,
                question_id="worth_summarizing",
                instructions=instructions,
            )
        except DecisionClientError:
            return idx, False
        return idx, bool(automatable and p_true < 0.5)

    skip_flags: dict[int, bool] = {}
    if len(non_empty_indices) == 1:
        idx, should_skip = _check_one(non_empty_indices[0])
        skip_flags[idx] = should_skip
    else:
        from concurrent.futures import ThreadPoolExecutor

        max_workers = min(8, len(non_empty_indices))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for idx, should_skip in pool.map(_check_one, non_empty_indices):
                skip_flags[idx] = should_skip

    kept: list[SpanRef] = []
    skipped = 0
    for i, span in enumerate(spans):
        if skip_flags.get(i, False):
            skipped += 1
        else:
            kept.append(span)
    return kept, skipped


#: 1-batch short-article char ceiling for collapsing extract+integrate into one call.
_SHORT_ARTICLE_COLLAPSE_CHARS = 12_000


def _extract_is_complete(raw: str) -> bool:
    """Return True when a single-batch extract already produced valid structured JSON."""
    parsed = parse_model_output(raw)
    return parsed is not None and bool(parsed.one_line) and bool(parsed.points)


def _generate(
    provider: LlmProvider,
    spans: list[SpanRef],
    *,
    template: str,
    max_span_chars_per_call: int,
    policy: Any = None,
    library_root: Path | None = None,
) -> tuple[str, str | None, int]:
    """两段链生成（分批结构化提取 → 整合；单批短文提取已完整时跳过冗余整合）。

    返回 (最终模型输出 JSON, 解析后的模型 ID, skipped_low_value_count)。
    LlmError 向上传播由编排层归类。中间提取块不缓存（与旧管道口径一致，
    只缓存最终输出）。

    R12 D6：``policy.local_decision_model.enabled=True`` 且 ``library_root``
    非空时，对每条 span 走本地决策模型预筛；高置信 P(worth)=false 的 span在进
    云端前跳过；skipped 计数返回给调用方，由它在 SummarizeOutcome 里如实标注。
    未开启 / 模型不可达 / 低置信：本函数行为与旧实现**完全一致**。
    """
    skipped_low_value = 0
    if library_root is not None:
        spans, skipped_low_value = _prescreen_spans_with_local_decision(
            policy, library_root, spans
        )

    lines = [_model_span_line(s) for s in spans]
    batches = _batch_lines(lines, max_span_chars_per_call)
    extract_system = VIDEO_EXTRACT_SYSTEM if template == TEMPLATE_VIDEO else ARTICLE_EXTRACT_SYSTEM
    extracts: list[str] = []
    for batch in batches:
        extracts.append(
            provider.complete(extract_system, segment_extract_prompt(batch, template))
        )
    collapse_limit = min(_SHORT_ARTICLE_COLLAPSE_CHARS, max_span_chars_per_call)
    if (
        template == TEMPLATE_ARTICLE
        and len(batches) == 1
        and sum(len(s.text) for s in spans) <= collapse_limit
        and _extract_is_complete(extracts[0])
    ):
        return extracts[0], provider.caps().model_id, skipped_low_value
    final = provider.complete(INTEGRATE_SYSTEM, integrate_prompt(extracts, template))
    return final, provider.caps().model_id, skipped_low_value
