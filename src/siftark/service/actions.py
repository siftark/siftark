"""重试 / 重抓 / 摘要重生成三动作（R02-T08，契约 §2.4 冻结语义）。

三个**独立**动作，统一 ``ActionResult`` 信封（内部返回与 HTTP 序列化
同构——``to_json()`` 只含契约字段；``summary_outcome`` 为内部程序化消费
的附加引用，不进序列化）：

- :func:`retry`：仅当最新非 duplicate job 处于 ``retryable_failure``。
  自动重试类别冻结为 ``{network_error, rate_limited}``（现行 5xx/超时/
  DNS/429 映射均落此二类）；``captcha_detected / template_changed /
  decode_error / internal_error`` 允许显式点击重试，next_action 注明
  可能需要人工/代码修复；``needs_login / needs_client / needs_file /
  unavailable`` → ``rejected`` 并给人工下一步（不盲目重试，任务卡）。
  尝试记账沿用 jobs 既有语义：**进入 retryable_failure 时 attempts+1**
  （JobQueue.transition），重试入队不重复计数——每轮重跑恰好消耗一次
  配额，``max_attempts`` 即总执行次数上限。次数耗尽 → ``rejected``。
- :func:`refetch`：同一资源创建**新 capture**（旧 capture/原件不动，
  铁律 4）；显式动作绕过「重复提交即返回」；新 job 继承该资源最近真实
  job 的权限快照（原始 JSON 串读-改-写，用户已给的授权不因重抓丢失）。
- :func:`regenerate_summary`：只影响指定 capture 的派生摘要。
  ``fresh=False`` 且有效摘要（catalog 有 kind=summary artifact）存在 →
  ``noop`` 零 LLM 调用；``fresh=True`` 受控代际标记（generation id，
  ``summarize_resource(generation=…)`` 缓存键追加代际成分）：本次绕过
  缓存**恰好一次**，标准键上的有效条目原样保留（有效摘要仍按 source
  hash + model + prompt_version 复用不变；旧通过版本不丢）。

冲突语义：资源有任何**运行中**（queued/probing/metadata_saved/
content_saved/processing）非 duplicate job → ``conflict``，不重复入队。

进程重启：本模块不引入任何进程内队列/状态——全部事实在 jobs 表，
重启后以数据库为准（沿用 ``JobQueue.recover()`` 的断点回退语义）。

自动重采样预算：``AUTO_REGENERATE_BUDGET`` 模块常量（默认 0 = 未配置
即不自动，regenerate 只能显式触发）；``auto_regenerate_budget(policy)``
读 policy 覆盖（当前 policy schema v1 无该字段，经 getattr 容错探读——
主控后续加字段即自动生效）。预算按标准缓存键条目记账
（``auto_regenerates`` 字段，管道重写不重置），持久于库缓存目录，
重启不丢。

SQL 一律字面语句 + 参数绑定；连接由调用方管理（orchestrator ``_session``
模式：每动作一个短生命周期连接）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from siftark.adapters.capture import CaptureOutcome
from siftark.jobs import FAILURE_STATES, JobQueue, JobRow, JobState
from siftark.jobs.guidance import next_action_text
from siftark.jobs.states import RUNNING_STATES, is_duplicate_marker
from siftark.jobs.ulid import new_ulid
from siftark.summarize.llm import LlmProvider
from siftark.summarize.pipeline import (
    SummarizeOutcome,
    bump_auto_regenerates,
    read_auto_regenerates,
    summarize_resource,
    summary_cache_key,
)

__all__ = [
    "AUTO_REGENERATE_BUDGET",
    "AUTO_RETRY_CATEGORIES",
    "ActionStatus",
    "ActionResult",
    "FetchExecutor",
    "MANUAL_RETRY_NOTE_CATEGORIES",
    "RUNNING_STATES",
    "auto_regenerate_budget",
    "refetch",
    "regenerate_summary",
    "retry",
    "retry_stage",
]


# ---------------------------------------------------------------------------
# 信封（契约 §2.4：action_status 封闭枚举，与 JobState/error_category 不混淆）
# ---------------------------------------------------------------------------


class ActionStatus(StrEnum):
    """动作层状态全集（封闭，T08/T10 前端共同消费）。"""

    ACCEPTED = "accepted"  # 已受理/已入队
    DUPLICATE = "duplicate"  # 重复提交幂等返回（capture_url 既有语义）
    CONFLICT = "conflict"  # 运行中已有活跃任务，拒绝重复
    REJECTED = "rejected"  # 前置条件不满足（message 给原因）
    UNKNOWN_RESOURCE = "unknown_resource"
    UNKNOWN_CAPTURE = "unknown_capture"
    NOOP = "noop"  # 无事可做（如有效摘要已存在且未 fresh）


#: ok=True 的动作状态（受理成功/幂等返回/无事可做；其余 ok=False）
_OK_STATUSES: frozenset[ActionStatus] = frozenset(
    {ActionStatus.ACCEPTED, ActionStatus.DUPLICATE, ActionStatus.NOOP}
)


@dataclass(frozen=True)
class ActionResult:
    """三动作统一返回信封（契约 §2.4 字段，HTTP 序列化同构）。

    - ``ok``：动作受理是否成功（accepted/duplicate/noop → True）；
    - ``error_category``：**jobs 16 类封闭集**之一（若适用）——仅失败态
      job 相关时给出；摘要管道自身类别（no_transcript/citation_failed
      等）不在此列，走 message/next_action 文本（T10 阶段 job 化后归位）；
    - ``summary_outcome``：regenerate 的管道结果（内部程序化消费，不进
      ``to_json`` 序列化）。
    """

    ok: bool
    action_status: ActionStatus
    next_action: str
    message: str
    resource_id: str | None = None
    capture_id: str | None = None
    job_id: str | None = None
    job_state: str | None = None
    error_category: str | None = None
    summary_outcome: SummarizeOutcome | None = None

    def to_json(self) -> dict[str, Any]:
        """HTTP 同构序列化（None 可选字段省略；summary_outcome 不外发）。"""
        payload: dict[str, Any] = {
            "ok": self.ok,
            "action_status": self.action_status.value,
            "next_action": self.next_action,
            "message": self.message,
        }
        for key in ("resource_id", "capture_id", "job_id", "job_state", "error_category"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload


# ---------------------------------------------------------------------------
# 冻结常量
# ---------------------------------------------------------------------------

#: 自动重试类别（契约 v1.1 冻结：5xx/超时/DNS/429 现行均落此二类）
AUTO_RETRY_CATEGORIES: frozenset[str] = frozenset({"network_error", "rate_limited"})

#: 允许显式重试但 next_action 注明「可能需要人工/代码修复」的类别
MANUAL_RETRY_NOTE_CATEGORIES: frozenset[str] = frozenset(
    {"captcha_detected", "template_changed", "decode_error", "internal_error"}
)

#: 自动重采样次数预算（模块常量；0 = 未配置即不自动，只能显式触发）
AUTO_REGENERATE_BUDGET = 0


def auto_regenerate_budget(policy: object) -> int:
    """生效的自动重采样预算：policy 覆盖 > 模块常量。

    policy schema v1（additionalProperties=false）尚无该字段——经
    ``getattr`` 容错探读，主控后续在 policy 节（如 ``summarize`` 或
    ``retry``）加入 ``auto_regenerate_budget`` 整数字段即自动生效，
    本模块无需改动。非法值（负数/不可解析）一律回退常量（宁保守）。
    """
    override = getattr(policy, "auto_regenerate_budget", None)
    if override is None:
        return AUTO_REGENERATE_BUDGET
    try:
        value = int(override)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return AUTO_REGENERATE_BUDGET
    return max(0, value)


#: 抓取执行器：动作层入队后由它跑平台管道（生产=orchestrator 平台分派；
#: 测试注入 fake）。签名 (conn, queue, job_id, resource_id) -> CaptureOutcome。
FetchExecutor = Callable[[sqlite3.Connection, JobQueue, str, str], CaptureOutcome]


# ---------------------------------------------------------------------------
# 内部工具（不依赖 orchestrator——避免与主控挂接时成环）
# ---------------------------------------------------------------------------


def _real_jobs(jobs: list[JobRow]) -> list[JobRow]:
    return [job for job in jobs if not is_duplicate_marker(job.state, job.last_error)]


def _latest_real(jobs: list[JobRow]) -> JobRow | None:
    """最新真实 **capture** job（R02-T12 审查修复：阶段 job 不参与
    retry 对象选择与 refetch 权限继承——否则抓取管道会在 kind=summarize
    的行上跑、无 approve 场景继承到空快照）。"""
    real = [job for job in _real_jobs(jobs) if job.kind == "capture"]
    return real[-1] if real else None


def _running_job(jobs: list[JobRow]) -> JobRow | None:
    """运行中的**获取**任务（R02-T10：阶段 job 不算——capture 已完成时
    queued 的 summarize/index 不应阻塞 retry/refetch）。"""
    # Ignore superseded ownerless queues and stale older non-queued jobs once a
    # newer capture job has completed, while live-leased jobs still block.
    now = datetime.now(UTC)
    saw_completed = False
    for job in reversed(jobs):
        if job.kind != "capture":
            continue
        if is_duplicate_marker(job.state, job.last_error):
            continue
        if job.state is JobState.COMPLETED:
            saw_completed = True
            continue
        if job.state not in RUNNING_STATES:
            continue
        has_live_lease = False
        if job.owner and job.lease_expires_at:
            try:
                has_live_lease = (
                    datetime.fromisoformat(job.lease_expires_at.replace("Z", "+00:00")) > now
                )
            except (TypeError, ValueError):
                has_live_lease = False
        if job.state is JobState.QUEUED:
            if has_live_lease:
                return job
            continue
        if not saw_completed or has_live_lease:
            return job
    latest = _latest_real(jobs)
    return latest if latest and latest.state in RUNNING_STATES else None


def _result(
    status: ActionStatus,
    *,
    message: str,
    next_action: str,
    resource_id: str | None = None,
    capture_id: str | None = None,
    job_id: str | None = None,
    job_state: JobState | None = None,
    error_category: str | None = None,
    summary_outcome: SummarizeOutcome | None = None,
) -> ActionResult:
    return ActionResult(
        ok=status in _OK_STATUSES,
        action_status=status,
        next_action=next_action,
        message=message,
        resource_id=resource_id,
        capture_id=capture_id,
        job_id=job_id,
        job_state=job_state.value if job_state is not None else None,
        error_category=error_category,
        summary_outcome=summary_outcome,
    )


def _state_next_action(state: JobState, category: str | None = None) -> str:
    """Explicit retries give action-specific recovery instructions for four states."""
    if state is JobState.NEEDS_LOGIN:
        return "需要登录态：等待用户用 ego-browser 路线刷新凭证后再 refetch"
    if state is JobState.NEEDS_CLIENT:
        return "需要客户端/渲染环境（或该平台适配器未就绪）：人工取得内容后走文件导入"
    if state is JobState.RETRYABLE_FAILURE:
        return f"可重试失败：{category or '未知类别'}"
    if state is JobState.UNAVAILABLE:
        return f"当前不可取得（人工检查后可 refetch 重抓）：{category or '未知类别'}"
    return next_action_text(state, category)


_MANUAL_STATE_NEXT: dict[JobState, str] = {
    JobState.NEEDS_LOGIN: "凭证刷新后用 refetch 重抓（retry 不适用于登录墙）",
    JobState.NEEDS_CLIENT: "人工在客户端取得内容后走文件导入（retry 不适用于渲染环境缺失）",
    JobState.NEEDS_FILE: "人工提供文件走导入路线（retry 不适用于文件缺失）",
    JobState.UNAVAILABLE: "人工检查可达性/授权后用 refetch 重抓（retry 不适用于不可得）",
}


def _retry_category_note(category: str | None) -> str:
    """retryable_failure 类别 → next_action 注记（自动类别 vs 人工类别）。"""
    if category in AUTO_RETRY_CATEGORIES:
        return "自动重试类别（network_error/rate_limited）：已重新执行抓取"
    if category in MANUAL_RETRY_NOTE_CATEGORIES:
        return (
            f"该失败类别（{category}）通常需要人工或代码修复：已按显式请求重跑，"
            "若再失败请人工处理（验证码/模板变化/解码/内部错误不会因重试自愈）"
        )
    return f"非自动重试类别（{category or '未知'}）：已按显式请求重跑，失败请人工核查"


def _envelope_after_execution(
    resource_id: str,
    job_id: str,
    outcome: CaptureOutcome,
    job: JobRow,
) -> ActionResult:
    """executor 跑完后的 accepted 信封（job 状态以库为准，诚实反映落点）。"""
    category = job.last_error if job.state in FAILURE_STATES else None
    if category == "duplicate":  # 防御：执行落点不应是 duplicate 标记
        category = None
    return _result(
        ActionStatus.ACCEPTED,
        resource_id=resource_id,
        capture_id=outcome.capture_id,
        job_id=job_id,
        job_state=job.state,
        error_category=category,
        message=f"已执行：job 终态 {job.state.value}" + (f"（{category}）" if category else ""),
        next_action=_state_next_action(job.state, category),
    )


# ---------------------------------------------------------------------------
# 动作一：retry
# ---------------------------------------------------------------------------


def retry(
    conn: sqlite3.Connection,
    queue: JobQueue,
    resource_id: str,
    *,
    executor: FetchExecutor | None = None,
    library_root: str | Path | None = None,
) -> ActionResult:
    """对资源最新非 duplicate job 的失败重试（契约 §2.4）。

    :param executor: 抓取执行器（生产=orchestrator 平台分派闭包；
        None=只入队不执行，交给 runner/CLI 拉起）。执行器异常向上传播
        （job 停留 queued，可再拉起——不把执行失败伪装成动作失败）。
    """
    jobs = queue.get_by_resource(resource_id)
    if not jobs:
        return _result(
            ActionStatus.UNKNOWN_RESOURCE,
            message=f"资源不存在: {resource_id}",
            next_action="先 capture 提交该资源",
        )
    running = _running_job(jobs)
    if running is not None:
        return _result(
            ActionStatus.CONFLICT,
            resource_id=resource_id,
            job_id=running.job_id,
            job_state=running.state,
            message=f"该资源已有运行中任务（job {running.state.value}），拒绝重复入队",
            next_action="等待当前任务完成后再操作（get_status 查看进度）",
        )

    latest = _latest_real(jobs)
    if latest is None:
        return _result(
            ActionStatus.REJECTED,
            resource_id=resource_id,
            message="该资源只有 duplicate 标记行，没有可重试的真实任务",
            next_action="用 refetch 发起一次新的获取",
        )
    state = latest.state

    if state is JobState.RETRYABLE_FAILURE:
        if latest.attempts >= latest.max_attempts:
            return _result(
                ActionStatus.REJECTED,
                resource_id=resource_id,
                job_id=latest.job_id,
                job_state=state,
                error_category=latest.last_error,
                message=(
                    f"重试次数已耗尽（attempts={latest.attempts}, "
                    f"max_attempts={latest.max_attempts}）"
                ),
                next_action="人工检查后用 refetch 发起新获取（新 job 重新计数）",
            )
        category = latest.last_error
        note = _retry_category_note(category)
        queue.retry(latest.job_id)  # retryable_failure → queued（attempts 记账在失败时）
        if executor is not None:
            outcome = executor(conn, queue, latest.job_id, resource_id)
            if outcome.state is JobState.COMPLETED and outcome.capture_id:
                from siftark.service.stages import finalize_content_ready

                finalize_content_ready(
                    conn,
                    Path(library_root) if library_root is not None else None,
                    resource_id,
                    outcome.capture_id,
                )
            job = queue.get(latest.job_id) or latest
            executed = _envelope_after_execution(resource_id, latest.job_id, outcome, job)
            return replace(executed, next_action=f"{note}；{executed.next_action}")
        return _result(
            ActionStatus.ACCEPTED,
            resource_id=resource_id,
            job_id=latest.job_id,
            job_state=JobState.QUEUED,
            error_category=category,
            message=(
                f"已入队重试（attempts {latest.attempts}/{latest.max_attempts}），等待执行器拉起"
            ),
            next_action=note,
        )

    if state in _MANUAL_STATE_NEXT:
        return _result(
            ActionStatus.REJECTED,
            resource_id=resource_id,
            job_id=latest.job_id,
            job_state=state,
            error_category=latest.last_error,
            message=(
                f"最新任务处于 {state.value}（{latest.last_error or '未知类别'}）："
                "需要人工动作的状态不盲目重试"
            ),
            next_action=_MANUAL_STATE_NEXT[state],
        )

    if state is JobState.COMPLETED:
        return _result(
            ActionStatus.REJECTED,
            resource_id=resource_id,
            job_id=latest.job_id,
            job_state=state,
            message="最新任务已完成，没有可重试的失败",
            next_action="要重新获取内容请用 refetch（创建新 capture）",
        )
    if state is JobState.PARTIAL:
        return _result(
            ActionStatus.REJECTED,
            resource_id=resource_id,
            job_id=latest.job_id,
            job_state=state,
            error_category=latest.last_error,
            message=f"部分取得（{latest.last_error or '未知类别'}）不是可重试失败",
            next_action="要完整重抓请用 refetch（新 capture）",
        )
    if state is JobState.CANCELLED:
        return _result(
            ActionStatus.REJECTED,
            resource_id=resource_id,
            job_id=latest.job_id,
            job_state=state,
            message="最新任务已取消（旧 job 不复活，states 白名单语义）",
            next_action="重新获取请用 refetch 或重新提交 URL",
        )
    if state is JobState.AWAITING_DEEP_READ:
        return _result(
            ActionStatus.REJECTED,
            resource_id=resource_id,
            job_id=latest.job_id,
            job_state=state,
            message="最新任务停在深读授权门（非失败态，无可重试对象）",
            next_action="approve_deep_read 授权后 deep-read，或 refetch 重抓",
        )
    # 防御：运行中已在开头拦截；此处不可达（14 态全覆盖）
    msg = f"unhandled job state {state!r}"
    raise ValueError(msg)


# ---------------------------------------------------------------------------
# 动作二：refetch
# ---------------------------------------------------------------------------


def refetch(
    conn: sqlite3.Connection,
    queue: JobQueue,
    resource_id: str,
    *,
    executor: FetchExecutor | None = None,
    library_root: str | Path | None = None,
) -> ActionResult:
    """同资源创建新 capture 的显式重抓（绕过「重复提交即返回」）。

    旧 capture 与原件不动（铁律 4：每次抓取生成新 capture，不覆盖旧
    快照）；新 job 继承该资源最近真实 job 的权限快照。
    """
    jobs = queue.get_by_resource(resource_id)
    if not jobs:
        return _result(
            ActionStatus.UNKNOWN_RESOURCE,
            message=f"资源不存在: {resource_id}",
            next_action="先 capture 提交该资源",
        )
    running = _running_job(jobs)
    if running is not None:
        return _result(
            ActionStatus.CONFLICT,
            resource_id=resource_id,
            job_id=running.job_id,
            job_state=running.state,
            message=f"该资源已有运行中任务（job {running.state.value}），拒绝重复入队",
            next_action="等待当前任务完成后再操作（get_status 查看进度）",
        )

    # 0.12.0 capture 级授权隔离：重抓新建的 capture 任务绝不继承旧版本的
    # asr/vision 权限快照，统一按当前 policy 默认值签发全新快照。
    job_id = queue.new_job(resource_id, permissions_json=None)
    if executor is not None:
        outcome = executor(conn, queue, job_id, resource_id)
        if outcome.state is JobState.COMPLETED and outcome.capture_id:
            from siftark.service.stages import finalize_content_ready

            finalize_content_ready(
                conn,
                Path(library_root) if library_root is not None else None,
                resource_id,
                outcome.capture_id,
            )
        job = queue.get(job_id)
        assert job is not None  # new_job 刚插入
        return _envelope_after_execution(resource_id, job_id, outcome, job)
    return _result(
        ActionStatus.ACCEPTED,
        resource_id=resource_id,
        job_id=job_id,
        job_state=JobState.QUEUED,
        message="refetch 已受理：新 job 已入队（等待执行器拉起），旧 capture 不动",
        next_action="等待执行器执行（或 CLI/runner 拉起 queued job）",
    )


# ---------------------------------------------------------------------------
# 动作三：regenerate_summary
# ---------------------------------------------------------------------------


def _summary_next_action(outcome: SummarizeOutcome) -> str:
    """摘要 Outcome → 下一步文案（本地精简版，口径同 orchestrator.
    summarize_next_action）。"""
    if outcome.ok:
        return "摘要已入库且引用校验通过，可 search/read"
    if outcome.error_category == "no_transcript":
        return "没有可摘要的转写文本：先 approve asr 并 deep-read（或等平台字幕入库）"
    if outcome.error_category == "citation_failed":
        return (
            f"摘要作废：{outcome.citations_valid}/{outcome.citations_total} 处引用通过；"
            "可 fresh=True 重采样或换模型重试"
        )
    if outcome.error_category == "empty_completion":
        return "模型返回空摘要：检查 LLM 服务后重试"
    from siftark.agent.failures import summary_failure_guide

    guide = summary_failure_guide(outcome.error_category)
    if guide:
        return guide
    return f"摘要未完成（{outcome.error_category}）：检查 LLM 服务后重试"


def _has_valid_summary_artifact(conn: sqlite3.Connection, capture_id: str) -> bool:
    """该 capture 是否已有成功落库的摘要（失败作废不写 artifacts——
    T09 语义；artifacts 行存在 = 曾有一版通过校验的有效摘要）。"""
    row = conn.execute(
        "SELECT 1 FROM artifacts WHERE capture_id = ? AND kind = 'summary' LIMIT 1",
        (capture_id,),
    ).fetchone()
    return row is not None


def regenerate_summary(
    conn: sqlite3.Connection,
    *,
    library_root: str | Path,
    capture_id: str,
    provider: LlmProvider,
    policy: object = None,
    fresh: bool = False,
    auto: bool = False,
    request_gate: Callable[[], None] | None = None,
    claim_job_id: str | None = None,
    claim_owner: str | None = None,
    lease_lost: object | None = None,
) -> ActionResult:
    """对指定 capture 重新生成派生摘要（契约 §2.4）。

    :param fresh: True=受控代际标记绕过缓存**一次**（新 generation id →
        独立缓存键；标准键上的有效条目与旧通过版本原样保留）。
    :param auto: True=自动重采样路径（T10 阶段调度用）：受
        ``auto_regenerate_budget(policy)`` 预算约束——未配置（默认 0）或
        已耗尽 → ``rejected``（自动路径永不 fresh；显式点击不受预算限制）。
    :param provider: LLM provider（orchestrator 语境走 default_llm_provider；
        云端 provider 的 cloud_processing 快照包裹归 orchestrator 挂接层）。
    """
    from siftark.jobs.queue import LeaseLostError, utc_now_iso

    if fresh and auto:
        msg = "fresh 与 auto 互斥：fresh 是显式动作（无预算），auto 是受预算的自动路径"
        raise ValueError(msg)
    root = Path(library_root)
    row = conn.execute(
        "SELECT resource_id FROM captures WHERE capture_id = ?", (capture_id,)
    ).fetchone()
    if row is None:
        return _result(
            ActionStatus.UNKNOWN_CAPTURE,
            message=f"capture 不存在: {capture_id}",
            next_action="确认 capture_id（详情页/检索命中里有 resource+capture 定位）",
        )
    resource_id: str = row["resource_id"]

    if not fresh and _has_valid_summary_artifact(conn, capture_id):
        return _result(
            ActionStatus.NOOP,
            resource_id=resource_id,
            capture_id=capture_id,
            message="有效摘要已存在（未指定 fresh）：零 LLM 调用，直接复用",
            next_action="要重新生成请显式 fresh=True（受控代际，绕过缓存一次）",
        )

    key = summary_cache_key(conn, capture_id, provider)
    if auto:
        budget = auto_regenerate_budget(policy)
        if budget <= 0:
            return _result(
                ActionStatus.REJECTED,
                resource_id=resource_id,
                capture_id=capture_id,
                message="自动重采样未配置预算（policy 缺省=0）：regenerate 只能显式触发",
                next_action="用户显式点击（fresh=True）或配置 auto_regenerate_budget 后重试",
            )
        used = read_auto_regenerates(root, key) if key is not None else 0
        if used >= budget:
            return _result(
                ActionStatus.REJECTED,
                resource_id=resource_id,
                capture_id=capture_id,
                message=f"自动重采样预算已耗尽（{used}/{budget}）",
                next_action="人工检查失败原因；必要时显式 fresh 重采样",
            )

    generation = new_ulid() if fresh else None
    # R03-T10 接线：计费落账（capture 对应 summarize job；阶段漏斗
    # run_due_stages 必命中）。SQL 内联直执行（与 jobs/queue.record_cost
    # 语句逐字一致），**写后立即 commit**——T12 审查 P1-1：生产调用链
    # ClipService.regenerate_summary 经 _session 短生命周期连接，close
    # 即隐式回滚，无人提交会把计费静默丢掉；本函数管道侧写盘已各自
    # 自 commit，此处自带提交不吞并调用方未决事务。
    if claim_job_id is not None:
        recorder_target: str | None = claim_job_id
    else:
        stage_sql = "SELECT job_id FROM jobs WHERE kind='summarize' AND capture_id=? ORDER BY created_at DESC, job_id DESC LIMIT 1"  # noqa: E501
        stage_job = conn.execute(stage_sql, (capture_id,)).fetchone()
        recorder_target = stage_job["job_id"] if stage_job is not None else None
    from siftark.summarize.llm import DeepSeekLlmProvider

    agent_mode = isinstance(provider, DeepSeekLlmProvider)

    def _lease_is_lost() -> bool:
        return bool(lease_lost is not None and lease_lost.is_set())

    def _mark_lease_lost() -> None:
        if lease_lost is not None:
            lease_lost.set()

    if agent_mode and recorder_target:
        from siftark.policy.llm_options import options_for

        if _lease_is_lost():
            raise LeaseLostError("阶段任务租约已丢失，后续请求已停止。")
        if claim_owner is not None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now_iso = utc_now_iso()
                cur_job = conn.execute(
                    "SELECT owner, state, lease_expires_at, cost_calls, cost_budget "
                    "FROM jobs WHERE job_id=?",
                    (recorder_target,),
                ).fetchone()
                if (
                    cur_job is None
                    or cur_job["owner"] != claim_owner
                    or cur_job["state"] != "queued"
                    or cur_job["lease_expires_at"] is None
                    or cur_job["lease_expires_at"] < now_iso
                ):
                    conn.rollback()
                    _mark_lease_lost()
                    raise LeaseLostError("阶段任务租约已丢失，后续请求已停止。")
                if cur_job["cost_budget"] is None:
                    conn.execute(
                        "UPDATE jobs SET cost_budget=CASE WHEN cost_calls=0 THEN ? ELSE 8 END "
                        "WHERE job_id=? AND owner=? AND state='queued' "
                        "AND lease_expires_at IS NOT NULL AND lease_expires_at >= ?",
                        (
                            options_for(policy).max_model_calls,
                            recorder_target,
                            claim_owner,
                            now_iso,
                        ),
                    )
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
        else:
            conn.execute(
                "UPDATE jobs SET cost_budget=CASE WHEN cost_calls=0 THEN ? ELSE 8 END "
                "WHERE job_id=? AND cost_budget IS NULL",
                (options_for(policy).max_model_calls, recorder_target),
            )
            conn.commit()

    def cost_recorder(n: int) -> None:
        if _lease_is_lost():
            raise LeaseLostError("阶段任务租约已丢失，后续请求已停止。")
        if agent_mode and request_gate is not None:
            request_gate()
        if recorder_target is not None:
            if claim_owner is not None:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    now_iso = utc_now_iso()
                    cur = conn.execute(
                        "UPDATE jobs SET cost_calls=cost_calls+?, "
                        "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                        "WHERE job_id=? AND owner=? AND state='queued' "
                        "AND lease_expires_at IS NOT NULL AND lease_expires_at >= ? "
                        "AND (? = 0 OR (cost_budget IS NOT NULL AND cost_calls + ? <= cost_budget))",  # noqa: E501
                        (
                            n,
                            recorder_target,
                            claim_owner,
                            now_iso,
                            1 if agent_mode else 0,
                            n,
                        ),
                    )
                    if cur.rowcount != 1:
                        row_now = conn.execute(
                            "SELECT owner, state, lease_expires_at FROM jobs WHERE job_id=?",
                            (recorder_target,),
                        ).fetchone()
                        conn.rollback()
                        if (
                            row_now is None
                            or row_now["owner"] != claim_owner
                            or row_now["state"] != "queued"
                            or row_now["lease_expires_at"] is None
                            or row_now["lease_expires_at"] < now_iso
                        ):
                            _mark_lease_lost()
                            raise LeaseLostError("阶段任务租约已丢失，后续请求已停止。")
                        from siftark.agent.types import AgentError

                        raise AgentError("budget_exceeded", "本轮 AI 请求达到上限。")
                    conn.commit()
                except BaseException:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
            else:
                if agent_mode:
                    current = conn.execute(
                        "SELECT cost_calls,cost_budget FROM jobs WHERE job_id=?",
                        (recorder_target,),
                    ).fetchone()
                    if current is None or current[0] + n > current[1]:
                        from siftark.agent.types import AgentError

                        raise AgentError("budget_exceeded", "本轮 AI 请求达到上限。")
                conn.execute(
                    "UPDATE jobs SET cost_calls=cost_calls+?, "
                    "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
                    (n, recorder_target),
                )
                conn.commit()

    llm_cfg = getattr(policy, "llm", None) if policy is not None else None
    outcome = summarize_resource(
        conn,
        library_root=root,
        policy=policy,  # type: ignore[arg-type]  # 管道显式 del（预留参数）
        provider=provider,
        resource_id=resource_id,
        capture_id=capture_id,
        generation=generation,
        max_span_chars_per_call=60_000,  # 单批+整合+复核=3 次计费（契约 §8）
        semantic_review=getattr(llm_cfg, "semantic_review", True),
        cost_recorder=cost_recorder,
    )
    if auto and key is not None:
        # 自动路径记账（无论成败——一次自动采样已消耗）；显式路径不记账
        bump_auto_regenerates(root, key)
    return _result(
        ActionStatus.ACCEPTED,
        resource_id=resource_id,
        capture_id=capture_id,
        message=(
            "摘要已重新生成并入库"
            if outcome.ok
            else f"摘要生成失败（{outcome.error_category}）——如实保留失败记录，未落正式文件"
        ),
        next_action=_summary_next_action(outcome),
        summary_outcome=outcome,
    )


_RETRYABLE_STAGES = frozenset({"index", "summarize", "translate", "capture", "asr"})


def retry_stage(
    service: Any,
    resource_id: str,
    stage: str,
    capture_id: str | None = None,
) -> dict[str, Any]:
    """Retry a single processing stage without triggering unrelated capture refetch."""
    kind = (stage or "").strip().lower()
    if kind not in _RETRYABLE_STAGES:
        return {
            "ok": False,
            "status": "invalid_stage",
            "stage": kind,
            "resource_id": resource_id,
            "message": "不支持重试此阶段。",
        }
    if kind == "capture":
        res = service.retry_resource(resource_id)
        return {
            "ok": res.ok,
            "status": res.action_status.value,
            "stage": "capture",
            "resource_id": resource_id,
            "capture_id": res.capture_id,
            "job_id": res.job_id,
            "job_state": res.job_state,
            "message": res.message,
        }
    if kind == "asr":
        return {
            "ok": False,
            "status": "requires_authorization",
            "stage": "asr",
            "resource_id": resource_id,
            "capture_id": capture_id,
            "message": "本地转写需要重新点击确认。",
        }

    with service.catalog_connection() as conn:
        if capture_id is not None:
            cap_row = conn.execute(
                "SELECT capture_id FROM captures WHERE resource_id=? AND capture_id=?",
                (resource_id, capture_id),
            ).fetchone()
        else:
            cap_row = conn.execute(
                "SELECT capture_id FROM captures WHERE resource_id=? "
                "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                (resource_id,),
            ).fetchone()
        if cap_row is None:
            return {
                "ok": False,
                "status": "unknown_capture",
                "stage": kind,
                "resource_id": resource_id,
                "message": "未找到对应的采集版本。",
            }
        target_cid = str(cap_row[0])

        if kind == "translate":
            from siftark.service.translation import request as request_translation

            tr_res = request_translation(
                conn, service.cfg.library_root, target_cid, force_retranslate=True
            )
            return {
                "ok": bool(tr_res.get("queued") or tr_res.get("ok")),
                "status": "queued" if tr_res.get("queued") else "noop",
                "stage": "translate",
                "resource_id": resource_id,
                "capture_id": target_cid,
                "message": str(tr_res.get("message") or "已加入翻译队列。"),
            }

        from siftark.policy import PolicyEngine

        queue = JobQueue(conn, PolicyEngine(service.policy))
        conn.execute("BEGIN IMMEDIATE")
        try:
            active = conn.execute(
                "SELECT job_id, state FROM jobs WHERE capture_id=? AND kind=? "
                "AND state IN ('queued','probing','metadata_saved','content_saved','processing') "
                "ORDER BY created_at DESC, job_id DESC LIMIT 1",
                (target_cid, kind),
            ).fetchone()
            if active is not None:
                conn.commit()
                return {
                    "ok": True,
                    "status": "already_queued",
                    "stage": kind,
                    "resource_id": resource_id,
                    "capture_id": target_cid,
                    "job_id": str(active[0]),
                    "job_state": str(active[1]),
                    "message": "该阶段任务已在队列中，请稍候。",
                }
            latest = conn.execute(
                "SELECT job_id, state, attempts, max_attempts, permissions FROM jobs "
                "WHERE capture_id=? AND kind=? ORDER BY created_at DESC, job_id DESC LIMIT 1",
                (target_cid, kind),
            ).fetchone()
            if (
                latest is not None
                and str(latest[1]) == JobState.RETRYABLE_FAILURE.value
                and int(latest[2] or 0) < int(latest[3] or 3)
            ):
                jid = str(latest[0])
                conn.execute(
                    "UPDATE jobs SET state='queued', owner=NULL, lease_expires_at=NULL, "
                    "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?",
                    (jid,),
                )
            else:
                preserved_perms = (
                    str(latest[4])
                    if kind == "summarize" and latest is not None and latest[4]
                    else "{}"
                )
                jid = queue.enqueue_kind_in_tx(
                    resource_id,
                    capture_id=target_cid,
                    kind=kind,
                    permissions_json=preserved_perms,
                    state=JobState.QUEUED,
                )
            conn.commit()
            return {
                "ok": True,
                "status": "queued",
                "stage": kind,
                "resource_id": resource_id,
                "capture_id": target_cid,
                "job_id": jid,
                "job_state": "queued",
                "message": f"已将 {kind} 阶段重新加入队列。",
            }
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
