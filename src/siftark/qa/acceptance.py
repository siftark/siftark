"""Fixed retrieval acceptance benchmark and offline synthetic fixture.

Provides two layers of verification:

- **Wide acceptance runner (:func:`run_acceptance`)**: runs
  :func:`~siftark.search.hybrid.search_hybrid` against any catalog connection
  for each :class:`AcceptanceCase` and optionally delegates conservative
  verification to ``judge_fn``.
- **Offline precision fixture (:func:`build_acceptance_fixture` +
  :data:`ACCEPTANCE_PRECISION`)**: seeds a self-contained synthetic corpus
  (a local-first SQLite architecture guide, a video lecture transcript, and a
  synonym-retrieval technical essay) so offline tests verify exact keyword,
  LIKE-fallback, timestamped transcript, and vector-synonym retrieval paths.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from siftark.jobs import new_ulid
from siftark.search.embeddings import EmbeddingProvider
from siftark.search.hybrid import HybridHit, search_hybrid
from siftark.search.vecindex import open_vec

__all__ = [
    "VERDICTS",
    "ACCEPTANCE_CASES",
    "ACCEPTANCE_PRECISION",
    "FIXTURE_GUIDE_RES",
    "FIXTURE_TRANSCRIPT_RES",
    "FIXTURE_ESSAY_RES",
    "FIXTURE_TS3_START_MS",
    "TOP_SNIPPET_MAX_CHARS",
    "AcceptanceCase",
    "AcceptanceFixture",
    "AcceptanceReport",
    "CaseResult",
    "build_acceptance_fixture",
    "precision_words",
    "run_acceptance",
]

#: Closed set of verdict values (``miss_ok`` means expected miss and zero hits).
VERDICTS: frozenset[str] = frozenset({"pass", "partial", "fail", "miss_ok"})

#: Optional reviewer hook receiving ``(case, hits)`` and returning a verdict or ``None``.
JudgeFn = Callable[["AcceptanceCase", tuple[HybridHit, ...]], "str | None"]


@dataclass(frozen=True)
class AcceptanceCase:
    """One acceptance query with human hint and automated verdict mode.

    - ``expect_kind='hit'``: ``hit_n > 0`` -> ``pass``, else ``fail``.
    - ``'miss_ok'``: ``hit_n == 0`` -> ``miss_ok``, else ``fail``.
    - ``'partial'``: ``hit_n > 0`` -> ``pass``, ``0`` -> ``partial``.
    """

    case_id: str
    category: str
    query: str
    expect_hint: str
    expect_kind: str


#: Ten canonical retrieval scenarios spanning fuzzy semantic queries, 2-char CJK
#: LIKE fallback, body-only tokens, versions, product identifiers, authors,
#: dates, late-video timestamps, synonyms, and cross-segment questions.
ACCEPTANCE_CASES: tuple[AcceptanceCase, ...] = (
    AcceptanceCase(
        case_id="Q-01",
        category="主题模糊记忆",
        query="那个本地索引架构指南",
        expect_hint="本地索引架构指南文章（标题/正文含「本地索引」「指南」）",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-02",
        category="两字短词",
        query="索引",
        expect_hint="两字中文词走 LIKE 回退通道（trigram 对 2 字 MATCH 静默 0 行），"
        "命中本地索引架构指南文章",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-03",
        category="正文独有术语",
        query="FTS5",
        expect_hint="正文独有组件名，标题不含——命中正文 span 而非标题元数据",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-04",
        category="版本号",
        query="v3.46.1",
        expect_hint="SQLite 版本号；查询分类落 precise 档（关键词命中第一），"
        "命中组件版本清单段",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-05",
        category="产品型号",
        query="Vec0",
        expect_hint="向量模块名（字母数字形态），命中组件清单段落",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-06",
        category="作者",
        query="linus_arch",
        expect_hint="作者 ID，命中作者署名（元数据或正文提及）",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-07",
        category="日期",
        query="2026-05-21",
        expect_hint="文章发布日期（点分/连字符数字形态落 precise 档）",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-08",
        category="视频后半段独有内容",
        query="学术界 普及",
        expect_hint="技术讲座转写第三段（29:40 起）独有词对；命中资源应为"
        "转写资源且 span 时间码 ≥ 1700s",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-09",
        category="同义表达",
        query="本地知识库怎么重构",
        expect_hint="技术随笔《…本地知识库该如何重构？》的同义问法"
        "（怎么↔该如何）——离线层由向量通道召回",
        expect_kind="hit",
    ),
    AcceptanceCase(
        case_id="Q-10",
        category="新旧版本对照",
        query="Agent 教程的第一天讲了什么",
        expect_hint="跨段定位（教程第一天=转写第一段的概念性内容）；"
        "无向量通道时允许 partial",
        expect_kind="partial",
    ),
)

#: Required precision substrings asserted on ``CaseResult.top_snippet`` offline.
ACCEPTANCE_PRECISION: dict[str, set[str]] = {
    "Q-01": {"索引", "指南"},
    "Q-02": {"索引"},
    "Q-03": {"FTS5"},
    "Q-04": {"v3.46.1"},
    "Q-05": {"Vec0"},
    "Q-06": {"linus_arch"},
    "Q-07": {"2026-05-21"},
    "Q-08": {"学术界"},
    "Q-09": {"本地知识库"},
    "Q-10": {"Agent", "第一天"},
}


@dataclass(frozen=True)
class CaseResult:
    """Result of evaluating one :class:`AcceptanceCase`."""

    case: AcceptanceCase
    hit_n: int
    top_snippet: str
    verdict: str
    mode: str
    top_channel: str | None = None
    top_resource_id: str | None = None
    top_doc_id: str | None = None
    top_start_ms: int | None = None
    top_coverage: str | None = None
    top_content_type: str | None = None


@dataclass(frozen=True)
class AcceptanceReport:
    """Aggregate report across all acceptance cases."""

    results: tuple[CaseResult, ...]
    passed_n: int
    partial_n: int
    failed_n: int


# ---------------------------------------------------------------------------
# Wide acceptance runner
# ---------------------------------------------------------------------------

#: Max snippet display width in acceptance tables.
TOP_SNIPPET_MAX_CHARS = 120

_DOC_START_MS_SQL = "SELECT start_ms FROM documents WHERE doc_id = ?"


def _auto_verdict(case: AcceptanceCase, hit_n: int) -> str:
    """Automatic verdict based on hit count and ``case.expect_kind``."""
    if case.expect_kind == "miss_ok":
        return "miss_ok" if hit_n == 0 else "fail"
    if hit_n > 0:
        return "pass"
    return "partial" if case.expect_kind == "partial" else "fail"


def run_acceptance(
    conn: sqlite3.Connection,
    *,
    embedder: EmbeddingProvider | None = None,
    judge_fn: JudgeFn | None = None,
    cases: Sequence[AcceptanceCase] = ACCEPTANCE_CASES,
) -> AcceptanceReport:
    """Run ``search_hybrid`` for every case and return an :class:`AcceptanceReport`."""
    results: list[CaseResult] = []
    for case in cases:
        outcome = search_hybrid(conn, case.query, embedder=embedder)
        hit_n = len(outcome.hits)
        verdict = _auto_verdict(case, hit_n)
        if judge_fn is not None:
            judged = judge_fn(case, outcome.hits)
            if judged is not None:
                if judged not in VERDICTS:
                    msg = f"judge_fn 对 {case.case_id} 返回非法判定值 {judged!r}"
                    raise ValueError(msg)
                verdict = judged
        top = outcome.hits[0] if outcome.hits else None
        top_start_ms: int | None = None
        if top is not None and top.doc_id is not None:
            row = conn.execute(_DOC_START_MS_SQL, (top.doc_id,)).fetchone()
            top_start_ms = row["start_ms"] if row is not None else None
        results.append(
            CaseResult(
                case=case,
                hit_n=hit_n,
                top_snippet=(top.snippet[:TOP_SNIPPET_MAX_CHARS] if top else "-"),
                verdict=verdict,
                mode=outcome.mode,
                top_channel=top.channel if top else None,
                top_resource_id=top.resource_id if top else None,
                top_doc_id=top.doc_id if top else None,
                top_start_ms=top_start_ms,
                top_coverage=top.coverage if top else None,
                top_content_type=top.content_type if top else None,
            )
        )
    return AcceptanceReport(
        results=tuple(results),
        passed_n=sum(1 for r in results if r.verdict in ("pass", "miss_ok")),
        partial_n=sum(1 for r in results if r.verdict == "partial"),
        failed_n=sum(1 for r in results if r.verdict == "fail"),
    )


# ---------------------------------------------------------------------------
# Offline synthetic precision fixture
# ---------------------------------------------------------------------------

FIXTURE_GUIDE_RES = "01ACCPTGD00001"
FIXTURE_TRANSCRIPT_RES = "01ACCPTTS00001"
FIXTURE_ESSAY_RES = "01ACCPTES00001"

#: Start timestamp (ms) of segment 3 in the synthetic lecture transcript (>= 1700s).
FIXTURE_TS3_START_MS = 1_780_000


@dataclass(frozen=True)
class AcceptanceFixture:
    """Identifiers of the three seeded synthetic resources and their document IDs."""

    guide_resource: str
    transcript_resource: str
    essay_resource: str
    guide_doc_ids: tuple[str, ...]
    transcript_doc_ids: tuple[str, ...]
    essay_doc_ids: tuple[str, ...]


def _insert_resource(
    conn: sqlite3.Connection,
    *,
    resource_id: str,
    platform: str,
    content_type: str,
    title: str,
    author: str | None,
    capture_id: str,
    coverage_mode: str,
    dir_: str,
    published_at: str | None,
) -> None:
    conn.execute(
        "INSERT INTO resources "
        "(resource_id, platform, native_id, part_id, content_type, title, author) "
        "VALUES (?, ?, ?, NULL, ?, ?, ?)",
        (resource_id, platform, f"https://example.com/{resource_id}", content_type, title, author),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?, ?, ?, NULL, '2026-10-05T00:00:00Z', 'public', 'backfill', 'p3-6', "
        "?, 1, '[]', ?, ?)",
        (
            capture_id,
            resource_id,
            f"https://example.com/{resource_id}",
            coverage_mode,
            published_at,
            dir_,
        ),
    )


def _insert_paragraphs(
    conn: sqlite3.Connection, capture_id: str, paragraphs: Sequence[str]
) -> tuple[str, ...]:
    doc_ids: list[str] = []
    for order, text in enumerate(paragraphs, start=0):
        doc_id = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES (?, ?, ?, NULL, NULL, ?)",
            (doc_id, capture_id, order, text),
        )
        doc_ids.append(doc_id)
    return tuple(doc_ids)


def _insert_segments(
    conn: sqlite3.Connection,
    capture_id: str,
    segments: Sequence[tuple[int, int, str]],
) -> tuple[str, ...]:
    doc_ids: list[str] = []
    for order, (start_ms, end_ms, text) in enumerate(segments, start=0):
        doc_id = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (doc_id, capture_id, order, start_ms, end_ms, text),
        )
        doc_ids.append(doc_id)
    return tuple(doc_ids)


def build_acceptance_fixture(conn: sqlite3.Connection) -> AcceptanceFixture:
    """Seed an offline synthetic corpus covering all 10 acceptance scenarios.

    Three synthetic resources:
    - Local-first SQLite architecture guide (``web``/``article``, author ``linus_arch``)
    - Technical Agent workshop transcript (``youtube``/``video``, ``local_transcript``)
    - Knowledge-vault architecture essay (``web``/``article``, synonym query target)
    """
    open_vec(conn)
    conn.execute("BEGIN")

    _insert_resource(
        conn,
        resource_id=FIXTURE_GUIDE_RES,
        platform="web",
        content_type="article",
        title="本地优先全文检索引擎架构实践指南：SQLite 与混合检索完整教程",
        author="linus_arch",
        capture_id="01ACCPTGDC0001",
        coverage_mode="full_text",
        dir_="articles/fixture-guide.md",
        published_at="2026-05-21T00:00:00Z",
    )
    guide_doc_ids = _insert_paragraphs(
        conn,
        "01ACCPTGDC0001",
        [
            "本地优先全文检索引擎架构实践指南：SQLite 与混合检索完整教程",
            "文章回顾：那个本地索引架构指南来自作者 linus_arch，发布于 2026-05-21，"
            "双章节结构互不依赖，第二章完整构建本地全文索引与混合排序。",
            "组件版本清单：Vec0 扩展取 release 分支（2026-05-03 构建）；FTS5 索引引擎"
            "启用 trigram 分词；SQLite v3.46.1（stable）；三份核心配置放在 /var/lib/siftark/ 下。",
            "无关段落：今天天气不错，适合喝咖啡与散步。",
        ],
    )

    _insert_resource(
        conn,
        resource_id=FIXTURE_TRANSCRIPT_RES,
        platform="youtube",
        content_type="video",
        title="三天速成 AI Agent 智能体开发实战训练营",
        author=None,
        capture_id="01ACCPTTSC0001",
        coverage_mode="local_transcript",
        dir_="transcripts/fixture-agent.json",
        published_at=None,
    )
    transcript_doc_ids = _insert_segments(
        conn,
        "01ACCPTTSC0001",
        [
            (
                0,
                900_000,
                "欢迎大家来到三天速成AI Agent智能体开发实战训练营。今天我们是第一天，"
                "第一天主要分享 Agent 的概念性与理论性内容，包括智能体的定义、特征"
                "与目标的导向性。",
            ),
            (
                898_000,
                1_798_000,
                "第二天与第三天安排实战项目：先讲环境部署方案，再讲多智能体协作的"
                "天气预测示例，根据卫星云图综合判断明天是否会下雨。",
            ),
            (
                FIXTURE_TS3_START_MS,
                1_900_000,
                "对比学术界与工程界：工程界还没有实现学术界所说的成熟水平，论文与"
                "文献提供的指导尚未落地；智能体应当是很普及的、每个人都能用的，"
                "这一步目前还缺。",
            ),
        ],
    )

    _insert_resource(
        conn,
        resource_id=FIXTURE_ESSAY_RES,
        platform="web",
        content_type="article",
        title="Agent 的下半场，本地知识库该如何重构？",
        author="Example Architecture Notes",
        capture_id="01ACCPTESC0001",
        coverage_mode="full_text",
        dir_="articles/fixture-essay.md",
        published_at=None,
    )
    essay_doc_ids = _insert_paragraphs(
        conn,
        "01ACCPTESC0001",
        [
            "本地知识库该如何重构：从 Agent 基建视角看，本地资料库正从静态归档转向"
            "可引用编排，重构的关键在于把审批、配额与观测统一纳入显式契约。",
        ],
    )

    conn.commit()
    return AcceptanceFixture(
        guide_resource=FIXTURE_GUIDE_RES,
        transcript_resource=FIXTURE_TRANSCRIPT_RES,
        essay_resource=FIXTURE_ESSAY_RES,
        guide_doc_ids=guide_doc_ids,
        transcript_doc_ids=transcript_doc_ids,
        essay_doc_ids=essay_doc_ids,
    )


def precision_words(case_id: str) -> set[str]:
    """Read-only lookup of precision assertion terms for a case ID."""
    return ACCEPTANCE_PRECISION[case_id]
