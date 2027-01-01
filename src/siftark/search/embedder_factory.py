"""惰性嵌入工厂与向量增量任务执行入口（任务卡 R02-T07，契约 §2.8）。

两部分（CLI/桌面/浏览器三入口共用，接线说明见任务报告
``.superpowers/sdd/r02-briefs/T07-report.md``）：

- **惰性嵌入工厂**：:func:`lazy_embedder` 进程级单例。App 启动/服务构造/
  空查询都不触碰模型——``FastembedProvider`` 本身构造轻（``__init__``
  只记参数），模型加载（fastembed import + 权重载入）发生在**首次
  embed**；工厂构造也不 import fastembed（测试锁定）。失败返回 None +
  脱敏原因可查（:func:`embedder_status`），进程内不重复尝试
  （:func:`reset_embedder` 供测试）。Qwen3-Embedding-0.6B、
  arena-off、三预算切批（64k 字符/64 条/24k 填充）全部由
  FastembedProvider 与 vecindex 既有实现承担，本模块零改动地复用。
- **向量增量任务执行入口**：:func:`run_due_index_jobs` 把 queued 的
  ``jobs.kind='index'`` 任务真正执行掉（T03 登记形态；T10 runner 与
  CLI 复用）。新正文 → FTS 即时（v2 触发器，write_document_spans 落
  documents 即可关键词检索）+ index job 排队向量增量，无需手动全库
  reindex。

降级透明（契约 §2.8）：embedder 为 None 或向量通道失败时，
:func:`siftark.search.hybrid.search_hybrid` 以
``keyword_only(<原因>)`` 如实注记，绝不冒充语义成功；本模块的
:func:`embedder_status` / :func:`vector_search_status` 供入口展示
「模型未加载 / 索引处理中 / 向量不可用」的准确状态。

全程字面 SQL + 参数绑定；错误信息脱敏（类别串/异常类型名，不携带
正文、向量内容与原始报错）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from dataclasses import dataclass

from siftark.catalog import connect as catalog_connect
from siftark.jobs.states import FAILURE_STATES, JobState
from siftark.search.embeddings import DEFAULT_EMBEDDING_MODEL, EmbeddingProvider
from siftark.service.config import LibraryConfig
from siftark.service.indexing import _job_transition, index_capture_vector

__all__ = [
    "DUE_INDEX_SKIPPED_REASONS",
    "EMBEDDER_STATES",
    "HF_HUB_OFFLINE_DEFAULT",
    "DueIndexJobOutcome",
    "EmbedderStatus",
    "RunDueIndexResult",
    "VectorSearchStatus",
    "embedder_status",
    "lazy_embedder",
    "pending_index_jobs",
    "reset_embedder",
    "run_due_index_jobs",
    "vector_search_status",
]

logger = logging.getLogger(__name__)

#: 生产路径权重钉定开关值（与 cli/app.py `_cmd_reindex` 同源语义）：
#: HF_HUB_OFFLINE=1 让 fastembed 只用本地缓存的权重——查询期懒加载**绝不
#: 触发联网下载**（模型缺失时如实失败降级，下载只属于显式 reindex 场景）。
#: 必须在 fastembed 首次 import 之前生效（huggingface_hub 在 import 时
#: 冻结该开关，实测 1.33.0）；本工厂的 import 链不提前触碰 fastembed，
#: 故构造时 setdefault 即可钉定全程。
HF_HUB_OFFLINE_DEFAULT = "1"

#: EmbedderStatus.state 的封闭集合
EMBEDDER_STATES: frozenset[str] = frozenset(
    {
        "not_constructed",  # lazy_embedder() 尚未调用（或已被 reset）
        "ready",  # 单例已构造（模型权重未必已加载——首查才加载）
        "failed",  # 构造失败（进程内缓存失败，reason 可查）
    }
)

#: DueIndexJobOutcome.reason（skipped 桶）的封闭集合
DUE_INDEX_SKIPPED_REASONS: frozenset[str] = frozenset(
    {
        "no_documents",  # 登记后正文被重写为空：无事可做，job 落 cancelled
        "capture_missing",  # capture 行已不存在（防御：FK 正常时不出现）
        "not_queued",  # 执行瞬间任务已不在 queued（并发执行者先一步）
    }
)

# ---------------------------------------------------------------------------
# 进程级单例状态（模块级可变全局——与 cli/app.py 的 EMBEDDER 注入口同模式）
# ---------------------------------------------------------------------------

_embedder: EmbeddingProvider | None = None
_attempted: bool = False
_failure_reason: str | None = None
_lock = threading.Lock()


@dataclass(frozen=True)
class EmbedderStatus:
    """惰性嵌入工厂的状态快照（离线可查，不触发任何模型动作）。"""

    state: str
    """``EMBEDDER_STATES`` 之一（not_constructed / ready / failed）。"""

    reason: str | None
    """failed 时的脱敏原因（``construction_failed(<异常类型名>)``）。"""

    model_name: str
    """目标模型（取自常量快照，不查 provider——零成本且失败态也可报）。"""

    model_loaded: bool
    """模型权重是否已载入（首次 embed 才为 True；getattr 防御读取，
    非 FastembedProvider 形态的注入实例一律 False，不虚构）。"""


def lazy_embedder() -> EmbeddingProvider | None:
    """进程级单例：首次调用构造 FastembedProvider，此后复用（契约 §2.8）。

    - 构造**轻**：``FastembedProvider.__init__`` 只记参数，不 import
      fastembed、不加载权重、不联网——App 启动/服务构造调用是零模型
      成本（测试锁定：调用前后 ``sys.modules`` 不新增 fastembed）；
      模型加载发生在首次 ``embed_texts``（查询/索引真正需要向量时）；
    - 构造时 ``HF_HUB_OFFLINE`` setdefault 为 :data:`HF_HUB_OFFLINE_DEFAULT`
      （用户显式设置不覆盖）——查询期懒加载永不下载新模型；
    - 失败（模块链损坏等）：记脱敏原因返回 None，**进程内不重复尝试**
      （失败是确定性的，反复试只会每次查询多付一次慢失败）；
      :func:`reset_embedder` 供测试与显式重置；
    - 线程安全：双重检查锁——webui 多请求并发首查时只构造一次。

    运行期（首次 embed 时）的失败不经本函数：向量通道异常由
    ``search_hybrid`` 捕获并以 ``keyword_only(vec_query_failed(<类型名>))``
    透明降级，检索永不因 embedder 失败而炸。
    """
    global _embedder, _attempted, _failure_reason
    if _embedder is not None or _attempted:
        return _embedder
    with _lock:
        if _embedder is None and not _attempted:
            _attempted = True
            try:
                os.environ.setdefault("HF_HUB_OFFLINE", HF_HUB_OFFLINE_DEFAULT)
                # 函数内导入：① 保持模块 import 零 fastembed 成本（懒语义）
                # ② 测试可 monkeypatch 该属性模拟构造失败。无参构造 =
                # FastembedProvider 默认（Qwen3-Embedding-0.6B，见常量）。
                from siftark.search.embeddings import FastembedProvider

                _embedder = FastembedProvider()
            except Exception as exc:  # noqa: BLE001 —— 构造失败归一为脱敏原因
                _failure_reason = f"construction_failed({type(exc).__name__})"
                logger.warning("嵌入工厂构造失败（%s）", _failure_reason)
    return _embedder


def embedder_status() -> EmbedderStatus:
    """工厂状态快照（离线零成本；「模型未加载/向量不可用」的准确状态源）。"""
    if _embedder is not None:
        return EmbedderStatus(
            state="ready",
            reason=None,
            model_name=DEFAULT_EMBEDDING_MODEL,
            # 权重是否已载入：FastembedProvider 内部 _embedding 在首次
            # embed 后非 None。getattr 防御（其他形态实例 → False 不虚构）。
            model_loaded=bool(getattr(
                _embedder, "model_loaded", getattr(_embedder, "_embedding", None) is not None,
            )),
        )
    if _failure_reason is not None:
        return EmbedderStatus(
            state="failed",
            reason=_failure_reason,
            model_name=DEFAULT_EMBEDDING_MODEL,
            model_loaded=False,
        )
    return EmbedderStatus(
        state="not_constructed",
        reason=None,
        model_name=DEFAULT_EMBEDDING_MODEL,
        model_loaded=False,
    )


def reset_embedder(*, close_previous: bool = False) -> None:
    """清空单例与失败缓存。

    默认不关闭旧实例（``close_previous=False``），避免 ``ClipService`` 等
    持有的在飞引用在下载/热切换后被突然关闭；仅测试隔离或明确停机时传 True。
    不还原 ``HF_HUB_OFFLINE``（进程环境是全局事实，setdefault 语义本就
    不覆盖用户显式设置）。
    """
    global _embedder, _attempted, _failure_reason
    with _lock:
        previous = _embedder
        _embedder = None
        _attempted = False
        _failure_reason = None
    if close_previous and previous is not None and callable(getattr(previous, "close", None)):
        previous.close()


# ---------------------------------------------------------------------------
# 向量增量任务：queued index job 的执行入口（T10 runner / CLI 复用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DueIndexJobOutcome:
    """一个到期 index job 的执行结果（脱敏：不含正文与向量内容）。"""

    job_id: str
    capture_id: str
    state: str
    """执行后 jobs.state 落点（completed / retryable_failure / unavailable /
    cancelled / 执行瞬间态）。"""

    indexed: int | None
    """成功时写入的向量行数；未执行为 None。"""

    error_category: str | None
    """失败时的脱敏错误类别（jobs.last_error 回读；成功为 None）。"""

    reason: str | None
    """skipped 桶的 ``DUE_INDEX_SKIPPED_REASONS`` 之一；其余桶为 None。"""


@dataclass(frozen=True)
class RunDueIndexResult:
    """一次 :func:`run_due_index_jobs` 的汇总（三类结果互斥且互不牵连）。"""

    executed: tuple[DueIndexJobOutcome, ...]
    failed: tuple[DueIndexJobOutcome, ...]
    skipped: tuple[DueIndexJobOutcome, ...]
    provider_missing: bool
    """provider=None 时的诚实 no-op 标记（jobs 原样未动，等待 embedder 可用）。"""


def pending_index_jobs(cfg: LibraryConfig) -> int:
    """queued 状态的 index job 数（「索引处理中」状态的最小事实源）。

    catalog 不存在 → 0（不创建库——查询函数零副作用）。
    """
    if not cfg.catalog_path.is_file():
        return 0
    conn = catalog_connect(cfg.catalog_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE kind = 'index' AND state = 'queued'"
        ).fetchone()
        return int(row["n"])
    finally:
        conn.close()


def _read_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    """读回 job 行（state/last_error；调用方保证行存在）。"""
    return conn.execute("SELECT state, last_error FROM jobs WHERE job_id = ?", (job_id,)).fetchone()


def _fail_isolated(conn: sqlite3.Connection, job_id: str, capture_id: str) -> DueIndexJobOutcome:
    """单 job 执行失败的隔离收尾：回滚半批向量写入 → 失败转移落库 → 结果。

    ``index_capture_vector`` 在构建异常时已把 job 转 retryable_failure 再
    重抛；但若异常发生在**批中途**（vec_docs 已有未提交写入），该转移
    会加入脏事务——此处先 rollback（丢弃半批向量，保证零残留），再读回
    状态：转移被连带回滚（仍 processing）则补一次失败转移；已落库则
    尊重既有落点（attempts 语义不重复计）。
    """
    if conn.in_transaction:
        conn.rollback()
    row = _read_job(conn, job_id)
    state_now = str(row["state"]) if row is not None else "unavailable"
    if row is not None and state_now not in FAILURE_STATES:
        state_now = _job_transition(
            conn, job_id, JobState.RETRYABLE_FAILURE, error_category="internal_error"
        )
        row = _read_job(conn, job_id)
    return DueIndexJobOutcome(
        job_id=job_id,
        capture_id=capture_id,
        state=state_now,
        indexed=None,
        error_category=(str(row["last_error"]) if row is not None else "internal_error"),
        reason=None,
    )


def run_due_index_jobs(
    cfg: LibraryConfig,
    provider: EmbeddingProvider | None,
    *,
    limit: int | None = None,
) -> RunDueIndexResult:
    """把 queued 的 ``kind='index'`` 任务真正执行掉（向量增量跟随正文版本）。

    - 扫描 ``jobs`` 中 kind=index 且 state=queued 的行（按 created_at,
      job_id 序；``limit`` 截断每次处理的条数，runner 礼貌上限用）；
    - 每条经 :func:`siftark.service.indexing.index_capture_vector`
      的执行路径跑完整状态机（queued → probing → metadata_saved →
      processing → completed），向量构建复用 vecindex 的三预算切批与
      provider 的 arena-off——本模块不自建索引逻辑；
    - **单条失败不牵连其余**：失败 job 落 retryable_failure
      （internal_error，attempts 耗尽自动 unavailable），半批向量写入
      回滚零残留，继续下一条；
    - 登记后正文被清空（documents=0）或 capture 消失的 queued job →
      转 cancelled（skipped 桶，reason 见
      :data:`DUE_INDEX_SKIPPED_REASONS`），不冒充完成；
    - ``provider=None`` → 诚实 no-op（jobs 原样 queued，
      ``provider_missing=True``）；调用方（T10 runner）应在 embedder
      可用时才调本函数，或据该标记展示「等待向量可用」；
    - catalog 不存在 → 空结果（不创建库）。

    幂等：跑完 pending 清零，再跑 executed=()。全量重建（reindex）不属
    于本函数——显式动作归 ``clipctl reindex``，本函数只做增量。
    """
    if provider is None:
        return RunDueIndexResult((), (), (), provider_missing=True)
    if not cfg.catalog_path.is_file():
        return RunDueIndexResult((), (), (), provider_missing=False)
    conn = catalog_connect(cfg.catalog_path)
    executed: list[DueIndexJobOutcome] = []
    failed: list[DueIndexJobOutcome] = []
    skipped: list[DueIndexJobOutcome] = []
    try:
        if limit is not None:
            rows = conn.execute(
                "SELECT job_id, capture_id FROM jobs "
                "WHERE kind = 'index' AND state = 'queued' "
                "ORDER BY created_at, job_id LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT job_id, capture_id FROM jobs "
                "WHERE kind = 'index' AND state = 'queued' "
                "ORDER BY created_at, job_id"
            ).fetchall()
        for row in rows:
            job_id = str(row["job_id"])
            capture_id = str(row["capture_id"])
            capture_exists = conn.execute(
                "SELECT 1 FROM captures WHERE capture_id = ?", (capture_id,)
            ).fetchone()
            doc_count = conn.execute(
                "SELECT COUNT(*) AS n FROM documents WHERE capture_id = ?",
                (capture_id,),
            ).fetchone()["n"]
            if capture_exists is None:
                _job_transition(conn, job_id, JobState.CANCELLED)
                skipped.append(
                    DueIndexJobOutcome(job_id, capture_id, "cancelled", 0, None, "capture_missing")
                )
                continue
            if doc_count == 0:
                _job_transition(conn, job_id, JobState.CANCELLED)
                skipped.append(
                    DueIndexJobOutcome(job_id, capture_id, "cancelled", 0, None, "no_documents")
                )
                continue
            try:
                result = index_capture_vector(conn, capture_id, provider=provider)
            except Exception:  # noqa: BLE001 —— 单条隔离：脱敏记录后继续其余
                failed.append(_fail_isolated(conn, job_id, capture_id))
                continue
            if result.state == "completed":
                executed.append(
                    DueIndexJobOutcome(job_id, capture_id, result.state, result.indexed, None, None)
                )
            else:
                # 防御：执行瞬间任务已不在 queued（并发执行者先一步拿了
                # 活跃任务）——如实记录，不冒充完成
                skipped.append(
                    DueIndexJobOutcome(
                        job_id, capture_id, result.state, result.indexed, None, "not_queued"
                    )
                )
    finally:
        conn.close()
    return RunDueIndexResult(
        executed=tuple(executed),
        failed=tuple(failed),
        skipped=tuple(skipped),
        provider_missing=False,
    )


@dataclass(frozen=True)
class VectorSearchStatus:
    """向量检索侧的整体状态（任务卡「模型未加载/索引处理中/向量不可用」）。"""

    embedder_state: str
    embedder_reason: str | None
    model_loaded: bool
    pending_index_jobs: int


def vector_search_status(cfg: LibraryConfig) -> VectorSearchStatus:
    """组合状态快照（embedder + 待处理 index job 数；离线零模型动作）。

    入口展示口径建议（接线说明同见任务报告）：

    - ``embedder_state='failed'`` → 向量不可用（reason 展示脱敏原因）；
    - ``model_loaded=False`` 且 ready → 模型未加载（首查时自动加载）；
    - ``pending_index_jobs>0`` → 索引处理中（FTS 已可查，向量增量排队）；
    - 查询期降级以 ``HybridOutcome.mode`` 的 ``keyword_only(<原因>)``
      为准——本快照不冒充查询结果。
    """
    status = embedder_status()
    return VectorSearchStatus(
        embedder_state=status.state,
        embedder_reason=status.reason,
        model_loaded=status.model_loaded,
        pending_index_jobs=pending_index_jobs(cfg),
    )
