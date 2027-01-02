"""引用式问答管道（任务卡 P3-5，设计依据核验报告 §10.3 + D7）。

「先定位来源，再读证据，结论附本地资料 ID 与原文位置」：

1. **检索**：:func:`~siftark.search.retrieval.search_scoped`（R03-T08
   统一出口；问题本身即查询，keyword 三通道 + 可选向量融合复用 P3-2/P3-4
   全部纪律；**默认范围 = 排除软移除、仅当前集合**——与搜索/CLI/UI/MCP
   同一 SearchScope，QA 证据绝不来自已移除资源，V13）；
2. **证据收集**：融合序 top 命中（每资源 ≤2、总量 ``limit_spans``）逐
   span 读全文（read_span 通道：单 span 按需读取，不吐整篇），每段截断
   ≤:data:`MAX_SPAN_CHARS`（800）并注明截断；元数据命中（标题/标签，
   doc_id=None）不造 span（P3-2 语义沿用），不能作为问答证据；
3. **回答生成**：``llm=None`` → 只返回结构化证据包不生成回答（D7 形态：
   服务工具不回吐整篇正文，会话模型自己按 span 组织回答）；有 llm →
   单次 ``complete(system, user)``，prompt 版本常量
   :data:`ASK_PROMPT_VERSION` 进 :class:`AskOutcome`（未来入库用）；
4. **引用校验（两层，R02-T09 收紧）**：①``[来源N]`` 越界检查（N 必须
   ∈ [1, len(evidence)]）；②**证据一致性**（与摘要共用
   :func:`~siftark.summarize.evidence.answer_evidence_failures` 同一
   套程序化比对核心——无旁路）：回答里的引文块必须能在证据文本中找到、
   阿拉伯数字（含千分位/小数/%/量级/货币/日期；证据侧含汉字数字互认）
   必须出现在证据并集——数字翻转或编造引文即 answer 作废（None）+
   ``error_category='evidence_inconsistent'``，证据包仍返回。交互即时性
   不改变忠实性门槛：不因「引文标记在界内」通过内容不一致的回答。

**零联网铁律（§10.3）**：「我以前存过什么」默认只查本地库，不静默联网
补答——本模块代码层无任何外呼路径（不引入任何 HTTP 客户端库，见
tests/qa 的源码级断言）；llm 参数是调用方注入的
:class:`~siftark.summarize.llm.LlmProvider`（唯一合法实现
OmlxLlmProvider 是本地回环模型），llm 调用失败也只降级为证据包，绝不
转向网络补答。

矛盾纪律（任务卡 + §10.3）：资料间矛盾时保留各自来源与时间，不合并成
共识——指令逐字写入 :data:`ASK_SYSTEM_PROMPT`（tests 断言关键词）。
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass

from siftark.catalog.evidence import SOURCE_TITLE_SQL, safe_document_text
from siftark.contracts import effective_content_origin
from siftark.search.embeddings import EmbeddingProvider
from siftark.search.hybrid import HybridHit
from siftark.search.retrieval import DEFAULT_SEARCH_LIMIT, ScopedOutcome, search_scoped
from siftark.search.scope import SearchScope
from siftark.summarize.citations import format_citation_timecode
from siftark.summarize.evidence import answer_evidence_failures
from siftark.summarize.llm import LlmError, LlmProvider

__all__ = [
    "ASK_PROMPT_VERSION",
    "MAX_SPAN_CHARS",
    "MAX_SPANS_PER_RESOURCE",
    "ASK_SYSTEM_PROMPT",
    "AskOutcome",
    "EvidenceSpan",
    "ask_library",
    "ask_user_prompt",
    "position_label",
]

#: 问答 prompt 版本（语义变更时递增；进 AskOutcome，未来入库 artifacts 用）。
#: v2（R02-T09）：回答生成后新增证据一致性校验（共用摘要的证据比对核心）。
#: v3（R03-T09）：个人元数据证据（用户笔记/个人命名）入证据包——证据条目
#: 标注「性质=用户观点/个人命名」，system 提示新增第 5 条铁律（用户记录
#: 不得当作来源事实转述；原中文回答要求顺移为第 6 条）。
ASK_PROMPT_VERSION = 3

#: 证据 span 原文字符上限（比检索 snippet 的 200 宽——证据要喂给 LLM 作答；
#: 超长截断并在文本尾部注明，完整原文走 read_source_span）
MAX_SPAN_CHARS = 800

#: 每资源最多取用证据段数（比检索命中的每资源 ≤3 更紧：问答要覆盖面不要单点堆料）
MAX_SPANS_PER_RESOURCE = 2

#: 引用标记 [来源N] 的解析正则（与 ASK_SYSTEM_PROMPT 的指令格式锁步）
_CITATION_RE = re.compile(r"\[来源(\d+)\]")

#: 截断注记模板（嵌入 span.text 尾部；注明完整原文的读取通道）
_TRUNCATION_NOTE = (
    "……（截断：原文共 {n} 字符，超出 {limit} 上限；完整内容用 read_source_span 读取）"
)

#: 引用式问答的 system 提示（忠实铁律 + 矛盾并列不合并 + 中文回答）。
#: v1：每条结论标 [来源N]；矛盾并列；证据不足明说；禁外部知识。
#: v3（R03-T09）：个人元数据证据的性质标注铁律（用户观点/个人命名）。
ASK_SYSTEM_PROMPT = """\
你是本地资料库的忠实问答助手。回答铁律：
1. 只能使用下方给出的编号证据中的信息；禁止使用任何外部知识、常识、记忆或联网补充。
2. 每条结论末尾必须标注引用标记 [来源N]，N 是证据编号（如 [来源1]、[来源2]）。
3. 证据之间出现矛盾时，必须并列呈现各自的说法，并分别标注来源与位置（时间码或段落号），
   不合并成共识，不擅自裁决谁对谁错。
