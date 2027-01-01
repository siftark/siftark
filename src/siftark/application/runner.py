"""单后台线程异步执行器：分钟级任务（深读）的投递 + 完成事件广播。

设计要点（P07 设计规格 §7）：
- 进程内单线程 FIFO 队列（单用户本地场景，无外部队件）；
- fn 执行完毕（或异常）后把事件广播给全部 SSE 订阅者（T3）；
- 进程崩溃会遗留卡在 processing 的 job——``recover_stale_jobs`` 在服务
  启动时把超时者如实降级 retryable_failure（铁律 6：不假装没发生）。

R02-T19 写入协调：``pause_and_drain`` / ``resume`` 供备份端点在快照前
暂停取新任务并等在跑任务结束（分钟级深读在 runner 线程里写文件资产，
单靠 service 备份窗拦不住已开跑任务的文件写——两级协调见 service.backup）。
"""

from __future__ import annotations

import logging
import queue
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from siftark.jobs import JobQueue, JobState

__all__ = ["JobRunner", "recover_stale_jobs"]

log = logging.getLogger(__name__)

#: processing 态超过该时长即视为上次进程的遗留（崩溃恢复阈值）
STALE_MINUTES = 30

#: pause_and_drain 的默认等待上限（秒）：在跑任务超时未结束 → 如实 False
DEFAULT_DRAIN_TIMEOUT_SECONDS = 30.0

_TASK = tuple[Callable[[], dict[str, Any] | None] | None, dict[str, Any]]


