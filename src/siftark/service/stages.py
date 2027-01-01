"""自动阶段调度（R02-T10，契约 §2.6）：取得正文 → summarize → index。

职责切分（契约冻结）：

- **登记**：``register_stage_jobs`` 在 capture/import 取得可用正文后由
  orchestrator 调用，幂等键=同 capture 同 kind 已有活跃 job 不重复登记
  （防重复计费）；正文未取得不登记。
- **执行**：``run_due_stages`` 扫描 queued 阶段 job——summarize 经
  ``ClipService.regenerate_summary(capture_id)``（有效摘要已存在=noop
  零调用；T09 失败标记的条目不复用、会重新生成一次后按结果落态），
  index 交 T07 ``run_due_index_jobs``（三预算切批+arena-off、单条失败
  隔离）。执行方=webui runner 扫描（UI 流）或 CLI（``clipctl run-stages``）；
  重启后以 jobs 表为准（queued 行被下一次扫描捞起，无进程内队列）。
- **授权**：云端 provider 未获 cloud_processing → PermissionDenied →
  阶段 job **停留 queued**（等待授权；不算失败、零 LLM 调用）；本地
  oMLX 路线（policy 无 llm 块）无授权闸门，照常执行。
- 正文成功不依赖摘要成功：summarize 失败只影响该阶段 job；自动重采样
  受 ``auto_regenerate_budget`` 预算约束（默认 0=不自动，用户显式
  regenerate/fresh——T08 契约）。
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass

from siftark.jobs.queue import FRESH_SUMMARY_PREFIX
from siftark.jobs.states import JobState

__all__ = ["StageEvent", "register_stage_jobs", "run_due_stages"]

log = logging.getLogger(__name__)

#: 阶段执行单轮上限（防单次扫描长占 runner 线程）
MAX_STAGES_PER_RUN = 10

_ACTIVE_KIND_SQL = """
SELECT 1 FROM jobs
WHERE capture_id = ? AND kind = ?
  AND state IN ('queued', 'probing', 'metadata_saved', 'content_saved',
                'processing', 'awaiting_deep_read')
LIMIT 1
"""

_QUEUED_STAGE_SQL = """
SELECT job_id, resource_id, capture_id, kind FROM jobs
WHERE kind = 'summarize' AND state = 'queued' AND owner IS NULL
  AND (idempotency_key IS NULL OR idempotency_key NOT LIKE ?)