4. 证据不足以回答问题时，直接说明「证据不足」，禁止编造、猜测或补全。
5. 证据条目标注「性质=用户观点」（你的笔记）或「性质=个人命名」（你的个人标题）时，
   这是用户自己的记录而非来源正文：引用时必须注明其性质（如「据你的笔记…」「你将其
   命名为…」），不得当作来源事实转述。
6. 回答使用中文。"""


def _truncate(text: str) -> str:
    """span 原文截断到 MAX_SPAN_CHARS 并注明（不注明就是冒充全文）。"""
    if len(text) <= MAX_SPAN_CHARS:
        return text
    note = _TRUNCATION_NOTE.format(n=len(text), limit=MAX_SPAN_CHARS)
    return text[:MAX_SPAN_CHARS] + note


@dataclass(frozen=True)
class EvidenceSpan:
    """一条问答证据：定位元数据 + span 原文（read_span 通道读取）。

    - ``start_ms``/``end_ms``：视频片段定位（转写 span 有值）；文章 span
      为 None，用 ``ord``（段落序）定位——两者必居其一（都无则 '-'）；
    - ``text``：span 原文，超 :data:`MAX_SPAN_CHARS` 截断并在尾部注明；
    - ``score``/``channels``：来自检索命中（通道口径分，只表达本轮查询内
      的相对排序，不是绝对相关度——口径见 search.keyword/hybrid docstring）；
    - ``origin``：契约 §2.2 来源类别（R03-T09）。正文=documents.origin
      （旧行 NULL=source）；``user_note``=用户笔记（doc_id=note_id，text
      为笔记全文）；``user_title``=个人命名（doc_id=resource_id，text 为
      title_override 值）——这两类是用户自己的记录，prompt 与 position_label
      均标注「用户观点/个人命名」，不与来源正文混淆。
    """

    doc_id: str
    resource_id: str
    title: str | None
    platform: str | None
    content_type: str | None
    start_ms: int | None
    end_ms: int | None
    ord: int | None
    text: str
    score: float | None
    channels: tuple[str, ...]
    origin: str = "source"
    capture_id: str | None = None
    section: tuple[str, ...] = ()


@dataclass(frozen=True)
class AskOutcome:
    """引用式问答结果：证据包永远诚实返回，answer 可作废。

    - ``answer_md``：回答（Markdown）；None = 未生成（零命中 / 未配置
      LLM / 引用越界作废 / LLM 调用失败）；
    - ``evidence``：证据 span 元组（融合序；回答里 [来源N] 的 N 即
      1 基序号）；
    - ``error_category``：None（正常）| 'citation_out_of_range'（引用越界
      作废）| 'evidence_inconsistent'（数字/引文与证据不一致作废，R02-T09）
      | LLM 失败类别（LlmError.category：timeout/upstream_error/…
      ——LLM 失败时证据包仍返回，不折算成异常炸掉问答）；
    - ``prompt_version``：:data:`ASK_PROMPT_VERSION`（未来入库用）；
    - ``mode``：检索通道注记（search_hybrid 的 mode；service 层可追加
      llm 状态后缀，见 orchestrator.ask）。
    """

    question: str
    answer_md: str | None
    evidence: tuple[EvidenceSpan, ...]
    error_category: str | None
    next_action: str
    prompt_version: int = ASK_PROMPT_VERSION
    mode: str | None = None


#: 零命中下一步文案（§10.3：只查本地库，不联网补答——文案本身也要说清）
NO_HIT_ACTION = (
    "本地库无命中：换个说法试试，或确认已 capture/reindex"
    "（向量未建时语义问法受限）。本工具只查本地库，不联网补答。"
)

#: 命中但全是元数据（标题/标签命中不造 span，P3-2 语义沿用）
METADATA_ONLY_ACTION = (
    "命中仅为标题/作者/标签等元数据，没有正文 span 可作证据："
    "换正文关键词重问，或先完成 capture / reindex。"
)

#: 证据包模式（llm=None，D7：会话模型自己按证据包组织回答）
NO_LLM_ACTION = (
    "未配置 LLM：证据包如下，可交给会话模型组织回答"
    "（D7：证据按需取用，完整 span 走 read_source_span）。"
)

#: 回答生成成功
ANSWERED_ACTION = (
    "回答基于本地证据生成；[来源N] 对应证据编号，完整原文经 read_source_span 读取，可自行核验。"
)

#: 引用越界作废
CITATION_OUT_OF_RANGE_ACTION = (
    "回答作废：引用标记越界（[来源N] 超出证据数量）。证据包仍有效，可重试或换问法。"
)

#: 证据不一致作废（R02-T09：与摘要共用校验核心，无旁路）
EVIDENCE_INCONSISTENT_ACTION = (
    "回答作废：内容与证据不一致（数字/单位/日期不在证据中，或引文块无法在证据中"
    "找到）。证据包仍有效——数字翻转与编造引文不因引用标记在界内而通过；"
    "可重试或换问法。"
)


def _llm_failed_action(category: str) -> str:
    """LLM 调用失败的下一步文案（如实报类别，证据包不受影响）。"""
    return f"回答生成失败（{category}）：证据包仍有效；检查本地 LLM 服务后重试，或直接使用证据包。"


# ---------------------------------------------------------------------------
# 证据收集
# ---------------------------------------------------------------------------

#: span 全文读取（read_span 通道同款 JOIN；批量 IN 查询；origin 供证据
#: 来源标注——旧行 NULL=source）
_SPAN_SQL = f"""
SELECT d.doc_id, d.capture_id, d.text, d.ord, d.start_ms, d.end_ms, d.origin,
       d.meta, d.kind, d.derivation_id, d.section,
       r.resource_id, {SOURCE_TITLE_SQL} AS title, r.platform, r.content_type