class JobRunner:
    """Bounded dual-lane FIFO executor sharing one backup drain gate.

    - Default/AI lane (``submit``): slow remote work (summarize/translate/deep-read).
    - Fast index lane (``submit_index``): local indexing work, never HOL-blocked
      by slow remote LLM jobs.

    Both lanes share ``_pause_cond``, ``_paused``, and ``_active`` so
    :meth:`pause_and_drain` waits for BOTH lanes to drain completely before a
    backup snapshot starts.
    """

    def __init__(self) -> None:
        self._q: queue.Queue[_TASK] = queue.Queue()
        self._fast_q: queue.Queue[_TASK] = queue.Queue()
        self._capture_q: queue.Queue[_TASK] = queue.Queue()
        self._subs: list[queue.Queue[dict[str, Any]]] = []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._fast_thread: threading.Thread | None = None
        self._capture_thread: threading.Thread | None = None
        self._stop = threading.Event()
        # R02-T19：暂停投递 + 在跑计数（备份写入协调；三泳道共享）
        self._pause_cond = threading.Condition()
        self._paused = False
        self._active = 0
        self._resource_tasks: dict[str, int] = {}

    def start(self) -> None:
        """幂等启动（重复调用不建第二个线程）。"""
        with self._lock:
            if (
                self._thread is not None
                and self._fast_thread is not None
                and self._capture_thread is not None
            ):
                return
            self._stop.clear()
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._loop, name="clip-job-runner", daemon=True
                )
                self._thread.start()
            if self._fast_thread is None:
                self._fast_thread = threading.Thread(
                    target=self._fast_loop, name="clip-job-runner-fast", daemon=True
                )
                self._fast_thread.start()
            if self._capture_thread is None:
                self._capture_thread = threading.Thread(
                    target=self._capture_loop, name="clip-job-runner-capture", daemon=True
                )
                self._capture_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._q.put((None, {}))  # 哨兵：唤醒阻塞在 get 的线程
        self._fast_q.put((None, {}))
        self._capture_q.put((None, {}))
        # R02-T19：也唤醒暂停等待中的 worker（stop 优先于 paused）
        with self._pause_cond:
            self._pause_cond.notify_all()
        with self._lock:
            threads = (self._thread, self._fast_thread, self._capture_thread)
        deadline = time.monotonic() + max(0.0, timeout)
        for thread in threads:
            if thread is not None:
                remaining = max(0.0, deadline - time.monotonic())
                thread.join(remaining)
        with self._lock:
            self._thread = None
            self._fast_thread = None
            self._capture_thread = None

    def submit(self, fn: Callable[[], dict[str, Any] | None], *, event: dict[str, Any]) -> None:
        """投递任务：fn() 的返回 dict 合并进 event 后广播；异常广播 ok=False。

        R02-T19：暂停期间照常入队（不拒绝请求）——任务在恢复后执行，
        「备份窗内零新写」由暂停取任务 + service 备份窗双重保证。
        """
        self._enqueue(self._q, fn, event=event)

    def submit_index(
        self, fn: Callable[[], dict[str, Any] | None], *, event: dict[str, Any]
    ) -> None:
        """Submit fast local index work onto the dedicated non-blocking lane."""
        self._enqueue(self._fast_q, fn, event=event)

    def submit_capture(
        self, fn: Callable[[], dict[str, Any] | None], *, event: dict[str, Any]
    ) -> None:
        """Submit concurrency-1 background video capture work onto its dedicated lane."""
        self._enqueue(self._capture_q, fn, event=event)

    def _enqueue(
        self,
        target_q: queue.Queue[_TASK],
        fn: Callable[[], dict[str, Any] | None],
        *,
        event: dict[str, Any],
    ) -> None:
        event = dict(event)
        rid = event.get("resource_id")
        if rid:
            with self._lock:
                self._resource_tasks[rid] = self._resource_tasks.get(rid, 0) + 1
        target_q.put((fn, event))

    def has_resource(self, resource_id: str) -> bool:
        """Include queued and paused tasks as well as currently running work."""
        with self._lock:
            return self._resource_tasks.get(resource_id, 0) > 0

    def _release_resource(self, event: dict[str, Any]) -> None:
        rid = event.get("resource_id")
        if rid:
            with self._lock:
                left = self._resource_tasks.get(rid, 0) - 1
                if left > 0:
                    self._resource_tasks[rid] = left
                else:
                    self._resource_tasks.pop(rid, None)

    def set_after_task(self, hook: Callable[[], None]) -> None:
        """R02-T10：任务完成后回调（阶段调度扫描挂点；异常隔离不影响主任务）。"""
        self._after_task = hook

    _after_task: Callable[[], None] | None = None

    # ------------------------------------------------- R02-T19 备份写入协调

    def pause_and_drain(self, timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS) -> bool:
        """暂停取新任务并等在跑任务结束（备份快照前的任务级协调）。

        语义：置暂停标志后，worker 不再开始执行新取出的任务（已出队但
        未执行的任务停在恢复位）；等 ``_active``（正在执行的任务数）归零。
        返回 True=在跑任务已全部结束，可以快照；False=超时（调用方**不得**
        继续备份，且仍须调 :meth:`resume` 恢复运行）。

        注意：不得从 runner 任务内部调用（任务等自己结束 = 死等超时）。
        """
        with self._pause_cond:
            self._paused = True
            deadline = time.monotonic() + timeout
            while self._active > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._pause_cond.wait(remaining)
            return True

    def resume(self) -> None:
        """恢复任务执行（pause_and_drain 之后必调；失败路径也要调）。"""
        with self._pause_cond:
            self._paused = False
            self._pause_cond.notify_all()

    def active_tasks(self) -> int:
        """正在执行的任务数（诊断/测试用）。"""
        with self._pause_cond:
            return self._active

    def paused(self) -> bool:
        """是否处于暂停取任务状态（诊断/测试用）。"""
        with self._pause_cond:
            return self._paused

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=100)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def pending(self) -> int:
        return self._q.qsize() + self._fast_q.qsize() + self._capture_q.qsize()

    def _loop(self) -> None:
        self._run_loop(self._q, run_after_task=True)

    def _fast_loop(self) -> None:
        self._run_loop(self._fast_q, run_after_task=False)

    def _capture_loop(self) -> None:
        self._run_loop(self._capture_q, run_after_task=True)

    def _run_loop(self, target_q: queue.Queue[_TASK], *, run_after_task: bool) -> None:
        while not self._stop.is_set():
            fn, event = target_q.get()
            if fn is None:
                continue
            # R02-T19：暂停期取出的任务停在恢复位（不执行、不计 active）；
            # 「检查暂停 + 计数」在同一锁内原子完成，pause_and_drain 不会
            # 漏数已开始执行的任务
            with self._pause_cond:
                while self._paused and not self._stop.is_set():
                    self._pause_cond.wait()
                if self._stop.is_set():
                    self._release_resource(event)
                    continue
                self._active += 1
            try:
                payload = dict(event)
                try:
                    result = fn()
                except Exception as exc:  # noqa: BLE001 — 执行期异常如实广播（上游已脱敏）
                    log.exception("job runner task failed")
                    payload.update({"ok": False, "error": str(exc)[:200]})
                else:
                    payload["ok"] = True
                    if isinstance(result, dict):
                        payload.update(result)
                self._broadcast(payload)
            finally:
                self._release_resource(event)
                with self._pause_cond:
                    self._active -= 1
                    self._pause_cond.notify_all()
            # R02-T10：任务后扫描 queued 阶段 job（summarize/index 拉起；
            # 异常隔离——阶段失败不拖垮 runner 线程）
            if (
                run_after_task
                and self._after_task is not None
                and event.get("type") != "stage_scan"
            ):
                try:
                    self._after_task()
                except Exception:  # noqa: BLE001
                    log.exception("after_task hook failed")

    def broadcast(self, event: dict[str, Any]) -> None:
        """公开广播（R02-T10 阶段事件等非任务来源的 SSE 注入）。"""
        self._broadcast(event)

    def _broadcast(self, event: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs)
        for sub in subs:
            try:
                sub.put_nowait(event)
            except queue.Full:
                log.warning("SSE 订阅者队列满，丢弃事件（慢消费者）")


def recover_stale_jobs(
    conn: sqlite3.Connection,
    queue: JobQueue,
    *,
    stale_minutes: int = STALE_MINUTES,
) -> int:
    """把 updated_at 早于阈值的 processing 态 job 降级 retryable_failure。

    走 ``queue.transition``（状态机白名单校验），非法转移如实跳过计数；
    error_category 用 ``internal_error``（崩溃遗留属内部错误；类别表内
    已存在的值）。返回降级条数。
    """
    cutoff = (datetime.now(UTC) - timedelta(minutes=stale_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT job_id FROM jobs WHERE state = 'processing' AND kind != 'asr' AND updated_at < ?",
        (cutoff,),
    ).fetchall()
    demoted = 0
    for row in rows:
        try:
            queue.transition(
                row["job_id"], JobState.RETRYABLE_FAILURE, error_category="internal_error"
            )
        except Exception:  # noqa: BLE001 — IllegalTransition/脏数据：如实跳过
            log.warning("stale job %s 降级跳过", row["job_id"])
            continue
        demoted += 1
    return demoted