ORDER BY created_at, job_id
LIMIT ?
"""


@dataclass(frozen=True, slots=True)
class StageEvent:
    """一个阶段 job 的处理结果（SSE/日志用，脱敏）。

    ``detail``：summarize 阶段的管道级类别（no_transcript/citation_failed
    等——不是 jobs 16 类封闭集，仅供展示；jobs.last_error 用封闭类别）。
    """

    job_id: str
    kind: str
    capture_id: str | None
    outcome: str  # completed | noop | waiting_auth | failed
    detail: str | None = None


#: summarize 管道类别 → 阶段 job 落态（jobs 封闭类别）：
#: 无可摘要=无事可做（completed/noop）；模型空返回/内部错=可重试失败；
#: 引文校验拦截=确定性失败（不自动重采样，等用户显式 regenerate/fresh）
_STAGE_OUTCOME_MAP: dict[str, tuple[JobState, str | None, str]] = {
    "no_transcript": (JobState.COMPLETED, None, "noop"),
    "empty_completion": (JobState.RETRYABLE_FAILURE, "internal_error", "failed"),
    "citation_failed": (JobState.UNAVAILABLE, "citation_failed", "failed"),
    "internal_error": (JobState.RETRYABLE_FAILURE, "internal_error", "failed"),
}

for _summary_cause in (
    "budget_exceeded", "tool_budget", "evidence_unverified", "output_truncated",
    "input_limit", "input_budget", "context_limit", "timeout", "upstream_error",
    "key_missing", "key_invalid", "cloud_not_allowed", "model_unavailable",
    "model_forbidden", "model_refused", "decode_error",
):
    _STAGE_OUTCOME_MAP[_summary_cause] = (JobState.UNAVAILABLE, _summary_cause, "failed")

#: 公开别名（T13 审查低项）：worker 等执行器消费同一映射，不再 import 私有名
STAGE_OUTCOME_MAP = _STAGE_OUTCOME_MAP


def register_stage_jobs(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str,
    kinds: tuple[str, ...] = ("summarize", "index"),
) -> list[str]:
    """取得正文后登记阶段 job（幂等：同 capture 同 kind 活跃即跳过）。

    自带事务（登记独立提交；调用点常在 queue.transition 流中，不能留
    未决事务）。返回新建 job_id 列表（跳过的不含）。
    """
    from siftark.jobs import new_ulid  # 局部导入避免模块级环

    created: list[str] = []
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN")
    try:
        for kind in kinds:
            active = conn.execute(_ACTIVE_KIND_SQL, (capture_id, kind)).fetchone()
            if active is not None:
                continue
            job_id = new_ulid()
            conn.execute(
                "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions)"
                " VALUES (?, ?, ?, ?, 'queued', '{}')",
                (job_id, resource_id, capture_id, kind),
            )
            created.append(job_id)
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    if owns_transaction:
        conn.commit()
    return created


def _finish_stage(
    conn: sqlite3.Connection, job_id: str, state: JobState, category: str | None
) -> None:
    """阶段 job 终态落库（字面 SQL；失败态 last_error=封闭类别）。"""
    conn.execute("BEGIN")
    try:
        if state is JobState.COMPLETED:
            conn.execute(
                "UPDATE jobs SET state='completed', last_error=NULL,"
                " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
                (job_id,),
            )
        else:
            conn.execute(
                "UPDATE jobs SET state=?, last_error=?,"
                " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
                (state.value, category, job_id),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def run_due_stages(service, *, limit: int = MAX_STAGES_PER_RUN) -> list[StageEvent]:
    """扫描并执行 queued 的 summarize 阶段 job（index 批量交 T07）。

    runner/CLI 调用；重启安全（状态全在 jobs 表）。
    """
    from siftark.policy.gate import PermissionDenied
    from siftark.service.actions import ActionStatus

    events: list[StageEvent] = []
    # R02-T19：受备份窗协调的连接（原 service._connect 裸连会让阶段扫描
    # 在备份窗内继续写 jobs 表）——同 _session 纪律，窗内等待、窗后放行
    with service.catalog_connection() as conn:
        rows = conn.execute(_QUEUED_STAGE_SQL, (FRESH_SUMMARY_PREFIX + "%", limit)).fetchall()
        for row in rows:
            job_id, kind, capture_id = row["job_id"], row["kind"], row["capture_id"]
            if capture_id is None:
                _finish_stage(conn, job_id, JobState.UNAVAILABLE, "schema_mismatch")
                events.append(StageEvent(job_id, kind, None, "failed"))
                continue
            try:
                result = service.regenerate_summary(capture_id)
            except PermissionDenied:
                # 云端未授权：停留 queued 等授权（零 LLM 调用，不算失败）
                events.append(StageEvent(job_id, kind, capture_id, "waiting_auth"))
                continue
            except Exception as exc:  # noqa: BLE001 — 单阶段失败不拖垮扫描
                log.warning("summarize 阶段失败（%s：%s）", type(exc).__name__, exc)
                _finish_stage(conn, job_id, JobState.RETRYABLE_FAILURE, "internal_error")
                events.append(StageEvent(job_id, kind, capture_id, "failed"))
                continue
            status = result.action_status
            if status in (ActionStatus.ACCEPTED, ActionStatus.NOOP):
                outcome_obj = result.summary_outcome
                if outcome_obj is not None and not outcome_obj.ok:
                    # R02-T12 审查修复：内容级失败不得显示为阶段完成——
                    # 按管道类别独立落态（G-A9「失败阶段独立显示」）
                    state, category, ev = _STAGE_OUTCOME_MAP.get(
                        outcome_obj.error_category,
                        (JobState.RETRYABLE_FAILURE, "internal_error", "failed"),
                    )
                    _finish_stage(conn, job_id, state, category)
                    events.append(
                        StageEvent(job_id, kind, capture_id, ev, detail=outcome_obj.error_category)
                    )
                    continue
                _finish_stage(conn, job_id, JobState.COMPLETED, None)
                outcome = "completed" if status is ActionStatus.ACCEPTED else "noop"
                events.append(StageEvent(job_id, kind, capture_id, outcome))
            else:
                category = result.error_category or "internal_error"
                _finish_stage(conn, job_id, JobState.UNAVAILABLE, category)
                events.append(StageEvent(job_id, kind, capture_id, "failed"))

    # index 阶段批量执行（T07 执行器；单条失败隔离在内部处理）。
    # R02-T19：run_due_index_jobs 自开连接写 vec_docs/jobs——包进备份窗
    # 守卫，与上面的 catalog_connection 同纪律（否则备份窗内派生索引仍在写）
    provider = service.embedder
    if provider is None:
        from siftark.search.embedder_factory import lazy_embedder

        provider = lazy_embedder()
    if provider is not None:
        from siftark.search.embedder_factory import run_due_index_jobs

        with service._write_coord.session_guard():  # noqa: SLF001 — 同包协作
            report = run_due_index_jobs(service.cfg, provider)
        for item in report.executed:
            events.append(StageEvent(item.job_id, "index", item.capture_id, "completed"))
        for item in report.failed:
            events.append(StageEvent(item.job_id, "index", item.capture_id, "failed"))
    return events