FROM documents d
JOIN captures c ON c.capture_id = d.capture_id
JOIN resources r ON r.resource_id = c.resource_id
WHERE d.doc_id IN ({{placeholders}})
"""


def _parse_section(raw: object) -> tuple[str, ...]:
    if isinstance(raw, (list, tuple)):
        return tuple(str(p) for p in raw if isinstance(p, str) and p)
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
        except ValueError:
            return ()
        if isinstance(loaded, list):
            return tuple(str(p) for p in loaded if isinstance(p, str) and p)
    return ()

#: 个人元数据证据的全文回读（R03-T09）：user_note 命中按 note_id 取笔记
#: 全文（限定 active 用户行——agent 建议/已拒绝行不作证据）；user_title
#: 命中按 resource_id 取 title_override 当前值
_NOTE_BODY_SQL = (
    "SELECT body FROM user_notes"
    " WHERE note_id = ? AND kind = 'note' AND author = 'user' AND status = 'active'"
)
_TITLE_OVERRIDE_SQL = "SELECT title_override FROM resource_user_state WHERE resource_id = ?"

#: 可作证据的个人元数据通道（来源元数据命中——标题/作者/标签/日期——
#: 仍不造 span：P3-2 语义不变，纯来源元数据命中走 METADATA_ONLY_ACTION）
_USER_EVIDENCE_CHANNELS: frozenset[str] = frozenset({"user_note", "user_title"})


def _sanitize_evidence_text(value: str) -> str:
    # Lazy import avoids package __init__ cycle: export.__init__ -> service -> qa.
    from siftark.export.public_text import sanitize_urls_in_text

    return sanitize_urls_in_text(value)


def _sanitize_opt_title(value: str | None) -> str | None:
    if not isinstance(value, str) or not value:
        return value
    return _sanitize_evidence_text(value)


def _user_evidence_span(conn: sqlite3.Connection, hit: HybridHit) -> EvidenceSpan | None:
    """个人元数据命中 → 证据 span（笔记=全文回读；个人命名=覆盖值）。

    ``doc_id``：user_note → note_id（user_notes 行定位）；user_title →
    resource_id（title_override 是资源级单值列，无行 id）。行被并发删除/
    覆盖为空 → None（该命中无证据可用，防御性跳过）。
    """
    if hit.channel == "user_note":
        row = conn.execute(_NOTE_BODY_SQL, (hit.locator,)).fetchone()
        if row is None:
            return None
        return EvidenceSpan(
            doc_id=str(hit.locator),
            resource_id=hit.resource_id,
            title=_sanitize_opt_title(hit.title),
            platform=hit.platform,
            content_type=hit.content_type,
            start_ms=None,
            end_ms=None,
            ord=None,
            text=_truncate(_sanitize_evidence_text(str(row["body"]))),
            score=hit.score,
            channels=tuple(hit.channels),
            origin="user_note",
            capture_id=hit.capture_id,
        )
    row = conn.execute(_TITLE_OVERRIDE_SQL, (hit.resource_id,)).fetchone()
    if row is None or row["title_override"] is None:
        return None
    return EvidenceSpan(
        doc_id=hit.resource_id,
        resource_id=hit.resource_id,
        title=_sanitize_opt_title(hit.title),
        platform=hit.platform,
        content_type=hit.content_type,
        start_ms=None,
        end_ms=None,
        ord=None,
        text=_truncate(_sanitize_evidence_text(str(row["title_override"]))),
        score=hit.score,
        channels=tuple(hit.channels),
        origin="user_title",
        capture_id=hit.capture_id,
    )


def _collect_evidence(
    conn: sqlite3.Connection, hits: tuple[HybridHit, ...], *, limit_spans: int
) -> tuple[EvidenceSpan, ...]:
    """融合序 top 命中 → 证据 span（每资源 ≤:data:`MAX_SPANS_PER_RESOURCE`、
    总量 ≤ ``limit_spans``）。

    正文命中（doc_id≠None）批量读 documents；个人元数据命中（channel∈
    {user_note, user_title}）合成用户证据（R03-T09：笔记/个人命名可作证据，
    origin 标注其性质）；来源元数据命中（doc_id=None 且非用户通道）跳过
    ——标题命中不造 span（P3-2）。
    """
    selected: list[HybridHit] = []
    per_resource: dict[str, int] = {}
    for hit in hits:
        if len(selected) >= limit_spans:
            break
        is_user_evidence = hit.channel in _USER_EVIDENCE_CHANNELS
        if hit.doc_id is None and not is_user_evidence:
            continue  # 来源元数据命中不造 span（P3-2）；总量到顶即停
        if per_resource.get(hit.resource_id, 0) >= MAX_SPANS_PER_RESOURCE:
            continue
        per_resource[hit.resource_id] = per_resource.get(hit.resource_id, 0) + 1
        selected.append(hit)
    if not selected:
        return ()

    doc_ids = [str(hit.doc_id) for hit in selected if hit.doc_id is not None]
    placeholders = ",".join("?" * len(doc_ids))
    rows = (
        {
            str(row["doc_id"]): row
            for row in conn.execute(_SPAN_SQL.format(placeholders=placeholders), doc_ids)
        }
        if doc_ids
        else {}
    )
    evidence: list[EvidenceSpan] = []
    for hit in selected:  # 保持融合序（回答里 [来源1] 是最强命中）
        if hit.channel in _USER_EVIDENCE_CHANNELS:
            span = _user_evidence_span(conn, hit)
            if span is not None:
                evidence.append(span)
            continue
        row = rows.get(str(hit.doc_id))
        if row is None:  # 防御：documents 行被并发删除 → 该命中无证据可用
            continue
        evidence.append(
            EvidenceSpan(
                doc_id=row["doc_id"],
                resource_id=row["resource_id"],
                title=_sanitize_opt_title(row["title"]),
                platform=row["platform"],
                content_type=row["content_type"],
                start_ms=row["start_ms"],
                end_ms=row["end_ms"],
                ord=row["ord"],
                text=_truncate(safe_document_text(conn, row)),
                score=hit.score,
                channels=tuple(hit.channels),
                origin=effective_content_origin(row["origin"]),
                capture_id=row["capture_id"],
                section=_parse_section(row["section"]),
            )
        )
    return tuple(evidence)


# ---------------------------------------------------------------------------
# 回答生成 + 引用校验
# ---------------------------------------------------------------------------


def position_label(span: EvidenceSpan) -> str:
    """证据位置的人读标签：个人元数据 → 用户笔记/个人命名；视频 → 时间码
    区间；文章 → 段落序；否则 '-'。

    CLI 与 MCP 共用（§10.3：结论附「原文位置」；R03-T09：用户自己的记录
    以性质标注，不与来源正文位置混淆）。
    """
    if span.origin == "user_note":
        return "用户笔记"
    if span.origin == "user_title":
        return "个人命名"
    if span.start_ms is not None:
        start = format_citation_timecode(span.start_ms)
        if span.end_ms is not None:
            return f"{start}-{format_citation_timecode(span.end_ms)}"
        return start
    if span.ord is not None:
        return f"段落 {span.ord}"
    return "-"


def _origin_note(span: EvidenceSpan) -> str:
    """证据性质注记（R03-T09）：用户自己的记录在 prompt 里显式标注，
    LLM 按第 5 条铁律注明性质（用户观点/个人命名），不当作来源事实。"""
    if span.origin == "user_note":
        return "，性质=用户观点（你的笔记，非来源正文）"
    if span.origin == "user_title":
        return "，性质=个人命名（你的个人标题，非来源正文）"
    return ""


def ask_user_prompt(question: str, evidence: tuple[EvidenceSpan, ...]) -> str:
    """user 提示：问题 + 编号证据全文（纯函数：只嵌入调用方给定内容）。"""
    safe_question = _sanitize_evidence_text(question)
    lines = [f"问题：{safe_question}", "", "证据列表（引用标记 [来源N] 的 N 即下列编号）："]
    for index, span in enumerate(evidence, start=1):
        header = (
            f"[来源{index}] {span.title or '(无标题)'}"
            f"（平台={span.platform or '-'}，位置={position_label(span)}，"
            f"resource_id={span.resource_id}，doc_id={span.doc_id}{_origin_note(span)}）"
        )
        lines.append(f"---- {header} ----")
        lines.append(span.text)
    lines.append("==== 证据结束 ====")
    lines.append("请只依据上述证据回答问题，遵守 system 提示的全部铁律。")
    return "\n".join(lines)


def _citations_in_range(answer_md: str, evidence_count: int) -> bool:
    """轻量引用校验：answer 里所有 [来源N] 的 N ∈ [1, len(evidence)]。"""
    return all(1 <= int(marker) <= evidence_count for marker in _CITATION_RE.findall(answer_md))


_SALIENT_ZH_STOP_PHRASES = (
    "请问一下", "请问", "告诉我", "说明一下", "介绍一下", "查一下", "找一下", "帮我",
    "什么是", "是什么", "是不是", "怎么会", "怎么样", "怎么做", "怎么", "如何",
    "为什么", "为何", "到底", "究竟", "之前", "以前", "刚才", "最近",
    "有没有", "有哪些", "哪些", "哪个", "哪里", "是否", "能否", "可以",
    "具体", "关于", "相关", "里面", "其中", "以及", "或者", "还是", "但是",
    "收藏的", "记录的", "提到的", "说过", "说的", "写了", "写的",
    "资料", "文章", "视频", "笔记", "内容", "问题", "意思",
)
_SALIENT_EN_STOPWORDS = frozenset(
    {
        "what", "how", "why", "when", "where", "who", "which", "whose",
        "is", "are", "was", "were", "be", "been", "being",
        "do", "does", "did", "can", "could", "would", "should", "will", "may", "might",
        "the", "a", "an", "of", "in", "on", "for", "to", "with", "about", "from", "by", "at",
        "and", "or", "but", "not", "if", "so", "as", "than", "that", "this", "these", "those",
        "my", "me", "i", "you", "your", "it", "its", "we", "our", "they", "their",
        "tell", "find", "explain", "describe", "please", "say", "says", "said",
        "article", "video", "note", "notes", "library", "saved",
    }
)
_SALIENT_ZH_SPLIT_RE = re.compile(
    r"[的是了呢吗啊吧呀嘛么在里中和与对把被给向从到就也都还再很最这那我你他她它]+"
)
_SALIENT_PUNCT_RE = re.compile(r"[^\w\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_SALIENT_TOKEN_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._+-]*|[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+"
)


_SALIENT_URL_RE = re.compile(r"https?://\S+", re.I)


def _strip_urls_for_salient(question: str) -> str:
    return _SALIENT_URL_RE.sub(" ", question).strip()


def _extract_salient_keywords(question: str) -> list[str]:
    """Extract salient content keywords from a long conversational question (purely local)."""
    cleaned = _strip_urls_for_salient(question)
    if not cleaned:
        return []
    for phrase in _SALIENT_ZH_STOP_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    cleaned = _SALIENT_PUNCT_RE.sub(" ", cleaned)
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        key = tok.lower()
        if key not in seen:
            seen.add(key)
            candidates.append(tok)

    for raw in _SALIENT_TOKEN_RE.findall(cleaned):
        if raw.isascii():
            if len(raw) >= 2 and raw.lower() not in _SALIENT_EN_STOPWORDS:
                _add(raw)
        else:
            for piece in _SALIENT_ZH_SPLIT_RE.split(raw):
                piece = piece.strip()
                if len(piece) >= 2:
                    _add(piece)
    # Prefer longer, more specific terms first (stable tie-break by original order).
    ranked = sorted(candidates, key=lambda t: (-len(t), candidates.index(t)))
    return ranked[:6]


def _is_long_or_conversational_question(question: str) -> bool:
    """Return True when ``question`` looks like a long or natural-language question
    where literal FTS AND-matching degrades, rather than a short exact-term query."""
    stripped = _strip_urls_for_salient(question)
    if len(stripped) >= 24:
        return True
    if len(stripped) < 12:
        return False
    if any(ch in stripped for ch in ("?", "？", "，", ",", "。", "：", ":")):
        return True
    if any(phrase in stripped for phrase in _SALIENT_ZH_STOP_PHRASES):
        return True
    return len(stripped.split()) >= 4


def _search_with_keyword_fallback(
    conn: sqlite3.Connection,
    question: str,
    scope: SearchScope,
    *,
    limit: int,
    embedder: EmbeddingProvider | None,
) -> ScopedOutcome:
    """Run ``search_scoped`` and fall back to salient keywords on long questions."""
    primary = search_scoped(conn, question, scope, limit=limit, embedder=embedder)
    if primary.hits or not _is_long_or_conversational_question(question):
        return primary
    keywords = _extract_salient_keywords(question)
    if not keywords:
        return primary

    # First try combining the top 2-3 salient keywords together (high precision).
    if len(keywords) >= 2:
        combined = " ".join(keywords[:3])
        if combined != question.strip():
            combined_res = search_scoped(conn, combined, scope, limit=limit, embedder=embedder)
            if combined_res.hits:
                return combined_res

    # Otherwise probe individual salient keywords and merge by multi-keyword overlap + score.
    hit_by_key: dict[tuple[str | None, str, str, str | None], HybridHit] = {}
    hit_counts: dict[tuple[str | None, str, str, str | None], int] = {}
    best_outcome = primary
    for kw in keywords[:4]:
        if kw == question.strip():
            continue
        res = search_scoped(conn, kw, scope, limit=limit, embedder=embedder)
        if not res.hits:
            continue
        if best_outcome is primary:
            best_outcome = res
        for hit in res.hits:
            hkey = (hit.doc_id, hit.resource_id, hit.channel, hit.locator)
            hit_counts[hkey] = hit_counts.get(hkey, 0) + 1
            prev = hit_by_key.get(hkey)
            if prev is None or (hit.score or 0.0) > (prev.score or 0.0):
                hit_by_key[hkey] = hit
    if not hit_by_key:
        return primary
    merged = sorted(
        hit_by_key.items(),
        key=lambda item: (-hit_counts[item[0]], -(item[1].score or 0.0)),
    )
    merged_hits = tuple(hit for _k, hit in merged[:limit])
    return ScopedOutcome(
        hits=merged_hits,
        total=len(merged),
        mode=best_outcome.mode,
        note=best_outcome.note,
    )


def ask_library(
    conn: sqlite3.Connection,
    question: str,
    *,
    embedder: EmbeddingProvider | None = None,
    llm: LlmProvider | None = None,
    limit_spans: int = 8,
    scope: SearchScope | None = None,
) -> AskOutcome:
    """引用式问答主入口：检索 → 证据收集 →（可选）回答生成 → 引用校验。

    :param conn: catalog 连接（row_factory=sqlite3.Row）
    :param question: 用户问题（问题本身即检索查询）
    :param embedder: 向量提供方（None → 检索自动降级纯关键词）
    :param llm: 回答生成模型；None → 证据包模式（D7：不生成 answer_md）
    :param limit_spans: 证据总量上限（每资源 ≤2 在 :func:`_collect_evidence`）
    :param scope: 检索范围；None → :class:`SearchScope` 默认（**排除软移除、
        仅当前集合**，R03-T08/V13：QA 证据与搜索共用同一范围出口
        :func:`~siftark.search.retrieval.search_scoped`，不再绕过范围
        直调混合引擎——证据绝不来自已移除资源）
    :return: :class:`AskOutcome`（evidence 永远诚实返回；answer 可作废）

    零命中 / 纯元数据命中 / LLM 失败 → answer_md=None + 对应 next_action，
    **绝不联网补答**（本函数没有任何网络路径）。
    """
    retrieval = _search_with_keyword_fallback(
        conn,
        question,
        SearchScope() if scope is None else scope,
        limit=max(DEFAULT_SEARCH_LIMIT, limit_spans),
        embedder=embedder,
    )
    safe_question = _sanitize_evidence_text(question)
    if not retrieval.hits:
        return AskOutcome(
            question=safe_question,
            answer_md=None,
            evidence=(),
            error_category=None,
            next_action=NO_HIT_ACTION,
            mode=retrieval.mode,
        )

    evidence = _collect_evidence(conn, retrieval.hits, limit_spans=limit_spans)
    if not evidence:
        # 命中全是元数据（标题/标签）——没有正文 span 可作证据，如实说明
        return AskOutcome(
            question=safe_question,
            answer_md=None,
            evidence=(),
            error_category=None,
            next_action=METADATA_ONLY_ACTION,
            mode=retrieval.mode,
        )

    if llm is None:
        return AskOutcome(
            question=safe_question,
            answer_md=None,
            evidence=evidence,
            error_category=None,
            next_action=NO_LLM_ACTION,
            mode=retrieval.mode,
        )

    try:
        answer_md = llm.complete(ASK_SYSTEM_PROMPT, ask_user_prompt(safe_question, evidence))
    except LlmError as exc:
        # LLM 失败如实降级为证据包（铁律 6：不包装成成功，也不炸掉问答）
        return AskOutcome(
            question=safe_question,
            answer_md=None,
            evidence=evidence,
            error_category=exc.category,
            next_action=_llm_failed_action(exc.category),
            mode=retrieval.mode,
        )

    if not _citations_in_range(answer_md, len(evidence)):
        # 越界引用 = 引用了不存在的证据，同样不诚实：answer 作废，证据包保留
        return AskOutcome(
            question=safe_question,
            answer_md=None,
            evidence=evidence,
            error_category="citation_out_of_range",
            next_action=CITATION_OUT_OF_RANGE_ACTION,
            mode=retrieval.mode,
        )

    if evidence and not _CITATION_RE.findall(answer_md):
        # 零引用下限（R03-T16，hide_evidence 反例）：有证据而回答不带任何
        # [来源N] 标记——「隐藏引用/失败」式回答不可信，answer 作废（证据包
        # 保留；与摘要侧 zero-citations 整版作废同语义）
        return AskOutcome(
            question=safe_question,
            answer_md=None,
            evidence=evidence,
            error_category="citation_out_of_range",
            next_action=(
                "回答未引用任何证据（[来源N] 缺失）已作废；证据包仍可信——"
                "可让模型重答并要求逐点标注来源"
            ),
            mode=retrieval.mode,
        )

    # 证据一致性（R02-T09：与摘要共用 summarize.evidence 的比对核心——
    # 同一套数字/单位/日期/引文校验，问答侧无旁路）。比对对象 = 回答文本 vs
    # 证据 span 文本（即模型实际看到的截断后文本——一致口径）
    failures = answer_evidence_failures(answer_md, [span.text for span in evidence])
    if failures:
        # 内容不一致 = 不因「引用标记在界内」通过：answer 作废，证据包保留
        return AskOutcome(
            question=safe_question,
            answer_md=None,
            evidence=evidence,
            error_category="evidence_inconsistent",
            next_action=EVIDENCE_INCONSISTENT_ACTION,
            mode=retrieval.mode,
        )
    return AskOutcome(
        question=safe_question,
        answer_md=answer_md,
        evidence=evidence,
        error_category=None,
        next_action=ANSWERED_ACTION,
        mode=retrieval.mode,
    )
