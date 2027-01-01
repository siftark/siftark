"""SQLite 任务队列与状态机持久化原语（任务卡 P1-T5，第一张集成卡）。

消费三个既有模块：siftark.policy（权限快照）、siftark.catalog
（jobs/resources 表，schema 冻结）、siftark.identity（dedup_key 三元组）。
本卡**不实现**抓取执行器（P1-T7/P2 适配器）；执行器未来调用这里的原语
推进状态：submit → transition … → completed，旁路走 needs_* / partial /
retryable_failure / unavailable / cancelled（白名单见 states.ALLOWED_TRANSITIONS）。

设计要点（§3.5 逐字要求的落地）：

- **幂等提交（G1-1）**：按 dedup_key 三元组查 resources（``part_id IS ?``
  兼容 NULL 语义）；资源已存在则不建 capture、不重复计费，只 INSERT 一条
  state='completed'、last_error='duplicate' 的 job 行（duplicate 标记借道
  脱敏类别列——DDL 冻结不可加列）。
- **断点恢复（G1-3）**：recover() 把 probing→queued（重探测）、
  processing→content_saved（派生步骤重跑）走合法回退边；其余非终态原样
  保留，终态不动。
- **自动重试 ≤ max_attempts**：进入 retryable_failure 时 attempts+1；
  若加一后 attempts ≥ max_attempts，自动改落 unavailable（终态）。
- **错误脱敏**：last_error 只写 ERROR_CATEGORIES 内的类别串，未知类别
  一律 raise（宁拒不猜），原始响应体没有任何写入路径。
- **单条失败不影响其他任务**：每方法一个 SQLite 事务（BEGIN…COMMIT，
  失败回滚），互不牵连；无内存缓存，全部状态即时持久化。

R03-T02 增量（契约 §1.5）：跨进程原子认领（claim/lease，owner 守卫的
renew/release）、幂等键查找、计费调用计数——供 R03-T13 跨进程执行器消费。
幂等不等于云端 exactly-once：计费请求后崩溃且无法确认结果时由执行方在
note/last_error 记 uncertain_billing，本层不隐藏该事实。

SQL 纪律（Mimosa 闸门）：全部语句为单行字面量（时间戳表达式内联
strftime 字面），参数一律占位符绑定；不使用 f-string/拼接构造 SQL。

连接由调用方管理（建库用 siftark.catalog.init_db）；max_attempts
取 policy.retry.max_attempts（Phase 1 不实现 backoff 秒表）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from siftark.identity.types import UrlIdentity
from siftark.jobs.states import (
    FAILURE_STATES,
    IllegalTransition,
    JobState,
    validate_error_category,
)
from siftark.jobs.states import transition as transition_state
from siftark.jobs.ulid import new_ulid
from siftark.policy.engine import PermissionSnapshot, PolicyEngine

__all__ = [
    "FRESH_SUMMARY_PREFIX",
    "JobNotFound",
    "JobQueue",
    "JobRow",
    "LeaseLostError",
    "SubmitResult",
    "active_summary_job",
    "utc_now_iso",
]

# Persisted in jobs.idempotency_key. Older keys must remain readable after restart.
FRESH_SUMMARY_PREFIX = "manual-summary-fresh:"


def active_summary_job(conn: sqlite3.Connection, capture_id: str) -> sqlite3.Row | None:
    """Find the active summary job that prevents a second request or source repair."""
    return conn.execute(
        "SELECT job_id FROM jobs WHERE capture_id=? AND kind='summarize' "
        "AND state IN ('queued','processing','probing','metadata_saved','content_saved') "
        "ORDER BY created_at DESC, job_id DESC LIMIT 1",
        (capture_id,),
    ).fetchone()


def utc_now_iso() -> str:
    """当前 UTC 时间戳（与 SQL ``strftime('%Y-%m-%dT%H:%M:%fZ')`` 同构：
    毫秒 3 位——lease 的字符串比较依赖两侧格式一致）。"""
    now = datetime.now(UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _lease_expiry(now_iso: str, lease_seconds: float) -> str:
    """lease 到期时间戳（与 now_iso 同构格式；字符串比较语义）。"""
    base = datetime.strptime(now_iso, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    expiry = base + timedelta(seconds=lease_seconds)
    return expiry.strftime("%Y-%m-%dT%H:%M:%S.") + f"{expiry.microsecond // 1000:03d}Z"


class JobNotFound(LookupError):
    """job_id 在 jobs 表中不存在。"""


class LeaseLostError(RuntimeError):
    """阶段任务执行期间失去租约或所有权，立即停止后续计费调用与状态写入。"""


@dataclass(frozen=True)
class JobRow:
    """jobs 表一行（覆盖 DDL 全列；v5 协作列带默认值）。

    permissions 为原始 JSON 字符串（与列存储一致，消费方自行 json.loads）；
    state 为 JobState（str Enum，可直接与字符串比较）。owner/lease/
    idempotency_key/cost_* 为 R03-T02 增列（v4 旧行为 NULL/0）。
    """

    job_id: str
    resource_id: str | None
    capture_id: str | None
    kind: str
    state: JobState
    permissions: str
    attempts: int
    max_attempts: int
    last_error: str | None
    created_at: str
    updated_at: str
    owner: str | None = None
    lease_expires_at: str | None = None
    idempotency_key: str | None = None
    cost_calls: int = 0
    cost_budget: int | None = None

    @property
    def fresh_summary(self) -> bool:
        return (self.idempotency_key or "").startswith(FRESH_SUMMARY_PREFIX)


@dataclass(frozen=True)
class SubmitResult:
    """submit() 的结果。note 仅透传（Phase 1 jobs 表无 note 列，不入库）。"""

    job_id: str
    resource_id: str
    created_resource: bool
    duplicate: bool
    state: JobState
    note: str | None = None


@contextmanager
def _transaction(conn: sqlite3.Connection, *, write: bool = False) -> Iterator[None]:
    """单个方法一个事务，任何异常 ROLLBACK；``write`` 决定事务模式。

    - ``write=True``（submit/transition/claim/recover 等实际写操作）：
      ``BEGIN IMMEDIATE``。R14-T01r1 根因修复：DEFERRED 事务先 SELECT 拿
      SHARED 再 INSERT 升 RESERVED，与并发写者（后台 index 执行）的 COMMIT
      形成 SQLite 检测到即**绕过 busy handler 直接 BUSY** 的升级死锁——
      timeout 再长也不生效；IMMEDIATE 从一开始按写者排队，busy 等待
      （catalog 连接 30s）真正可用。
    - ``write=False``（get/get_by_resource/list_jobs/find_by_idempotency
      纯读，默认）：普通 ``BEGIN``。R1-03：纯读不申请写意向锁——统一
      IMMEDIATE 会让状态查询也变成写者，在他人写事务持锁期间排队超时
      （独立实测 get 等待≈busy_timeout 后 ``database is locked``）。纯
      SELECT 事务只拿 SHARED，与 RESERVED 写者并存，仅在其短暂 EXCLUSIVE
      提交窗内等待且 busy handler 生效（无锁升级路径）。

    入口若已有未决事务则 raise——队列方法必须独占事务，静默吞并他人
    半写状态比失败更危险（铁律 6：不把失败包装成成功）。
    """
    if conn.in_transaction:
        msg = "连接已有未决事务；先 COMMIT/ROLLBACK 再调用 JobQueue 方法"
        raise RuntimeError(msg)
    if write:  # noqa: SIM108 — 闸门安全形态：SQL 语句为局部字面量赋值
        begin_stmt = "BEGIN IMMEDIATE"
    else:
        begin_stmt = "BEGIN"
    conn.execute(begin_stmt)
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _row_to_job(row: sqlite3.Row) -> JobRow:
    return JobRow(
        job_id=row["job_id"],
        resource_id=row["resource_id"],
        capture_id=row["capture_id"],
        kind=row["kind"],
        state=JobState(row["state"]),
        permissions=row["permissions"],
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        owner=row["owner"],
        lease_expires_at=row["lease_expires_at"],
        idempotency_key=row["idempotency_key"],
        cost_calls=int(row["cost_calls"] or 0),
        cost_budget=row["cost_budget"],
    )


class JobQueue:
    """任务队列原语：提交 / 转移 / 恢复 / 重试 / 取消 / 权限快照 / 认领。

    全部方法即时持久化（无内存缓存状态），各自在独立 SQLite 事务内完成。
    """

    #: submit 建的 job 类型（DDL kind 枚举：capture|asr|vision|summarize|index|export）
    KIND_CAPTURE = "capture"

    def __init__(self, conn: sqlite3.Connection, policy_engine: PolicyEngine) -> None:
        self._conn = conn
        self._engine = policy_engine

    # ------------------------------------------------------------------ submit

    def submit(
        self,
        identity: UrlIdentity,
        *,
        note: str | None = None,
        save_intent: str | None = None,
    ) -> SubmitResult:
        """幂等提交一个 URL（G1-1）。

        资源不存在 → ULID resource_id + INSERT resources + INSERT jobs
        (state=queued, permissions=默认快照)；已存在 → 不建 capture、
        不重复计费，INSERT jobs(state='completed', last_error='duplicate')。
        content_type 在 submit 时未知，先写 'unknown'，probing 阶段（P1-T7+）
        回填真实类型。attempt/时间戳用 DDL 默认值。

        ``save_intent``（R03-T18）：**只收用户显式选择**（如 ``report``），
        写入 resources.save_intent；推断值（page/file_register）由读侧
        ``effective_save_intent`` 兜底、file 回填由 web 管道做，不经本参数。
        重复提交同 URL：非 None 即显式选择 → **无条件更新**（契约 §2.3
        「存储以用户选择为准」= 最新显式选择；自动路径恒传 None 不触碰
        既有值，无需 NULL 守卫）。
        """
        platform, native_id, part_id = identity.identity.dedup_key()
        permissions_json = self._default_permissions_json()
        sql_find_resource = "SELECT resource_id, content_type, save_intent FROM resources WHERE platform=? AND native_id=? AND part_id IS ?"  # noqa: E501
        sql_insert_resource = "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, save_intent) VALUES (?, ?, ?, ?, 'unknown', ?)"  # noqa: E501
        with _transaction(self._conn, write=True):
            existing = self._conn.execute(
                sql_find_resource, (platform, native_id, part_id)
            ).fetchone()
            if existing is None:
                resource_id = new_ulid()
                self._conn.execute(
                    sql_insert_resource,
                    (resource_id, platform, native_id, part_id, save_intent),
                )
                job_id = self._insert_job(resource_id, JobState.QUEUED, permissions_json)
                result = SubmitResult(
                    job_id=job_id,
                    resource_id=resource_id,
                    created_resource=True,
                    duplicate=False,
                    state=JobState.QUEUED,
                    note=note,
                )
            else:
                resource_id = existing["resource_id"]
                if save_intent is not None and existing["save_intent"] != save_intent:
                    self._conn.execute(
                        "UPDATE resources SET save_intent=? WHERE resource_id=?",
                        (save_intent, resource_id),
                    )
                from siftark.plugins import get_platform_plugin, iter_platform_plugins

                plugin = get_platform_plugin(platform)
                is_stub = (
                    plugin is not None
                    and plugin.hide_when_embedded
                    and self._conn.execute(
                        "SELECT 1 FROM relations WHERE src_resource_id=? AND type='embedded_in' "
                        "AND NOT EXISTS (SELECT 1 FROM captures WHERE resource_id=?)",
                        (resource_id, resource_id),
                    ).fetchone()
                    is not None
                )
                video_plats = frozenset({"youtube"}) | frozenset(
                    p.id for p in iter_platform_plugins() if p.is_video
                )
                res_is_video = existing["content_type"] == "video" or (
                    existing["content_type"] in (None, "", "unknown", "article")
                    and platform in video_plats
                )
                is_legacy_video_upgrade = False
                if not is_stub and res_is_video:
                    has_cap = (
                        self._conn.execute(
                            "SELECT 1 FROM captures WHERE resource_id=? LIMIT 1",
                            (resource_id,),
                        ).fetchone()
                        is not None
                    )
                    has_std = (
                        self._conn.execute(
                            "SELECT 1 FROM captures WHERE resource_id=? "
                            "AND coalesce(adapter,'') NOT IN ('browser_page','browser_clip') "
                            "LIMIT 1",
                            (resource_id,),
                        ).fetchone()
                        is not None
                    )
                    has_active = (
                        self._conn.execute(
                            "SELECT 1 FROM jobs WHERE resource_id=? AND kind='capture' "
                            "AND state IN ('queued','probing','metadata_saved','content_saved','processing') "  # noqa: E501
                            "LIMIT 1",
                            (resource_id,),
                        ).fetchone()
                        is not None
                    )
                    is_legacy_video_upgrade = has_cap and not has_std and not has_active
                if is_stub or is_legacy_video_upgrade:
                    job_id = self._insert_job(resource_id, JobState.QUEUED, permissions_json)
                    result = SubmitResult(
                        job_id=job_id,
                        resource_id=resource_id,
                        created_resource=False,
                        duplicate=False,
                        state=JobState.QUEUED,
                        note=note,
                    )
                else:
                    job_id = self._insert_job(
                        resource_id,
                        JobState.COMPLETED,
                        permissions_json,
                        last_error="duplicate",
                    )
                    result = SubmitResult(
                        job_id=job_id,
                        resource_id=resource_id,
                        created_resource=False,
                        duplicate=True,
                        state=JobState.COMPLETED,
                        note=note,
                    )
        return result

    # ------------------------------------------------------------- new_job

    def new_job(
        self,
        resource_id: str,
        *,
        permissions_json: str | None = None,
        kind: str | None = None,
        idempotency_key: str | None = None,
        cost_budget: int | None = None,
    ) -> str:
        """为已存在的资源新建 queued job（P2-G2 人工导入等显式动作用）。

        与 submit 的 duplicate 语义不同：导入是用户显式提供新产物的动作，
        需要 一个可推进状态的新 job（duplicate 分支给的 completed 行无法转移）。
        资源不存在 → IntegrityError（外键），调用方先确保资源已登记。

        ``permissions_json``（R02-T08）：显式指定权限快照的原始 JSON 串；
        缺省 None → policy 默认快照。refetch 等显式动作用它继承该资源最近
        真实 job 的快照（读-改-写原始串，不经 dataclass 往返重序列化——
        契约 §1.1 对快照增键的纪律），保证用户此前的授权不因新建 job 丢失。

        ``kind``/``idempotency_key``/``cost_budget``（R03-T02，契约 §1.5）：
        job 类型（缺省 capture）；同资源同 kind 同配置的登记幂等键（登记方
        先 find_by_idempotency 自查，本方法不做隐式去重——幂等语义由调用方
        定义）；计费调用上限（claim 后执行方在每次真实计费调用前检查）。
        """
        with _transaction(self._conn, write=True):
            job_id = self._insert_job(
                resource_id,
                JobState.QUEUED,
                permissions_json
                if permissions_json is not None
                else self._default_permissions_json(),
                kind=kind,
                idempotency_key=idempotency_key,
                cost_budget=cost_budget,
            )
        return job_id

    def enqueue_kind_in_tx(
        self,
        resource_id: str,
        *,
        capture_id: str | None = None,
        kind: str,
        permissions_json: str,
        idempotency_key: str | None = None,
        cost_budget: int | None = None,
        state: JobState = JobState.QUEUED,
    ) -> str:
        """Insert a job inside an existing caller-owned write transaction.

        Used when confirming an action request so action state, grant, audit
        event, and execution job commit atomically or roll back together.
        """
        if not self._conn.in_transaction:
            raise RuntimeError("enqueue_kind_in_tx requires an active transaction")
        return self._insert_job(
            resource_id,
            state,
            permissions_json,
            kind=kind,
            capture_id=capture_id,
            idempotency_key=idempotency_key,
            cost_budget=cost_budget,
        )

    # ----------------------------------------------- claim / lease（R03-T02）

    def claim(
        self,
        kind: str,
        owner: str,
        *,
        lease_seconds: float = 300.0,
        now: str | None = None,
        exclude_key_prefixes: tuple[str, ...] | list[str] = (),
    ) -> JobRow | None:
        """原子认领一个 queued job（契约 §1.5）：写 owner + lease。

        条件更新守卫（owner IS NULL OR owner=自己 OR lease 已过期）——
        并发只有一个调用方能改到行（rowcount==1 才持有）；同 owner 可重入
        认领（worker 重启恢复）。按 created_at FIFO 取候选，被他人抢先则
        试下一个；无可认领任务返回 None。**不转移 state**——状态推进仍走
        transition（认领≠开始执行的业务语义）。
        """
        now_iso = now if now is not None else utc_now_iso()
        expires = _lease_expiry(now_iso, lease_seconds)
        prefixes = tuple(p for p in exclude_key_prefixes if isinstance(p, str) and p)
        exclude_clauses: list[str] = []
        exclude_params: list[str] = []
        for prefix in prefixes:
            escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            exclude_clauses.append(
                "(idempotency_key IS NULL OR idempotency_key NOT LIKE ? ESCAPE '\\')"
            )
            exclude_params.append(f"{escaped}%")
        exclude_sql = (" AND " + " AND ".join(exclude_clauses)) if exclude_clauses else ""
        sql_pick = (
            "SELECT job_id FROM jobs WHERE state='queued' AND kind=?"
            " AND (owner IS NULL OR owner=? OR lease_expires_at IS NULL OR lease_expires_at < ?)"
            f"{exclude_sql} ORDER BY created_at, job_id LIMIT 20"
        )
        sql_claim = (
            "UPDATE jobs SET owner=?, lease_expires_at=?,"
            " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"
            " WHERE job_id=? AND state='queued'"
            " AND (owner IS NULL OR owner=? OR lease_expires_at IS NULL OR lease_expires_at < ?)"
            f"{exclude_sql}"
        )
        pick_params = (kind, owner, now_iso, *exclude_params)
        with _transaction(self._conn, write=True):
            candidates = self._conn.execute(sql_pick, pick_params).fetchall()
            for row in candidates:
                job_id = row["job_id"]
                claim_params = (owner, expires, job_id, owner, now_iso, *exclude_params)
                cur = self._conn.execute(sql_claim, claim_params)
                if cur.rowcount == 1:
                    job = self._fetch(job_id)
                    if job is not None:
                        return job
        return None

    def renew_lease(
        self,
        job_id: str,
        owner: str,
        *,
        lease_seconds: float = 300.0,
        now: str | None = None,
        require_state: str | None = None,
    ) -> bool:
        """续约（owner 守卫）：非本 owner、已终态或状态不符 → False。"""
        now_iso = now if now is not None else utc_now_iso()
        expires = _lease_expiry(now_iso, lease_seconds)
        if require_state is not None:
            sql = (
                "UPDATE jobs SET lease_expires_at=?,"
                " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"
                " WHERE job_id=? AND owner=? AND state=?"
                " AND (lease_expires_at IS NULL OR lease_expires_at >= ?)"
            )
            params: tuple[object, ...] = (expires, job_id, owner, require_state, now_iso)
        else:
            sql = (
                "UPDATE jobs SET lease_expires_at=?,"
                " updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')"
                " WHERE job_id=? AND owner=?"
                " AND state NOT IN ('completed','cancelled','unavailable','retryable_failure')"
                " AND (lease_expires_at IS NULL OR lease_expires_at >= ?)"
            )
            params = (expires, job_id, owner, now_iso)
        with _transaction(self._conn, write=True):
            cur = self._conn.execute(sql, params)
            return cur.rowcount == 1

    def release(self, job_id: str, owner: str) -> bool:
        """释放认领（清 owner/lease；owner 守卫）——正常完成或主动让出。"""
        sql = "UPDATE jobs SET owner=NULL, lease_expires_at=NULL, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=? AND owner=?"  # noqa: E501
        with _transaction(self._conn, write=True):
            cur = self._conn.execute(sql, (job_id, owner))
            return cur.rowcount == 1

    def hold(
        self,
        job_id: str,
        owner: str,
        *,
        lease_seconds: float = 300.0,
        now: str | None = None,
    ) -> bool:
        """在执行中的 job 上登记在场执行（R5-01：同步导入执行器用）。

        与 claim 的分工：claim 只认领 ``queued`` 行（worker 拉活）；hold
        服务**已经在执行**该任务的同步调用方——把「我活着」写进跨进程
        可见的 owner/lease，供恢复侧判在场（普通导入的 job 在 probing
        等非 queued 态，claim 语义不适配）。无条件覆盖本行（调用方刚
        transition 成功即唯一执行者，幂等可重复调用续租）。owner 编码
        进程身份（host:pid）时，恢复侧可核验进程存活实现即时接管。
        """
        now_iso = now if now is not None else utc_now_iso()
        expires = _lease_expiry(now_iso, lease_seconds)
        sql = "UPDATE jobs SET owner=?, lease_expires_at=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?"  # noqa: E501
        with _transaction(self._conn, write=True):
            cur = self._conn.execute(sql, (owner, expires, job_id))
            return cur.rowcount == 1

    def clear_holder(self, job_id: str) -> bool:
        """收尾接管后清 owner/lease（R5-01）。

        无 owner 守卫（调用方已核验无在场执行才允许到这里）；终态守卫
        （只在 completed/cancelled/unavailable 上清）确保永不抹掉仍在
        执行者的在行登记。
        """
        sql = "UPDATE jobs SET owner=NULL, lease_expires_at=NULL, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=? AND state IN ('completed','cancelled','unavailable')"  # noqa: E501
        with _transaction(self._conn, write=True):
            cur = self._conn.execute(sql, (job_id,))
            return cur.rowcount == 1

    def record_cost(self, job_id: str, calls: int = 1) -> int:
        """计费调用计数累加（契约 §1.5 cost_calls），返回累计值。

        幂等≠exactly-once：执行方在真实计费调用前后各记一次差异由自身
        保证；本方法只做持久计数。"""
        sql = "UPDATE jobs SET cost_calls=cost_calls+?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?"  # noqa: E501
        with _transaction(self._conn, write=True):
            self._require(job_id)
            self._conn.execute(sql, (calls, job_id))
            job = self._fetch(job_id)
            assert job is not None  # _require 已确保
            return job.cost_calls

    def find_by_idempotency(self, idempotency_key: str) -> JobRow | None:
        """按幂等键查最近一条 job（登记方自查用）；无则 None。"""
        sql = "SELECT job_id, resource_id, capture_id, kind, state, permissions, attempts, max_attempts, last_error, created_at, updated_at, owner, lease_expires_at, idempotency_key, cost_calls, cost_budget FROM jobs WHERE idempotency_key=? ORDER BY created_at DESC, job_id DESC LIMIT 1"  # noqa: E501
        with _transaction(self._conn):
            row = self._conn.execute(sql, (idempotency_key,)).fetchone()
        return None if row is None else _row_to_job(row)

    # ------------------------------------------------------------- transition

    def transition(
        self,
        job_id: str,
        to_state: JobState | str,
        *,
        error_category: str | None = None,
        expected_owner: str | None = None,
    ) -> JobRow:
        """按白名单转移状态（updated_at 刷新），返回转移后的 JobRow。

        - 失败旁路态（states.FAILURE_STATES）error_category 必填且必须在
          ERROR_CATEGORIES；任何非 None 的 error_category 都先过类别表
          （原始响应文本进不来）。
        - 非失败态且未给类别时保留原 last_error（上次错误仍是当前事实）。
        - 目标 retryable_failure：attempts+1；若加一后 attempts ≥
          max_attempts，自动改落 unavailable（「自动重试 ≤ max_attempts」，
          attempts 仍+1 保证记账完整），返回的 JobRow.state 即最终落点。
        - ``expected_owner`` 非 None 时严格校验 ``owner == expected_owner``
          （含拒绝已释放的 ``owner IS NULL``）且租约非空未过期，否则抛
          :class:`LeaseLostError` 且不做任何写入。
        """
        target = JobState(to_state) if not isinstance(to_state, JobState) else to_state
        if error_category is not None:
            validate_error_category(error_category)
        sql = "UPDATE jobs SET state=?, last_error=?, attempts=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?"  # noqa: E501
        with _transaction(self._conn, write=True):
            job = self._require(job_id)
            if expected_owner is not None:
                now_iso = utc_now_iso()
                if (
                    job.owner != expected_owner
                    or not job.lease_expires_at
                    or job.lease_expires_at < now_iso
                ):
                    raise LeaseLostError(f"job {job_id} lease lost before transition")
            new_attempts = job.attempts
            if target is JobState.RETRYABLE_FAILURE:
                new_attempts += 1
                if new_attempts >= job.max_attempts:
                    target = JobState.UNAVAILABLE
            transition_state(job.state, target)  # 非法 → IllegalTransition（回滚）
            if target in FAILURE_STATES and error_category is None:
                msg = f"转入 {target.value} 必须提供 error_category（脱敏类别，不接受原文）"
                raise ValueError(msg)
            new_last_error = (
                error_category
                if error_category is not None or target in FAILURE_STATES
                else job.last_error
            )
            self._conn.execute(sql, (target.value, new_last_error, new_attempts, job_id))
            return self._fetch(job_id) or job  # _fetch 必命中；or 仅为类型收窄

    # -------------------------------------------------------------- permission

    def set_permissions(
        self, job_id: str, approvals: Mapping[str, bool] | None = None
    ) -> PermissionSnapshot:
        """合并 policy 默认 + 本次批准，覆盖写入 jobs.permissions（§3.4）。

        approve_deep_read 的底层留痕语义：每次覆盖为最新合并结果（批准
        只增不减由 PolicyEngine 保证）。未知 scope 由 PolicyEngine raise。
        """
        snapshot = self._engine.effective_permissions(approvals)
        permissions_json = json.dumps(snapshot.to_json())
        sql = "UPDATE jobs SET permissions=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?"  # noqa: E501
        with _transaction(self._conn, write=True):
            self._require(job_id)
            self._conn.execute(sql, (permissions_json, job_id))
        return snapshot

    # ------------------------------------------------------------------- reads

    def get(self, job_id: str) -> JobRow | None:
        """按 job_id 取一行；不存在返回 None。"""
        with _transaction(self._conn):
            return self._fetch(job_id)

    def get_by_resource(self, resource_id: str) -> list[JobRow]:
        """取该资源的全部 job（按 created_at 升序；G1-1 下同一资源多条 job）。"""
        sql = "SELECT job_id, resource_id, capture_id, kind, state, permissions, attempts, max_attempts, last_error, created_at, updated_at, owner, lease_expires_at, idempotency_key, cost_calls, cost_budget FROM jobs WHERE resource_id=? ORDER BY created_at, job_id"  # noqa: E501
        with _transaction(self._conn):
            rows = self._conn.execute(sql, (resource_id,)).fetchall()
        return [_row_to_job(r) for r in rows]

    def list_jobs(self, state: JobState | str | None = None) -> list[JobRow]:
        """列 job；state=None 全量，按 created_at 升序。"""
        sql_all = "SELECT job_id, resource_id, capture_id, kind, state, permissions, attempts, max_attempts, last_error, created_at, updated_at, owner, lease_expires_at, idempotency_key, cost_calls, cost_budget FROM jobs ORDER BY created_at, job_id"  # noqa: E501
        sql_state = "SELECT job_id, resource_id, capture_id, kind, state, permissions, attempts, max_attempts, last_error, created_at, updated_at, owner, lease_expires_at, idempotency_key, cost_calls, cost_budget FROM jobs WHERE state=? ORDER BY created_at, job_id"  # noqa: E501
        if state is None:
            with _transaction(self._conn):
                rows = self._conn.execute(sql_all).fetchall()
            return [_row_to_job(r) for r in rows]
        wanted = state if isinstance(state, JobState) else JobState(state)
        with _transaction(self._conn):
            rows = self._conn.execute(sql_state, (wanted.value,)).fetchall()
        return [_row_to_job(r) for r in rows]

    # ----------------------------------------------------------------- recover

    #: recover() 的回退映射（只含进行中阶段；均为 states 白名单内的合法边）
    _RECOVER_ROLLBACK: Mapping[JobState, JobState] = {
        JobState.PROBING: JobState.QUEUED,  # 重探测
        JobState.PROCESSING: JobState.CONTENT_SAVED,  # 派生步骤重跑；重下载由 capture 幂等挡
    }

    def recover(self) -> list[JobRow]:
        """断点恢复（G1-3）：把进行中的阶段退回最近已完成阶段。

        probing→queued、processing→content_saved（走白名单内的恢复专用
        回退边）；其余非终态（queued/metadata_saved/content_saved/
        awaiting_deep_read/needs_*/partial/retryable_failure）原样保留；
        终态不动。返回被回退的行（回退后状态）；幂等——第二次调用零回退。
        """
        sql_all = "SELECT job_id, state, owner, lease_expires_at FROM jobs ORDER BY created_at, job_id"  # noqa: E501
        sql_update = "UPDATE jobs SET state=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?"  # noqa: E501
        now_iso = utc_now_iso()
        recovered: list[JobRow] = []
        with _transaction(self._conn, write=True):
            rows = self._conn.execute(sql_all).fetchall()
            for row in rows:
                current = JobState(row["state"])
                target = self._RECOVER_ROLLBACK.get(current)
                if target is None:
                    continue
                lease_expires = row["lease_expires_at"]
                if row["owner"] and lease_expires and str(lease_expires) >= now_iso:
                    continue
                transition_state(current, target)
                self._conn.execute(sql_update, (target.value, row["job_id"]))
                job = self._fetch(row["job_id"])
                if job is not None:
                    recovered.append(job)
        return recovered

    # ------------------------------------------------------------------ retry

    def retry(self, job_id: str) -> JobRow:
        """显式重试：仅 retryable_failure 且 attempts < max_attempts → queued。

        Phase 1 无定时器，重试由下次操作显式触发；backoff 秒表不实现。
        状态不符 → IllegalTransition；次数耗尽 → ValueError（此时转移层
        已自动落 unavailable，此分支只防 max_attempts 被改小的存量行）。
        """
        sql = "UPDATE jobs SET state=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?"  # noqa: E501
        with _transaction(self._conn, write=True):
            job = self._require(job_id)
            if job.state is not JobState.RETRYABLE_FAILURE:
                raise IllegalTransition(
                    f"retry: {job.state.value} 不允许重试（仅 retryable_failure 可重试）"
                )
            if job.attempts >= job.max_attempts:
                msg = f"attempts {job.attempts} 已达 max_attempts {job.max_attempts}，禁止再重试"
                raise ValueError(msg)
            transition_state(job.state, JobState.QUEUED)
            self._conn.execute(sql, (JobState.QUEUED.value, job_id))
            return self._fetch(job_id) or job

    # ----------------------------------------------------------------- cancel

    def cancel(self, job_id: str) -> JobRow:
        """取消：非终态 → cancelled；终态（completed/unavailable/cancelled）
        的白名单出口为空，自然 raise IllegalTransition。"""
        sql = "UPDATE jobs SET state=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE job_id=?"  # noqa: E501
        with _transaction(self._conn, write=True):
            job = self._require(job_id)
            transition_state(job.state, JobState.CANCELLED)
            self._conn.execute(sql, (JobState.CANCELLED.value, job_id))
            return self._fetch(job_id) or job

    # ---------------------------------------------------------------- internal

    def _default_permissions_json(self) -> str:
        return json.dumps(self._engine.effective_permissions(None).to_json())

    def _insert_job(
        self,
        resource_id: str,
        state: JobState,
        permissions_json: str,
        *,
        last_error: str | None = None,
        kind: str | None = None,
        capture_id: str | None = None,
        idempotency_key: str | None = None,
        cost_budget: int | None = None,
    ) -> str:
        """INSERT jobs；时间戳走 DDL 默认值，返回 job_id。"""
        job_id = new_ulid()
        sql = "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions, max_attempts, last_error, idempotency_key, cost_budget) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"  # noqa: E501
        self._conn.execute(
            sql,
            (
                job_id,
                resource_id,
                capture_id,
                kind if kind is not None else self.KIND_CAPTURE,
                state.value,
                permissions_json,
                self._engine.policy.retry.max_attempts,
                last_error,
                idempotency_key,
                cost_budget,
            ),
        )
        return job_id

    def _fetch(self, job_id: str) -> JobRow | None:
        sql = "SELECT job_id, resource_id, capture_id, kind, state, permissions, attempts, max_attempts, last_error, created_at, updated_at, owner, lease_expires_at, idempotency_key, cost_calls, cost_budget FROM jobs WHERE job_id=?"  # noqa: E501
        row = self._conn.execute(sql, (job_id,)).fetchone()
        return None if row is None else _row_to_job(row)

    def _require(self, job_id: str) -> JobRow:
        job = self._fetch(job_id)
        if job is None:
            raise JobNotFound(job_id)
        return job
