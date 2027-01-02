"""跨进程持久阶段执行器（R03-T13，契约 §1.5/§8/§10）。

MCP/CLI 收藏入库后，summarize/index 阶段 job 的执行不再依赖用户碰巧
打开 UI：本模块提供可独立进程运行的 ``StageWorker``——复用 T02 的
持久队列原语（``jobs/queue.py`` 的 claim/lease/renew/release/
record_cost）做跨进程原子认领，复用既有服务层入口执行业务（**不另写
一份业务逻辑**）：

- summarize → ``ClipService.regenerate_summary(capture_id)``（与
  ``service/stages.run_due_stages`` 同一入口；结果→阶段 job 落态映射
  直接 import ``stages.STAGE_OUTCOME_MAP`` 公开别名，单一事实源）；
- index → ``service/indexing.index_capture_vector``（与
  ``search/embedder_factory.run_due_index_jobs`` 单条执行同函数）。

执行循环（R03 执行包 T13 节）：

1. **认领**：``queue.claim(kind, owner)`` 原子条件更新（rowcount==1 才
   持有；lease 过期可被夺取=崩溃恢复）。claim **不转移 state**——阶段
   job 停留 queued 直到落终态（沿 stages 语义）。
2. **执行**：lease 期间由后台线程周期 ``renew_lease``（长任务不掉租）；
   执行前后各设**取消检查点**（re-fetch / 守卫条件 UPDATE 只写
   state='queued' 的行，用户 cancel 优先于完成落态）。
3. **落结果 + release**：终态落库（单行字面 SQL），之后释放认领（清
   owner/lease，owner 守卫）。
4. **循环**：``run_once()`` 单轮；``serve(poll_interval)`` 常驻轮询
   （间隔有界、空转零日志）——**跨进程新入队任务在 ≤poll_interval 内
   被捡起**，不是只在启动时扫描一次。

崩溃恢复（重启或他方接管）：

- queued+租约过期的 job：下一次 claim 自然夺取（T02 既有语义）；
- 认领后被推入状态机中段（probing/metadata_saved/processing）且租约
  过期的 job（执行器死于半途）：``_recover_dead_claimed`` 扫描——
  probing→queued 直接回队；metadata_saved/processing→retryable_failure
  （attempts+1，耗尽自动 unavailable=如实失败）→显式 ``retry()`` 回队
  重跑。恢复**每轮 run_once 都做**（不只启动时一次）；只动本执行器
  职责的 kind（summarize/index），ownerless 在跑行（legacy runner
  驱动、无租约）不碰。

计费不确定性（关键纪律，契约 §1.5「幂等不等于云端 exactly-once」）：

- 认领时检查 ``jobs.cost_calls``：已计数>0 且该 capture **无有效摘要
  artifact**（结果缺失）→ 前次付费调用结局未知，事件标记
  ``uncertain_paid_call``；
- 不无界重发：``cost_calls ≥ cost_budget``（缺省 3，契约 §8）时**不再
  发起付费调用**，如实落失败（unavailable/internal_error）；未到上限
  允许有界重试（每轮认领重检——预算按轮检查，逐调用闸门需 provider
  层配合，见任务报告「主控接线说明」）。

备份窗（service/backup.py WriteCoordinator）：worker 的全部 catalog
读写都经 ``service.catalog_connection()``（受窗守卫）——窗内 claim 在
入口等待（不认领新任务）、在飞任务的落库写同样等待；窗开启方
``begin_window`` 有界等在飞会话退出、超时如实 BackupWindowTimeout
（backup.py 既有语义，两级协调见其模块 docstring）。

授权等待不忙循环（两层）：regenerate 抛 PermissionDenied（云端未授权）
→ 释放认领、job 停留 queued（waiting_auth，零 LLM 调用），本轮不再反
认领（seen 集合拦截）；serve 层等待态事件（WAITING_OUTCOMES）视同
空轮——按 poll_interval 休眠后再试，不占租约也不全速 churn（返修
P1-1：曾按「有事件」归类致休眠永不触发）。

无执行器时的状态判定：:func:`pending_worker_status` 给 CLI/UI/MCP
统一消费的 ``pending_worker`` 判定（queued 阶段任务存在且无存活租约
持有者）与启动办法文案（入口接线归主控）。

纪律：SQL 全部单行字面量+``?`` 参数（Mimosa 闸门形态）；日志/事件零
凭证（只有 id/类别/计数）；测试全离线（LLM/transport 打桩）。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from siftark.jobs.queue import JobNotFound, JobQueue, JobRow, utc_now_iso
from siftark.jobs.states import FAILURE_STATES, TERMINAL_STATES, IllegalTransition, JobState

if TYPE_CHECKING:  # 仅类型标注；运行时不 import 服务层（无环）
    from siftark.search.embeddings import EmbeddingProvider
    from siftark.service.orchestrator import ClipService

__all__ = [
    "ALLOWED_STAGE_KINDS",
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_POLL_INTERVAL",
    "DEFAULT_SUMMARIZE_COST_BUDGET",
    "KINDS",
    "OUTCOMES",
    "WAITING_OUTCOMES",
    "WORKER_START_HINT",
    "StageWorker",
    "WorkerEvent",
    "pending_worker_status",
    "worker_owner_id",
]

log = logging.getLogger(__name__)

#: 本执行器认领的 job 类型（阶段 job 已分 kind，index 与 summarize
#: 独立认领，互不抹掉结果）
KINDS: tuple[str, ...] = ("summarize", "translate", "index")
ALLOWED_STAGE_KINDS: frozenset[str] = frozenset(KINDS)

#: 默认租约时长（秒）：过期即可被他方夺取（崩溃恢复窗口）
DEFAULT_LEASE_SECONDS = 300.0

#: serve 默认轮询间隔（秒）：跨进程新入队任务的最长捡起延迟
DEFAULT_POLL_INTERVAL = 2.0

#: summarize 计费调用默认上限（契约 §8：≤3 次/派生；fresh ≤2 属显式
#: 动作路径，worker 只走非 fresh 阶段路径）
DEFAULT_SUMMARIZE_COST_BUDGET = 3

#: WorkerEvent.outcome 封闭集（展示/测试断言用）
OUTCOMES: frozenset[str] = frozenset(
    {
        "completed",
        "noop",
        "failed",
        "waiting_auth",
        "waiting_embedder",
        "cancelled",
        "superseded",
        "recovered",
        "recover_failed",
    }
)

#: 等待态事件（等待授权 / 等待 embedder）：serve 视同空轮参与休眠——
#: 重试更快不改变等待条件（授权/模型可用性由外部动作解除），不重试
#: 才是全速 DB churn（返修 P1-1：曾与「有进展事件」同归一类致忙循环）。
WAITING_OUTCOMES: frozenset[str] = frozenset({"waiting_auth", "waiting_embedder"})

#: pending_worker 启动办法文案（CLI 子命令形态由主控接线，见任务报告）
WORKER_START_HINT = (
    "阶段任务已入队但当前没有执行器在运行：启动 siftark worker（或桌面 App 内置执行器）后自动处理"
)

#: 认领后、执行前的检查点钩子（测试/仪表注入：cancel 竞态、慢执行模拟）
PreExecuteHook = Callable[[JobRow], None]


def worker_owner_id() -> str:
    """执行器实例标识（契约 §1.5 注释形态 hostname:pid:uuid）。"""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _retry_busy(fn: Callable[[], Any], *, attempts: int = 6, base: float = 0.005) -> Any:
    """瞬时库锁重试（rollback-journal 下多连接并发写的事务升级竞态：
    SQLITE_BUSY 的升级死锁不进 busy handler，须整事务重来）。队列原语
    每方法独立短事务，重试=重新执行整个方法，安全幂等；指数退避封顶
    ~160ms，非锁类 OperationalError 原样上抛（不吞真实故障）。"""
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if not _is_busy_error(exc) or i == attempts - 1:
                raise
            time.sleep(base * (2**i))
    raise AssertionError("unreachable")


@dataclass(frozen=True, slots=True)
class WorkerEvent:
    """一个阶段 job 的处理结果（脱敏：id/类别/计数，零凭证零正文）。

    ``uncertain_paid_call``：认领时检测到「计费已计数但结果缺失」（前次
    执行崩溃、云端调用结局未知）——展示面（CLI/UI/MCP 状态）应如实
    标注，不得宣称干净重试。
    """

    job_id: str
    kind: str
    capture_id: str | None
    outcome: str  # OUTCOMES 封闭集
    detail: str | None = None
    uncertain_paid_call: bool = False


class StageWorker:
    """单实例默认执行器：claim → 执行 → 落结果 → release 的持久循环。

    :param service: ``ClipService``（依赖注入：catalog_connection/engine/
        regenerate_summary；worker 不 import CLI，业务只走服务层入口）。
    :param embedder: 向量 provider（index 阶段执行器；None=诚实等待，
        index job 停留 queued，事件 waiting_embedder）。
    :param owner: 执行器实例标识（缺省 hostname:pid:uuid）。
    :param lease_seconds: 租约时长；执行期间按 1/3 间隔后台续约。
    :param on_event: 每个事件回调（serve 常驻消费；异常隔离不杀循环）。
    :param now: 时钟注入（缺省真实 UTC ISO；测试可替换）。
    :param pre_execute: 认领后执行前的钩子（测试注入 cancel 竞态等）。
    """

    def __init__(
        self,
        service: ClipService,
        *,
        embedder: EmbeddingProvider | None = None,
        owner: str | None = None,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        kinds: Sequence[str] = KINDS,
        on_event: Callable[[WorkerEvent], None] | None = None,
        now: Callable[[], str] | None = None,
        pre_execute: PreExecuteHook | None = None,
        recover_acquisitions: bool = True,
    ) -> None:
        self.service = service
        self.embedder = embedder
        self.owner = owner or worker_owner_id()
        self.lease_seconds = float(lease_seconds)
        self._kinds: tuple[str, ...] = ()
        self.kinds = tuple(kinds) or KINDS
        self.on_event = on_event
        self._now = now or utc_now_iso
        self._pre_execute = pre_execute
        self._recover_acquisitions = bool(recover_acquisitions)
        self._stop = threading.Event()
        #: 诊断/测试计数（脱敏：只有数量）
        self.stats = SimpleNamespace(claimed=0, renews=0, renew_lost=0, released=0, recoveries=0)

    @property
    def kinds(self) -> tuple[str, ...]:
        return self._kinds

    @kinds.setter
    def kinds(self, value: Sequence[str]) -> None:
        normalized = tuple(k for k in value if k)
        unsupported = sorted(set(normalized) - ALLOWED_STAGE_KINDS)
        if unsupported:
            msg = (
                f"unsupported stage worker kind(s): {', '.join(unsupported)}; "
                "ASR must run via AsrWorker"
            )
            raise ValueError(msg)
        self._kinds = normalized or KINDS

    # ------------------------------------------------------------------ 入口

    def run_once(
        self, *, limit: int = 8, recover_acquisitions: bool | None = None
    ) -> list[WorkerEvent]:
        """单轮：崩溃恢复扫描 + 每个 kind 依 FIFO 认领执行直到无任务/达上限。

        返回本轮全部事件（同时喂 on_event）。空轮返回 []（serve 据此休眠，
        不产生空转日志）。
        """
        do_recover = (
            self._recover_acquisitions
            if recover_acquisitions is None
            else bool(recover_acquisitions)
        )
        if do_recover:
            from siftark.agent.acquisition import recover_acquisition_checks

            with self.service.catalog_connection() as conn:
                recover_acquisition_checks(self.service, conn)
        events: list[WorkerEvent] = list(self._recover_dead_claimed())
        budget = max(1, int(limit))
        seen: set[str] = set()
        try:
            for kind in self.kinds:
                while budget > 0 and not self._stop.is_set():
                    job = self._claim(kind)
                    if job is None:
                        break
                    if job.job_id in seen:
                        # waiting_auth 等释放后的同 job 反认领：本轮不再碰
                        # （授权等待不忙循环），交 serve 下轮
                        self._release(job.job_id)
                        break
                    seen.add(job.job_id)
                    budget -= 1
                    events.extend(self._execute(job))
        finally:
            # A later queue error must not erase completed work notifications.
            # Preserve the original exception; the next run still follows DB state.
            self._emit(events)
        return events

    def serve(
        self,
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        stop: threading.Event | None = None,
        max_idle_cycles: int | None = None,
    ) -> None:
        """常驻循环：run_once → 无进展则休眠 poll_interval（有界间隔）。

        跨进程新入队任务在 ≤poll_interval 内被下一轮 claim 捡起；备份窗
        开启时 claim 在会话守卫处等待（窗结束自动续跑）。``stop`` 置位
        后在任务边界尽快退出（取消检查点）。

        「有进展」= 存在非等待态事件（WAITING_OUTCOMES 之外的 completed/
        failed/…）——**等待态事件（waiting_auth/waiting_embedder）视同
        空轮参与休眠**（返修 P1-1）：等待条件由外部动作解除，重试更快
        不改变结局，只产生全速 claim/release DB churn。
        """
        stop_event = stop if stop is not None else self._stop
        idle = 0
        while not stop_event.is_set():
            events = self.run_once()
            if any(e.outcome not in WAITING_OUTCOMES for e in events):
                idle = 0
                continue
            idle += 1
            if max_idle_cycles is not None and idle >= max_idle_cycles:
                return
            stop_event.wait(max(0.01, float(poll_interval)))

    def stop(self) -> None:
        """请求在下一个任务边界停止（serve/run_once 检查点）。"""
        self._stop.set()

    # ------------------------------------------------------------- 原语封装

    @contextmanager
    def _guarded_queue(self) -> Iterator[tuple[Any, JobQueue]]:
        """受备份窗守卫的短生命周期 catalog 连接 + JobQueue（queue 公共
        API 全走这里——worker 不长持连接，与 service._session 同纪律）。"""
        with self.service.catalog_connection() as conn:
            yield conn, JobQueue(conn, self.service.engine)

    def _claim(self, kind: str) -> JobRow | None:
        def _op() -> JobRow | None:
            with self._guarded_queue() as (_conn, queue):
                return queue.claim(
                    kind, self.owner, lease_seconds=self.lease_seconds, now=self._now()
                )

        job = _retry_busy(_op)
        if job is not None:
            self.stats.claimed += 1
        return job

    def _release(self, job_id: str) -> None:
        def _op() -> None:
            with self._guarded_queue() as (_conn, queue):
                queue.release(job_id, self.owner)

        _retry_busy(_op)
        self.stats.released += 1

    def _renew_once(self, job_id: str) -> bool:
        def _op() -> bool:
            with self._guarded_queue() as (_conn, queue):
                return queue.renew_lease(
                    job_id, self.owner, lease_seconds=self.lease_seconds, now=self._now()
                )

        try:
            ok = _retry_busy(_op)
        except Exception:  # noqa: BLE001 — 续约失败不杀执行（租约被夺=停续）
            return False
        if ok:
            self.stats.renews += 1
        else:
            self.stats.renew_lost += 1
        return ok

    @contextmanager
    def _lease_keeper(self, job_id: str) -> Iterator[threading.Event]:
        """执行期间的后台续约线程（长任务不掉租；续约失败置位 ``lease_lost``）。"""
        interval = max(self.lease_seconds / 3.0, 0.05)
        done = threading.Event()
        lease_lost = threading.Event()

        def _loop() -> None:
            while not done.wait(interval):
                if not self._renew_once(job_id):
                    lease_lost.set()
                    return

        thread = threading.Thread(
            target=_loop, name=f"clip-worker-lease-{job_id[-6:]}", daemon=True
        )
        thread.start()
        try:
            yield lease_lost
        finally:
            done.set()
            thread.join(timeout=interval * 4 + 1.0)

    # ----------------------------------------------------------- 崩溃恢复扫描

    def _recover_dead_claimed(self) -> list[WorkerEvent]:
        """扫描「有 owner 且租约过期、卡在状态机中段」的本职责 kind job。

        queued+过期租约的 job 无需处理（claim 可直接夺取）；ownerless
        在跑行（legacy runner 驱动）不碰。probing→queued 回队；
        metadata_saved/processing→retryable_failure（attempts+1，耗尽
        自动 unavailable=如实失败）→显式 retry 回队。
        """
        sql_scan = "SELECT job_id, kind, capture_id, state FROM jobs WHERE kind IN (?, ?, ?) AND owner IS NOT NULL AND lease_expires_at < ? AND state IN ('probing', 'metadata_saved', 'processing') ORDER BY created_at, job_id LIMIT 20"  # noqa: E501
        valid = tuple(k for k in self.kinds if k in ALLOWED_STAGE_KINDS)
        if not valid:
            return []
        first, second, third = (valid * 3)[:3]

        def _scan() -> list[Any]:
            with self._guarded_queue() as (conn, _queue):
                return conn.execute(sql_scan, (first, second, third, self._now())).fetchall()

        rows = _retry_busy(_scan)
        events: list[WorkerEvent] = []
        for row in rows:
            job_id = str(row["job_id"])
            kind = str(row["kind"])
            if kind not in self.kinds:  # kinds 参数化后的防御
                continue
            capture_id = row["capture_id"]
            state = JobState(row["state"])
            events.append(self._recover_one(job_id, kind, capture_id, state))
            self.stats.recoveries += 1
        return events

    def _recover_one(
        self, job_id: str, kind: str, capture_id: str | None, state: JobState
    ) -> WorkerEvent:
        try:
            if state is JobState.PROBING:

                def _back_to_queue() -> None:
                    with self._guarded_queue() as (_conn, queue):
                        job = queue.get(job_id)
                        if job is not None and job.state is JobState.QUEUED:
                            return  # 前次重试已回队（锁重试幂等）
                        queue.transition(job_id, JobState.QUEUED)

                _retry_busy(_back_to_queue)
                return WorkerEvent(job_id, kind, capture_id, "recovered")

            def _fail_and_requeue() -> str:
                # 幂等（锁重试安全）：未落失败态→转移；已 retryable→retry 回队；
                # 已 unavailable/queued/终态→按现状回报
                with self._guarded_queue() as (_conn, queue):
                    job = queue.get(job_id)
                    if job is None:
                        return "exhausted"
                    if job.state is JobState.QUEUED:
                        return "recovered"
                    if job.state is JobState.RETRYABLE_FAILURE:
                        queue.retry(job_id)
                        return "recovered"
                    if job.state in FAILURE_STATES or job.state in TERMINAL_STATES:
                        return "exhausted"
                    landed = queue.transition(
                        job_id,
                        JobState.RETRYABLE_FAILURE,
                        error_category="internal_error",
                    )
                    if landed.state is JobState.RETRYABLE_FAILURE:
                        queue.retry(job_id)
                        return "recovered"
                    return "exhausted"

            if _retry_busy(_fail_and_requeue) == "recovered":
                return WorkerEvent(job_id, kind, capture_id, "recovered")
            return WorkerEvent(  # attempts 耗尽自动 unavailable：如实失败
                job_id, kind, capture_id, "recover_failed", detail="attempts_exhausted"
            )
        except Exception as exc:  # noqa: BLE001 — 单条恢复失败不拖垮整轮
            log.warning("崩溃恢复跳过 %s（%s）", job_id, type(exc).__name__)
            return WorkerEvent(
                job_id, kind, capture_id, "recover_failed", detail=type(exc).__name__
            )

    # --------------------------------------------------------------- 执行派发

    def _execute(self, job: JobRow) -> list[WorkerEvent]:
        """认领后主流程：取消检查点 → 计费不确定性检查 → 按 kind 执行。"""
        if self._pre_execute is not None:
            try:
                self._pre_execute(job)
            except Exception:  # noqa: BLE001 — 钩子异常不吞 job（继续执行）
                log.warning("pre_execute 钩子异常（%s）", job.job_id)

        # 取消检查点①：claim 后、执行前——用户已 cancel（queued→cancelled
        # 是合法转移，claim 不改 state）则不再执行、释放认领
        def _checkpoint() -> JobRow | None:
            with self._guarded_queue() as (_conn, queue):
                return queue.get(job.job_id)

        current = _retry_busy(_checkpoint)
        if current is None or current.state is not JobState.QUEUED:
            self._release(job.job_id)
            outcome = (
                "cancelled"
                if current is not None and current.state is JobState.CANCELLED
                else "superseded"
            )
            return [WorkerEvent(job.job_id, job.kind, job.capture_id, outcome)]
        if current.kind == "summarize":
            return self._execute_summarize(current)
        if current.kind == "index":
            return self._execute_index(current)
        if current.kind == "translate":
            return self._execute_translation(current)
        self._release(job.job_id)  # 未知 kind：不动业务，如实让出
        return [
            WorkerEvent(job.job_id, job.kind, job.capture_id, "superseded", detail="unknown_kind")
        ]

    def _execute_translation(self, job: JobRow) -> list[WorkerEvent]:
        from siftark.policy.gate import PermissionDenied
        from siftark.service.translation import TranslationError, generate, reading_copy

        detail = None
        try:
            with self._lease_keeper(job.job_id):
                with self._guarded_queue() as (conn, _queue):
                    row = conn.execute(
                        "SELECT r.resource_id,r.title FROM resources r JOIN captures c "
                        "ON c.resource_id=r.resource_id WHERE c.capture_id=?",
                        (job.capture_id,),
                    ).fetchone()
                    if row is None:
                        raise TranslationError("no_capture")
                    copy = reading_copy(
                        conn, self.service.cfg.library_root, row[0], job.capture_id, row[1] or ""
                    )
                    try:
                        perms = json.loads(job.permissions) if job.permissions else {}
                    except (TypeError, ValueError):
                        perms = {}
                    force_retranslate = (
                        isinstance(perms, dict) and perms.get("force_retranslate") is True
                    )
                    if not copy["needed"] or (copy["ready"] and not force_retranslate):
                        outcome = "noop"
                    else:
                        from siftark.summarize.llm import is_local_loopback_llm

                        llm_is_local = is_local_loopback_llm(self.service.policy)
                        if not (
                            self.service.policy.permissions_default.cloud_processing
                            or llm_is_local
                        ):
                            raise PermissionDenied("cloud_processing", "not granted")
                        if (job.idempotency_key or "").endswith(":started") or job.cost_calls:
                            raise TranslationError("interrupted")
                        key = (job.idempotency_key or "translation:" + job.job_id) + ":started"
                        changed = conn.execute(
                            "UPDATE jobs SET idempotency_key=? WHERE job_id=? AND owner=? "
                            "AND state='queued'",
                            (key, job.job_id, self.owner),
                        ).rowcount
                        conn.commit()
                        if changed != 1:
                            raise TranslationError("interrupted")
                        outcome = None
                if outcome is None:
                    outcome = generate(
                        self.service,
                        job.capture_id,
                        job_id=job.job_id,
                        owner=self.owner,
                        force_retranslate=force_retranslate,
                    )
        except PermissionDenied:
            # Revocation before any actual attempt is safe to wait for.
            with self._guarded_queue() as (conn, _queue):
                paid = conn.execute(
                    "SELECT cost_calls FROM jobs WHERE job_id=?", (job.job_id,)
                ).fetchone()[0]
                conn.execute(
                    "UPDATE jobs SET idempotency_key=? WHERE job_id=? AND owner=? AND cost_calls=0",
                    ("translation:" + job.job_id, job.job_id, self.owner),
                )
                conn.commit()
            if paid:
                landed = self._finish_stage(job.job_id, JobState.UNAVAILABLE, "internal_error")
                self._release(job.job_id)
                return [
                    WorkerEvent(
                        job.job_id,
                        job.kind,
                        job.capture_id,
                        "failed" if landed == "written" else landed,
                        detail="permission_revoked",
                    )
                ]
            self._release(job.job_id)
            return [WorkerEvent(job.job_id, job.kind, job.capture_id, "waiting_auth")]
        except Exception as exc:
            from siftark.jobs.states import ERROR_CATEGORIES

            raw_detail = getattr(exc, "category", "internal_error")
            raw_reason = getattr(exc, "reason", None)
            allowed_details = ERROR_CATEGORIES | {
                "output_limit",
                "ai_unavailable",
                "invalid_translation",
                "unsupported_code_layout",
                "interrupted",
                "source_changed",
                "storage_error",
            }
            allowed_reasons = frozenset(
                {
                    "bad_choices",
                    "code_mismatch",
                    "empty_output",
                    "html_injected",
                    "json_parse",
                    "key_mismatch",
                    "link_mismatch",
                    "no_chinese",
                    "number_mismatch",
                    "placeholder_mismatch",
                    "too_long",
                    "too_short",
                    "unit_or_sign_mismatch",
                    "untranslated",
                }
            )
            detail = (
                raw_detail
                if isinstance(raw_detail, str) and raw_detail in allowed_details
                else "internal_error"
            )
            reason = (
                raw_reason
                if isinstance(raw_reason, str) and raw_reason in allowed_reasons
                else None
            )
            log.warning(
                "translation job %s failed: category=%s reason=%s",
                job.job_id,
                detail,
                reason,
            )
            persisted_error = (
                detail
                if detail in ERROR_CATEGORIES
                else {
                    "output_limit": "output_truncated",
                    "ai_unavailable": "model_unavailable",
                    "invalid_translation": "decode_error",
                }.get(detail, "internal_error")
            )
            landed = self._finish_stage(job.job_id, JobState.UNAVAILABLE, persisted_error)
            outcome = "failed" if landed == "written" else landed
        else:
            landed = self._finish_stage(job.job_id, JobState.COMPLETED, None)
            if landed != "written":
                outcome = landed
        self._release(job.job_id)
        return [WorkerEvent(job.job_id, job.kind, job.capture_id, outcome, detail=detail)]

    # -------------------------------------------------------------- summarize

    def _execute_summarize(self, job: JobRow) -> list[WorkerEvent]:
        from siftark.policy.gate import PermissionDenied
        from siftark.service.actions import ActionStatus
        from siftark.service.stages import STAGE_OUTCOME_MAP

        capture_id = job.capture_id
        if capture_id is None:
            self._finish_stage(job.job_id, JobState.UNAVAILABLE, "schema_mismatch")
            self._release(job.job_id)
            return [WorkerEvent(job.job_id, job.kind, None, "failed", detail="no_capture")]
        uncertain = self._uncertain_paid_call(job)
        budget = job.cost_budget if job.cost_budget is not None else DEFAULT_SUMMARIZE_COST_BUDGET
        if job.cost_budget is None and self.service.policy.llm is not None:
            from siftark.policy.llm_options import options_for

            # Freeze new work to its current configuration. Old paid work with
            # a missing budget retains its previous eight-request ceiling.
            budget = 8 if job.cost_calls else options_for(self.service.policy).max_model_calls
        if uncertain and job.cost_calls >= budget:
            # 计费不确定性 + 预算耗尽：**不再发起付费调用**，如实落失败
            # （前次调用已计数、结局未知——不无界重发；铁律 6）
            landed = self._finish_stage(job.job_id, JobState.UNAVAILABLE, "internal_error")
            self._release(job.job_id)
            outcome = "failed" if landed == "written" else landed
            return [
                WorkerEvent(
                    job.job_id,
                    job.kind,
                    capture_id,
                    outcome,
                    detail="uncertain_paid_call_budget_exhausted",
                    uncertain_paid_call=True,
                )
            ]
        from siftark.jobs.queue import LeaseLostError

        try:
            with self._lease_keeper(job.job_id) as lease_lost:
                result = self._run_summarize_with_busy_retry(
                    job, budget=budget, uncertain=uncertain, lease_lost=lease_lost
                )
                if lease_lost.is_set():
                    raise LeaseLostError("阶段任务租约已丢失，后续请求已停止。")
        except LeaseLostError:
            self._release(job.job_id)
            return [
                WorkerEvent(
                    job.job_id,
                    job.kind,
                    capture_id,
                    "superseded",
                    uncertain_paid_call=uncertain,
                )
            ]
        except PermissionDenied:
            # 授权等待：释放认领（不占租约空转），job 停留 queued 等授权
            self._release(job.job_id)
            return [
                WorkerEvent(
                    job.job_id, job.kind, capture_id, "waiting_auth", uncertain_paid_call=uncertain
                )
            ]
        except Exception as exc:  # noqa: BLE001 — 基础设施类失败：记账后有界自愈重试
            if lease_lost.is_set():
                self._release(job.job_id)
                return [
                    WorkerEvent(
                        job.job_id,
                        job.kind,
                        capture_id,
                        "superseded",
                        uncertain_paid_call=uncertain,
                    )
                ]
            log.warning("summarize 阶段失败 job=%s（%s）", job.job_id, type(exc).__name__)
            if job.fresh_summary:
                # A fresh generation has no durable generation token in the
                # existing service contract. Preserve old summaries and report
                # interruption; only another explicit user action may resample.
                landed = self._finish_stage(job.job_id, JobState.UNAVAILABLE, "internal_error")
                landed = "failed_final" if landed == "written" else landed
            else:
                landed = self._fail_and_requeue_stage(job.job_id)
            self._release(job.job_id)
            outcome = {
                "requeued": "failed",
                "failed_final": "failed",
                "cancelled": "cancelled",
            }.get(landed, "superseded")
            return [
                WorkerEvent(
                    job.job_id, job.kind, capture_id, outcome, uncertain_paid_call=uncertain
                )
            ]
        if result.action_status in (ActionStatus.ACCEPTED, ActionStatus.NOOP):
            outcome_obj = result.summary_outcome
            if outcome_obj is not None and not outcome_obj.ok:
                state, category, ev = STAGE_OUTCOME_MAP.get(
                    outcome_obj.error_category,
                    (JobState.RETRYABLE_FAILURE, "internal_error", "failed"),
                )
                landed = self._finish_stage(job.job_id, state, category)
                self._release(job.job_id)
                outcome = ev if landed == "written" else landed
                return [
                    WorkerEvent(
                        job.job_id,
                        job.kind,
                        capture_id,
                        outcome,
                        detail=outcome_obj.error_category,
                        uncertain_paid_call=uncertain,
                    )
                ]
            landed = self._finish_stage(job.job_id, JobState.COMPLETED, None)
            self._release(job.job_id)
            outcome = (
                ("completed" if result.action_status is ActionStatus.ACCEPTED else "noop")
                if landed == "written"
                else landed
            )
            return [
                WorkerEvent(
                    job.job_id, job.kind, capture_id, outcome, uncertain_paid_call=uncertain
                )
            ]
        category = result.error_category or "internal_error"
        landed = self._finish_stage(job.job_id, JobState.UNAVAILABLE, category)
        self._release(job.job_id)
        outcome = "failed" if landed == "written" else landed
        return [WorkerEvent(job.job_id, job.kind, capture_id, outcome, detail=category)]

    def _run_summarize_with_busy_retry(
        self,
        job: JobRow,
        *,
        budget: int,
        uncertain: bool,
        lease_lost: threading.Event | None = None,
    ) -> Any:
        """regenerate 的瞬时库锁重试（多写方并发下的 SQLITE_BUSY）：最多
        3 次额外尝试；**每次重试前重读 job 行**——已被取消/推进则如实抛
        原异常（交上层失败分支），计费已到预算且结果仍缺失则不再重试
        （计费不确定性纪律优先于可用性）。"""
        import inspect

        from siftark.jobs.queue import LeaseLostError

        attempts = 4
        # A human fresh retry is persisted. Do not downgrade interrupted fresh
        # work into a no-op against an older successful summary.
        fresh = job.fresh_summary
        if fresh:
            if job.cost_calls > 0 or job.attempts > 0 or job.idempotency_key.endswith(":started"):
                raise RuntimeError("interrupted manual summary requires explicit retry")
            # Persist before the model can be called. A crash before the terminal
            # cost recorder must not start a second fresh generation on restart.
            with self._guarded_queue() as (conn, _queue):
                changed = conn.execute(
                    "UPDATE jobs SET idempotency_key=? WHERE job_id=? AND owner=? "
                    "AND state='queued' AND idempotency_key=?",
                    (job.idempotency_key + ":started", job.job_id, self.owner, job.idempotency_key),
                ).rowcount
                conn.commit()
            if changed != 1:
                raise RuntimeError("manual summary claim changed before execution")
        regen = self.service.regenerate_summary
        try:
            accepts_lease = {"claim_job_id", "claim_owner", "lease_lost"} <= set(
                inspect.signature(regen).parameters
            )
        except (TypeError, ValueError):
            accepts_lease = False
        kwargs: dict[str, Any] = {"fresh": True} if fresh else {}
        if accepts_lease:
            kwargs.update(
                claim_job_id=job.job_id,
                claim_owner=self.owner,
                lease_lost=lease_lost,
            )
        for i in range(attempts):
            if lease_lost is not None and lease_lost.is_set():
                raise LeaseLostError("阶段任务租约已丢失，后续请求已停止。")
            try:
                return regen(job.capture_id, **kwargs)
            except LeaseLostError:
                raise
            except sqlite3.OperationalError as exc:
                if fresh:
                    raise
                if not _is_busy_error(exc) or i == attempts - 1:
                    raise
                time.sleep(0.02 * (2**i))

                def _op() -> JobRow | None:
                    with self._guarded_queue() as (_conn, queue):
                        return queue.get(job.job_id)

                current = _retry_busy(_op)
                if (
                    current is None
                    or current.state is not JobState.QUEUED
                    or (
                        uncertain
                        and current.cost_calls >= budget
                        and self._uncertain_paid_call(current)
                    )
                ):
                    raise  # 状态已变/预算闸门：不再重试（上层按现状落态）

    def _fail_and_requeue_stage(self, job_id: str) -> str:
        """summarize 执行异常（基础设施类）的失败落账 + 有界自愈重排队。

        与 stages._finish_stage 的确定性失败不同：异常路径走
        ``queue.transition``（attempts+1，耗尽自动 unavailable）+ 显式
        ``retry()`` 回队——多写方并发的瞬时库锁不应烧掉任务，但重试受
        max_attempts 封顶（用尽如实终态 unavailable）。返回：requeued /
        failed_final（耗尽或落终态）/ cancelled / superseded。"""

        def _op() -> str:
            with self._guarded_queue() as (_conn, queue):
                job = queue.get(job_id)
                if job is None:
                    return "failed_final"
                try:
                    landed = queue.transition(
                        job_id,
                        JobState.RETRYABLE_FAILURE,
                        error_category="internal_error",
                    )
                except Exception:  # noqa: BLE001 — 执行期间被取消/推进：如实回报
                    return "cancelled" if job.state is JobState.CANCELLED else "superseded"
                if landed.state is JobState.RETRYABLE_FAILURE:
                    try:
                        queue.retry(job_id)
                        return "requeued"
                    except Exception:  # noqa: BLE001 — attempts 耗尽：保留终态
                        return "failed_final"
                return "failed_final"  # transition 已自动落 unavailable

        return _retry_busy(_op)

    def _uncertain_paid_call(self, job: JobRow) -> bool:
        """计费不确定性判定：cost_calls>0 且该 capture 无有效摘要 artifact。

        语义同 ``service.actions._has_valid_summary_artifact``（artifacts
        行存在=曾有一版通过校验的有效摘要）；此处直查 artifacts 表避免
        私有函数耦合。结果缺失=前次付费调用结局未知。"""
        if job.capture_id is None:
            return False
        if job.fresh_summary and (job.cost_calls > 0 or job.idempotency_key.endswith(":started")):
            return True
        if job.cost_calls <= 0:
            return False
        sql = "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='summary' LIMIT 1"

        def _op() -> bool:
            with self._guarded_queue() as (conn, _queue):
                return conn.execute(sql, (job.capture_id,)).fetchone() is not None

        return not _retry_busy(_op)  # 无 artifact = 结果缺失（不确定）

    # ------------------------------------------------------------------ index

    def _execute_index(self, job: JobRow) -> list[WorkerEvent]:
        from siftark.service.indexing import index_capture_vector

        capture_id = job.capture_id
        if capture_id is None:
            self._finish_stage(job.job_id, JobState.UNAVAILABLE, "schema_mismatch")
            self._release(job.job_id)
            return [WorkerEvent(job.job_id, job.kind, None, "failed", detail="no_capture")]
        if self.embedder is None:
            # 无向量 provider：诚实等待（job 原样 queued，不冒充执行）
            self._release(job.job_id)
            return [WorkerEvent(job.job_id, job.kind, capture_id, "waiting_embedder")]
        state: str
        try:
            with self._lease_keeper(job.job_id), self._guarded_queue() as (conn, _q):
                result = index_capture_vector(
                    conn,
                    capture_id,
                    provider=self.embedder,
                    owner=self.owner,
                    stopping=self._stop.is_set,
                )
                state = str(result.state or "queued")
        except Exception as exc:  # noqa: BLE001 — 单条失败隔离（脱敏：类型名）
            log.warning("index 阶段失败 job=%s（%s）", job.job_id, type(exc).__name__)
            state = self._isolate_index_failure(job.job_id)
        if state == "completed":
            outcome = "completed"
        elif state == "cancelled":
            outcome = "cancelled"
        elif state == "requeued" or state in FAILURE_STATES:
            outcome = "failed"  # 失败已记账（attempts），重排队后可再被认领
        else:
            outcome = "superseded"
        events = [
            WorkerEvent(
                job.job_id,
                job.kind,
                capture_id,
                outcome,
                detail=None if outcome == "completed" else state,
            )
        ]
        try:
            self._release(job.job_id)
        except sqlite3.OperationalError:
            # 结果已落库；清租约锁超时仍须通知本条结果，再如实传播锁错误。
            # 此时 events 尚未返回给 run_once，不会与其 finally 通知重复。
            self._emit(events)
            raise
        return events

    def _isolate_index_failure(self, job_id: str) -> str:
        """index 执行异常的隔离收尾（同 embedder_factory._fail_isolated 纪律）：
        丢弃半批写入 → 读回状态 → 未落失败态则补一次失败转移（attempts
        语义不重复计）。锁冲突只重试短事务；失败态已提交则继续 retry，
        不再递增 attempts，锁重试耗尽时保留原认领。返回最终落点。"""

        def _op() -> str:
            with self._guarded_queue() as (conn, queue):
                if conn.in_transaction:
                    conn.rollback()
                job = queue.get(job_id)
                if job is None:
                    return "unavailable"
                if job.owner != self.owner:
                    return "superseded"
                landed = job
                if job.state is not JobState.RETRYABLE_FAILURE:
                    if job.state in FAILURE_STATES or job.state in TERMINAL_STATES:
                        return job.state.value
                    try:
                        landed = queue.transition(
                            job_id,
                            JobState.RETRYABLE_FAILURE,
                            error_category="internal_error",
                        )
                    except (IllegalTransition, JobNotFound):
                        # 用户取消/并发终态优先；数据库锁留给外层有界重试。
                        current = queue.get(job_id)
                        return current.state.value if current is not None else "unavailable"
                # 失败重排队（attempts 记账有界）：queued 后可再被认领重跑；
                # attempts 耗尽时 transition 已自动落 unavailable，retry 会
                # ValueError——如实保留终态
                if landed.state is JobState.RETRYABLE_FAILURE:
                    try:
                        queue.retry(job_id)
                        return "requeued"
                    except (IllegalTransition, ValueError, JobNotFound):
                        current = queue.get(job_id)
                        return current.state.value if current is not None else "unavailable"
                return landed.state.value

        return _retry_busy(_op)

    # ------------------------------------------------------- 落库（守卫 SQL）

    def _finish_stage(self, job_id: str, state: JobState, category: str | None) -> str:
        """阶段 job 终态落库（单行字面 SQL；**守卫 state='queued'**——取消
        检查点②：执行期间用户 cancel/他方终态优先，rowcount=0 不覆盖）。

        与 stages._finish_stage 同口径（阶段 job 不走 capture 状态机，
        queued→completed 直落；阶段完成不计 attempt），外加守卫。返回：
        ``'written'``=写入成功；``'cancelled'``/``'superseded'``=守卫拦下
        （job 已被 cancel 或被并发推进，原样保留）。
        """
        sql_done = "UPDATE jobs SET state='completed', last_error=NULL, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=? AND state='queued' AND owner=? AND (lease_expires_at IS NULL OR lease_expires_at >= ?)"  # noqa: E501
        sql_fail = "UPDATE jobs SET state=?, last_error=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=? AND state='queued' AND owner=? AND (lease_expires_at IS NULL OR lease_expires_at >= ?)"  # noqa: E501

        def _op() -> str:
            now_iso = self._now()
            with self._guarded_queue() as (conn, _queue):
                if state is JobState.COMPLETED:
                    cur = conn.execute(sql_done, (job_id, self.owner, now_iso))
                else:
                    cur = conn.execute(
                        sql_fail, (state.value, category, job_id, self.owner, now_iso)
                    )
                if cur.rowcount == 1:
                    conn.commit()
                    return "written"
                conn.rollback()
                row = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                return "superseded"
            current = str(row["state"])
            return "cancelled" if current == "cancelled" else "superseded"

        return _retry_busy(_op)

    # -------------------------------------------------------------- 事件出口

    def _emit(self, events: list[WorkerEvent]) -> None:
        """事件喂 on_event（serve 常驻消费；回调异常隔离不杀循环）。"""
        if self.on_event is None:
            return
        for event in events:
            try:
                self.on_event(event)
            except Exception:  # noqa: BLE001 — 回调异常不杀执行循环
                log.warning("on_event 回调异常（%s/%s）", event.kind, event.outcome)


# ---------------------------------------------------------------------------
# 无执行器状态判定（CLI/UI/MCP 统一消费；展示接线归主控）
# ---------------------------------------------------------------------------


def pending_worker_status(service: ClipService) -> dict[str, Any]:
    """queued 阶段任务 vs 存活执行器的判定（pending_worker 展示点）。

    判定口径：存在 queued 的 summarize/index job，且**该二 kind 任何 job
    上都没有未过期租约**（无存活执行器心跳）→ ``pending_worker=True`` +
    启动办法文案；有未过期租约（执行器在跑）→ False（任务会被下一轮
    claim 捡起，可能仍在排队属正常）。

    返修 P2-2：活租约统计**不过滤 state**——index 执行中状态已推进
    （probing/processing）而租约仍在，按 queued 过滤会漏计活执行器、
    误报 pending_worker。终态行正常路径已被 release 清 owner，崩溃遗留
    的鲜租约按「执行器近期存活」计入（心跳语义，至多多算一个租约期）。
    只读、受备份窗守卫（窗内等待窗口结束再读）。
    """
    sql_queued = "SELECT kind, COUNT(*) AS n FROM jobs WHERE kind IN ('summarize', 'translate', 'index') AND state='queued' GROUP BY kind"  # noqa: E501
    sql_live = "SELECT COUNT(DISTINCT owner) AS n FROM jobs WHERE kind IN ('summarize', 'translate', 'index') AND owner IS NOT NULL AND lease_expires_at > ?"  # noqa: E501
    sql_holders = "SELECT DISTINCT owner FROM jobs WHERE kind IN ('summarize', 'translate', 'index') AND owner IS NOT NULL AND lease_expires_at > ?"  # noqa: E501
    with service.catalog_connection() as conn:
        queued_rows = conn.execute(sql_queued).fetchall()
        now = utc_now_iso()
        live = int(conn.execute(sql_live, (now,)).fetchone()["n"])
        holders = [str(row["owner"]) for row in conn.execute(sql_holders, (now,)).fetchall()]
    counted = {str(row["kind"]): int(row["n"]) for row in queued_rows}
    queued = {
        kind: counted.get(kind, 0) for kind in KINDS if kind != "translate" or counted.get(kind, 0)
    }
    has_queued = any(queued.values())
    pending = has_queued and live == 0
    return {
        "pending_worker": pending,
        "queued": queued,
        "active_workers": live,
        "owner_ids": holders,
        "hint": WORKER_START_HINT if pending else None,
    }
