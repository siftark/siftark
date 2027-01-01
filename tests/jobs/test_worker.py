"""R03-T13 跨进程持久阶段执行器测试（核心循环；全离线）。

覆盖验收 V20/V21：全链（fake capture→summary/index，不依赖 UI）、授权
等待不忙循环、无 embedder 诚实等待、取消检查点（执行前/执行中守卫）、
pending_worker 判定、serve 常驻捡起跨进程新入队任务、双 worker 原子
认领、崩溃（kill 模拟）租约过期接管续跑、状态机中段恢复扫描、lease
周期续约、计费不确定性（uncertain_paid_call 不无界重发）。

全离线：LLM=ChainFakeLlm（从 prompt 解析 [doc:] 行构造合法结构化输出，
计数断言）、HTTP=httpx.MockTransport、embedder=FakeEmbeddingProvider，
零真实云调用、零真实库根。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from siftark.jobs import JobQueue
from siftark.jobs.queue import JobRow
from siftark.jobs.worker import (
    OUTCOMES,
    StageWorker,
    WorkerEvent,
    pending_worker_status,
    worker_owner_id,
)
from siftark.policy import NetworkGuard, Policy
from siftark.search.embeddings import FakeEmbeddingProvider
from siftark.service import ClipService, LibraryConfig
from siftark.service.stages import register_stage_jobs

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"
FIXTURES_DIR = Path(__file__).parent.parent / "adapters" / "fixtures"
_PUBLIC_ADDR = ["203.0.113.10"]  # TEST-NET-3：假 DNS，零真实网络


# ---------------------------------------------------------------------------
# 夹具（与 tests/service/conftest 同纪律；tests/jobs 白名单内自带）
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch):
    """capture 链路内建 NetworkGuard 走假 DNS 解析（零真实网络）。"""

    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)

    monkeypatch.setattr("siftark.adapters.web.pipeline.NetworkGuard", _factory)
    monkeypatch.setattr("siftark.service.orchestrator.NetworkGuard", _factory)


@pytest.fixture
def load_fixture() -> Callable[[str], str]:
    def _load(name: str) -> str:
        return (FIXTURES_DIR / name).read_text(encoding="utf-8")

    return _load


@pytest.fixture
def cfg(tmp_path: Path) -> LibraryConfig:
    return LibraryConfig(library_root=tmp_path / "libroot")


@pytest.fixture
def make_transport(load_fixture) -> Callable[..., httpx.MockTransport]:
    """默认服务正常文章页；path_prefix 模式服务 N 个不同文章 URL。"""

    def _make(*, path_prefix: str | None = None) -> httpx.MockTransport:
        html = load_fixture("article.html")

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            served = (path_prefix is None and url == ARTICLE_URL) or (
                path_prefix is not None and url.startswith(path_prefix)
            )
            if served:
                # 逐 URL 唯一标记段：多 capture 内容不同 → 摘要缓存键不串台
                # （缓存按内容哈希共享，同文多 capture 会互命中对方的 doc 绑定）
                body = html.replace(
                    "</article>",
                    f"<p>本篇的唯一定位标记段落：{url}。</p></article>",
                )
                return httpx.Response(
                    200,
                    text=body,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                )
            return httpx.Response(404, text="not found")

        return httpx.MockTransport(handler)

    return _make


class ChainFakeLlm:
    """全链假 LLM（CountingTransport 精神：计数断言）。

    提取调用从 user prompt 解析 ``[doc:id] text`` 行，构造合法结构化
    输出（point/quote 均取原文前缀 → 引文逐字/数字一致性天然成立）；
    整合调用原样回放最近一次提取的 points（INTEGRATE 语义=原样复制）；
    复核调用脚本化全放行（同 tests/summarize/smlib 口径）。
    """

    provider_name = "chain-fake"

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls = 0
        self.extract_calls = 0
        self.integrate_calls = 0
        self.review_calls = 0
        self._last_points: dict | None = None

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        from siftark.summarize.evidence import (
            SYSTEM_SEMANTIC_REVIEW,
            semantic_review_keys,
        )
        from siftark.summarize.prompts import INTEGRATE_SYSTEM

        if self.delay:
            time.sleep(self.delay)
        self.calls += 1
        if system == SYSTEM_SEMANTIC_REVIEW:
            self.review_calls += 1
            items = [
                {"key": key, "faithful": "yes", "reason": "脚本化放行"}
                for key in semantic_review_keys(user)
            ]
            return json.dumps({"items": items}, ensure_ascii=False)
        if system == INTEGRATE_SYSTEM:
            self.integrate_calls += 1
            payload = dict(self._last_points or {"points": []})
            payload.setdefault("one_line", "链路测试的一句话概括。")
            return "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
        self.extract_calls += 1
        pairs = re.findall(r"\[doc:([^\]]+)\]\s*(.+)", user)
        points: list[dict] = []
        if pairs:
            doc_id, text = pairs[0]
            points.append(
                {
                    "point": text[: min(40, len(text))],
                    "doc_id": doc_id,
                    "quote": text[: min(24, len(text))],
                }
            )
        self._last_points = {"points": points}
        return "```json\n" + json.dumps(self._last_points, ensure_ascii=False) + "\n```"

    def caps(self):
        from siftark.summarize.llm import LlmCaps

        return LlmCaps(
            provider_name=self.provider_name, endpoint="fake://local", model_id="chain-1"
        )


def patch_chain_llm(monkeypatch, provider: ChainFakeLlm) -> None:
    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider",
        lambda policy, transport=None: provider,
    )


class ChainLlmFactory:
    """每次构造新 ChainFakeLlm（线程隔离：双 worker 并发时 _last_points
    不跨 capture 串台），聚合调用计数供断言。default_llm_provider 同签名。"""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.providers: list[ChainFakeLlm] = []

    def __call__(self, policy=None, transport=None) -> ChainFakeLlm:
        provider = ChainFakeLlm(delay=self.delay)
        self.providers.append(provider)
        return provider

    @property
    def calls(self) -> int:
        return sum(p.calls for p in self.providers)


# ---------------------------------------------------------------------------
# 播种/读数助手
# ---------------------------------------------------------------------------


def _db(cfg: LibraryConfig) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.catalog_path)
    conn.row_factory = sqlite3.Row
    return conn


def _vec_db(cfg: LibraryConfig) -> sqlite3.Connection:
    """带 sqlite-vec 扩展的连接（vec_docs 虚表查询用；扩展是连接级状态）。"""
    from siftark.search.vecindex import load_vec_extension

    conn = _db(cfg)
    load_vec_extension(conn)
    return conn


def seed_captured(svc: ClipService, url: str = ARTICLE_URL) -> tuple[str, str]:
    """capture 一个文章 URL（正文可得 → summarize/index 阶段 job 已登记）。"""
    result = svc.capture_url(url)
    conn = _db(svc.cfg)
    try:
        row = conn.execute(
            "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC LIMIT 1",  # noqa: E501
            (result.resource_id,),
        ).fetchone()
        return result.resource_id, str(row["capture_id"])
    finally:
        conn.close()


def stage_job(cfg: LibraryConfig, kind: str) -> JobRow | None:
    conn = _db(cfg)
    try:
        row = conn.execute(
            "SELECT job_id, state, last_error, owner, lease_expires_at, cost_calls,"
            " cost_budget FROM jobs WHERE kind=? ORDER BY created_at DESC LIMIT 1",
            (kind,),
        ).fetchone()
        if row is None:
            return None
        return JobRow(
            job_id=row["job_id"],
            resource_id=None,
            capture_id=None,
            kind=kind,
            state=row["state"],  # type: ignore[arg-type]
            permissions="{}",
            attempts=0,
            max_attempts=3,
            last_error=row["last_error"],
            created_at="",
            updated_at="",
            owner=row["owner"],
            lease_expires_at=row["lease_expires_at"],
            cost_calls=int(row["cost_calls"] or 0),
            cost_budget=row["cost_budget"],
        )
    finally:
        conn.close()


def remaining_stage_jobs(cfg: LibraryConfig) -> int:
    conn = _db(cfg)
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE kind IN ('summarize','index')"
                " AND state='queued'"
            ).fetchone()["n"]
        )
    finally:
        conn.close()


def make_worker(svc: ClipService, **kwargs) -> StageWorker:
    kwargs.setdefault("embedder", FakeEmbeddingProvider(dim=1024))
    kwargs.setdefault("owner", "w-test")
    kwargs.setdefault("lease_seconds", 60.0)
    return StageWorker(svc, **kwargs)


# ---------------------------------------------------------------------------
# 核心循环：全链（V20——只起服务与执行器，不依赖 UI）
# ---------------------------------------------------------------------------


class TestFullChain:
    def test_capture_then_worker_completes_both_stages(
        self, cfg, make_transport, monkeypatch
    ):
        svc = ClipService(cfg, transport=make_transport())
        _rid, _cid = seed_captured(svc)
        chain = ChainFakeLlm()
        patch_chain_llm(monkeypatch, chain)
        worker = make_worker(svc)
        events = worker.run_once()
        outcomes = {(e.kind, e.outcome) for e in events}
        assert ("summarize", "completed") in outcomes
        assert ("index", "completed") in outcomes
        # 落库终态 + 派生物真实存在（摘要 artifact + 向量行）
        assert stage_job(cfg, "summarize").state == "completed"
        assert stage_job(cfg, "index").state == "completed"
        conn = _vec_db(cfg)
        try:
            assert conn.execute(
                "SELECT 1 FROM artifacts WHERE kind='summary'"
            ).fetchone() is not None
            assert int(
                conn.execute("SELECT COUNT(*) AS n FROM vec_docs").fetchone()["n"]
            ) > 0
        finally:
            conn.close()
        # 计费上限（契约 §8：单批+整合+复核=3）
        assert chain.calls == 3
        assert stage_job(cfg, "summarize").cost_calls == 3
        # 幂等重跑：零新调用（摘要已存在→noop 不再执行）
        before = chain.calls
        again = worker.run_once()
        assert again == []
        assert chain.calls == before

    def test_summarize_failure_lands_failure_state(self, cfg, make_transport):
        """摘要失败如实落态（不冒充完成）；index 独立完成（互不抹掉结果）。"""
        from siftark.service.actions import ActionResult, ActionStatus
        from siftark.summarize.pipeline import SummarizeOutcome

        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)

        def bad_summary(capture_id, *, fresh=False, auto=False):
            return ActionResult(
                ok=True,
                action_status=ActionStatus.ACCEPTED,
                next_action="",
                message="stub",
                capture_id=capture_id,
                summary_outcome=SummarizeOutcome(
                    ok=False,
                    error_category="citation_failed",
                    summary_path=None,
                    citations_total=0,
                    citations_valid=0,
                    prompt_version=5,
                    model_revision=None,
                ),
            )

        svc.regenerate_summary = bad_summary
        worker = make_worker(svc)
        events = worker.run_once()
        outcomes = {(e.kind, e.outcome) for e in events}
        assert ("summarize", "failed") in outcomes
        assert ("index", "completed") in outcomes
        assert stage_job(cfg, "summarize").state == "unavailable"
        assert stage_job(cfg, "index").state == "completed"


# ---------------------------------------------------------------------------
# 授权等待 / embedder 等待（不忙循环）
# ---------------------------------------------------------------------------


class TestWaitingStates:
    def test_waiting_auth_releases_and_no_busy_loop(self, cfg, make_transport):
        from siftark.policy.gate import PermissionDenied

        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        calls = []

        def denied(capture_id, *, fresh=False, auto=False):
            calls.append(capture_id)
            raise PermissionDenied("cloud_processing", "未授权（测试桩）")

        svc.regenerate_summary = denied
        worker = make_worker(svc)
        events = worker.run_once()
        assert any(e.outcome == "waiting_auth" and e.kind == "summarize" for e in events)
        # 同一轮不反认领（授权等待不忙循环）：恰好一次尝试
        assert len(calls) == 1
        job = stage_job(cfg, "summarize")
        assert job.state == "queued"  # 等授权不算失败、零 LLM 调用
        assert job.owner is None  # 已释放（不占租约空转）

    def test_missing_embedder_waits_honestly(self, cfg, make_transport, monkeypatch):
        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        chain = ChainFakeLlm()
        patch_chain_llm(monkeypatch, chain)
        worker = make_worker(svc, embedder=None)
        events = worker.run_once()
        outcomes = {(e.kind, e.outcome) for e in events}
        assert ("summarize", "completed") in outcomes
        assert ("index", "waiting_embedder") in outcomes
        assert stage_job(cfg, "index").state == "queued"  # 原样 queued，不冒充
        # embedder 就位后补齐
        worker2 = make_worker(svc)
        events2 = worker2.run_once()
        assert any(e.kind == "index" and e.outcome == "completed" for e in events2)
        assert stage_job(cfg, "index").state == "completed"


# ---------------------------------------------------------------------------
# 取消检查点
# ---------------------------------------------------------------------------


class TestCancelCheckpoints:
    def test_cancel_before_execution_skips_job(self, cfg, make_transport, monkeypatch):
        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        chain = ChainFakeLlm()
        patch_chain_llm(monkeypatch, chain)

        def cancel_hook(job: JobRow) -> None:
            if job.kind != "summarize":
                return  # 只取消 summarize（index 照常执行的对照）
            conn = _db(cfg)
            try:
                JobQueue(conn, svc.engine).cancel(job.job_id)
            finally:
                conn.close()

        worker = make_worker(svc, pre_execute=cancel_hook)
        events = worker.run_once()
        outcomes = {(e.kind, e.outcome) for e in events}
        assert ("summarize", "cancelled") in outcomes
        assert stage_job(cfg, "summarize").state == "cancelled"
        assert chain.calls == 0  # 取消优先于执行（零计费调用）
        # 未取消的 index 照常完成（单 job 取消不牵连）
        assert ("index", "completed") in outcomes

    def test_cancel_during_execution_guard_wins(self, cfg, make_transport):
        """执行期间用户取消：守卫条件 UPDATE 不覆盖 cancelled（检查点②）。"""
        from siftark.service.actions import ActionResult, ActionStatus

        svc = ClipService(cfg, transport=make_transport())
        _rid, _cid = seed_captured(svc)
        job_id = stage_job(cfg, "summarize").job_id

        def cancel_then_accept(capture_id, *, fresh=False, auto=False):
            conn = _db(cfg)
            try:
                JobQueue(conn, svc.engine).cancel(job_id)
            finally:
                conn.close()
            return ActionResult(
                ok=True,
                action_status=ActionStatus.ACCEPTED,
                next_action="",
                message="stub",
                capture_id=capture_id,
            )

        svc.regenerate_summary = cancel_then_accept
        worker = make_worker(svc)
        events = worker.run_once()
        summarize_events = [e for e in events if e.kind == "summarize"]
        assert summarize_events and summarize_events[0].outcome == "cancelled"
        assert stage_job(cfg, "summarize").state == "cancelled"  # 不被 completed 覆盖


# ---------------------------------------------------------------------------
# pending_worker 判定（无执行器状态展示，接线归主控）
# ---------------------------------------------------------------------------


class TestPendingWorkerStatus:
    def test_no_jobs_not_pending(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        status = pending_worker_status(svc)
        assert status["pending_worker"] is False
        assert status["hint"] is None

    def test_queued_without_worker_is_pending(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        status = pending_worker_status(svc)
        assert status["pending_worker"] is True
        assert status["queued"] == {"summarize": 1, "index": 1}
        assert "siftark worker" in status["hint"]

    def test_live_lease_means_worker_present(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        conn = _db(cfg)
        try:
            JobQueue(conn, svc.engine).claim("summarize", "w-alive", lease_seconds=300)
        finally:
            conn.close()
        status = pending_worker_status(svc)
        assert status["pending_worker"] is False
        assert status["active_workers"] == 1
        assert status["owner_ids"] == ["w-alive"]

    def test_executing_state_lease_counts_as_alive(self, cfg, make_transport):
        """返修 P2-2 回归锁：index 执行中（state 已推进）的活租约也计入
        active_workers——按 queued 过滤会漏掉执行中的执行器、误报 pending。"""
        from siftark.jobs import JobState

        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        conn = _db(cfg)
        try:
            queue = JobQueue(conn, svc.engine)
            queue.claim("index", "w-running", lease_seconds=300)
            job_id = stage_job(cfg, "index").job_id
            queue.transition(job_id, JobState.PROBING)  # 执行中形态（state≠queued）
        finally:
            conn.close()
        status = pending_worker_status(svc)
        assert status["active_workers"] == 1  # 活租约不计 state
        assert status["pending_worker"] is False  # 不误报「无执行器」

    def test_owner_id_shape(self):
        owner = worker_owner_id()
        assert owner.count(":") == 2 and owner.split(":")[0]  # host:pid:uuid


# ---------------------------------------------------------------------------
# serve 常驻：跨进程新入队任务捡起（不是只启动扫描一次）
# ---------------------------------------------------------------------------


class TestServeLoop:
    def test_serve_picks_up_newly_enqueued_cross_process(
        self, cfg, make_transport, monkeypatch
    ):
        svc = ClipService(cfg, transport=make_transport())
        rid, cid = seed_captured(svc)
        chain = ChainFakeLlm()
        patch_chain_llm(monkeypatch, chain)
        worker = make_worker(svc)
        assert worker.run_once()  # 初始批次清空
        collected: list[WorkerEvent] = []
        worker.on_event = collected.append
        stop = threading.Event()
        thread = threading.Thread(
            target=worker.serve,
            kwargs={"poll_interval": 0.05, "stop": stop, "max_idle_cycles": 200},
            daemon=True,
        )
        thread.start()
        try:
            time.sleep(0.15)  # 让 serve 进入空转休眠
            # 「另一进程」重新登记阶段任务（独立连接：register_stage_jobs）
            conn = sqlite3.connect(cfg.catalog_path)
            conn.row_factory = sqlite3.Row
            try:
                new_jobs = register_stage_jobs(conn, rid, cid)
            finally:
                conn.close()
            assert set(new_jobs)  # 终态后重登记=新 queued job
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if set(new_jobs) <= {e.job_id for e in collected}:
                    break
                time.sleep(0.02)
            assert set(new_jobs) <= {e.job_id for e in collected}  # ≤poll_interval 级捡起
        finally:
            stop.set()
            thread.join(timeout=3.0)
        for event in collected:
            assert event.outcome in OUTCOMES  # 事件封闭集纪律

    def test_serve_waits_at_poll_interval_when_only_waiting_jobs(
        self, cfg, make_transport
    ):
        """返修 P1-1 回归锁：等待态任务（waiting_auth/waiting_embedder）在场
        时 serve 按 poll_interval 休眠——循环次数 ≈ 时间窗/间隔（有界），
        不得全速 churn（修复前 2s 窗口实测 ~982 轮）。"""
        from siftark.policy.gate import PermissionDenied

        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        auth_calls: list[str] = []

        def denied(capture_id, *, fresh=False, auto=False):
            auth_calls.append(capture_id)
            raise PermissionDenied("cloud_processing", "未授权（测试桩）")

        svc.regenerate_summary = denied
        worker = make_worker(svc, embedder=None)  # index 也处于 waiting_embedder
        rounds: list[int] = []
        original_run_once = worker.run_once

        def counting_run_once(**kwargs):
            rounds.append(1)
            return original_run_once(**kwargs)

        worker.run_once = counting_run_once  # type: ignore[method-assign]
        stop = threading.Event()
        thread = threading.Thread(
            target=worker.serve,
            kwargs={"poll_interval": 0.1, "stop": stop, "max_idle_cycles": 10_000},
            daemon=True,
        )
        thread.start()
        try:
            time.sleep(1.0)  # 10 个 poll 间隔的窗口
        finally:
            stop.set()
            thread.join(timeout=3.0)
        # 有界：窗口/间隔=10，容忍调度抖动取 3 倍上界；全速（修复前）为数百~千次
        assert len(rounds) <= 30, f"serve 等待态忙循环（{len(rounds)} 轮/1s）"
        assert len(rounds) >= 2  # 仍在按间隔轮询（等待任务照常重试）
        # 等待语义未破坏：授权尝试随轮次进行，job 停留 queued 且认领已释放
        assert 2 <= len(auth_calls) <= 30
        job = stage_job(cfg, "summarize")
        assert job.state == "queued" and job.owner is None


# ---------------------------------------------------------------------------
# 双 worker 原子认领（V21：每个 job 恰一方 claim）
# ---------------------------------------------------------------------------


class TestDualWorker:
    def test_completed_events_survive_later_claim_failure(self, cfg, make_transport, monkeypatch):
        prefix = "https://blog.example.com/claim-failure/"
        svc = ClipService(cfg, transport=make_transport(path_prefix=prefix))
        for i in range(3):
            seed_captured(svc, f"{prefix}p{i}")
        collected: list[WorkerEvent] = []
        worker = StageWorker(
            svc, embedder=FakeEmbeddingProvider(dim=1024),
            kinds=("index",), on_event=collected.append,
        )
        real_claim = worker._claim
        calls = 0

        def claim(kind):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise sqlite3.OperationalError("database is locked")
            return real_claim(kind)

        monkeypatch.setattr(worker, "_claim", claim)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            worker.run_once()
        conn = _db(cfg)
        try:
            completed = {
                str(row["job_id"]) for row in conn.execute(
                    "SELECT job_id FROM jobs WHERE kind='index' AND state='completed'"
                )
            }
            assert len(completed) == 2
            assert {e.job_id for e in collected if e.outcome == "completed"} == completed
            assert len(collected) == 2
        finally:
            conn.close()
        monkeypatch.setattr(worker, "_claim", real_claim)
        worker.run_once()
        assert len(collected) == 3
        assert len({e.job_id for e in collected}) == 3

    def test_two_workers_partition_jobs_exactly_once(self, cfg, make_transport, monkeypatch):
        prefix = "https://blog.example.com/multi/"
        svc = ClipService(cfg, transport=make_transport(path_prefix=prefix))
        for i in range(6):
            seed_captured(svc, f"{prefix}p{i}")
        factory = ChainLlmFactory(delay=0.03)  # 慢执行制造真实并发窗口
        monkeypatch.setattr(
            "siftark.service.orchestrator.default_llm_provider", factory
        )
        barrier = threading.Barrier(2)
        collected: dict[str, list[WorkerEvent]] = {"A": [], "B": []}

        def loop(name: str, worker: StageWorker) -> None:
            barrier.wait()
            while True:
                events = worker.run_once()
                collected[name].extend(events)
                if remaining_stage_jobs(cfg) == 0:
                    return  # 全部收口（另一 worker 可能仍在执行最后一批）
                if not events:
                    time.sleep(0.01)

        workers = [
            StageWorker(
                svc,
                embedder=FakeEmbeddingProvider(dim=1024),
                owner=f"w-{name}",
                lease_seconds=30.0,
            )
            for name in ("A", "B")
        ]
        threads = [
            threading.Thread(target=loop, args=(name, w), daemon=True)
            for name, w in zip(("A", "B"), workers, strict=True)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
        assert not any(t.is_alive() for t in threads)
        all_events = collected["A"] + collected["B"]
        for name in ("A", "B"):
            assert collected[name], "两个 worker 应各分到任务（真实并发）"
        for kind in ("summarize", "index"):
            ids = [e.job_id for e in all_events if e.kind == kind]
            assert len(ids) == 6  # 每个 job 恰执行一次
            assert len(set(ids)) == 6  # 无双方认领同一 job
        conn = _db(cfg)
        try:
            for kind in ("summarize", "index"):
                # 返修低危：按 COUNT 断言全部 6 行（原 dict 形态 last-row-wins
                # 漏检「部分失败」形态）
                done = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM jobs WHERE kind=?"
                        " AND state='completed'",
                        (kind,),
                    ).fetchone()["n"]
                )
                assert done == 6, f"{kind} 完成数 {done}/6"
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 崩溃恢复：租约过期接管 + 状态机中段恢复 + 续约
# ---------------------------------------------------------------------------


DEAD_NOW = "2020-01-01T00:00:00.000Z"  # 让 dead worker 的租约相对真实时钟早已过期


class TestCrashRecovery:
    def test_dead_lease_takeover_resumes_and_completes(
        self, cfg, make_transport, monkeypatch
    ):
        """kill 模拟：认领后崩溃（job 停留 queued+owner+过期租约）→接管续跑。"""
        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        chain = ChainFakeLlm()
        patch_chain_llm(monkeypatch, chain)
        conn = _db(cfg)
        try:
            queue = JobQueue(conn, svc.engine)
            job_id = stage_job(cfg, "summarize").job_id
            dead = queue.claim("summarize", "dead:1", lease_seconds=60, now=DEAD_NOW)
            assert dead is not None and dead.job_id == job_id
        finally:
            conn.close()
        worker = make_worker(svc)
        events = worker.run_once()
        assert any(
            e.kind == "summarize" and e.outcome == "completed" for e in events
        )
        job = stage_job(cfg, "summarize")
        assert job.state == "completed" and job.owner is None
        assert chain.calls == 3  # 接管者完整重跑（结果此前缺失）

    def test_recovery_scan_probing_back_to_queue(self, cfg, make_transport, monkeypatch):
        """死于状态机中段（probing）+过期租约 → 恢复扫描回队并执行完成。"""
        from siftark.jobs import JobState

        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        patch_chain_llm(monkeypatch, ChainFakeLlm())  # 同轮会执行 summarize：离线打桩
        conn = _db(cfg)
        try:
            queue = JobQueue(conn, svc.engine)
            job_id = stage_job(cfg, "index").job_id
            queue.claim("index", "dead:1", lease_seconds=60, now=DEAD_NOW)
            queue.transition(job_id, JobState.PROBING)
        finally:
            conn.close()
        worker = make_worker(svc)
        events = worker.run_once()
        assert any(e.outcome == "recovered" for e in events)
        assert stage_job(cfg, "index").state == "completed"

    def test_recovery_scan_processing_retries_or_fails_honestly(
        self, cfg, make_transport, monkeypatch
    ):
        """processing+过期租约：attempts 未耗尽→回队重跑；耗尽→如实 unavailable。"""
        from siftark.jobs import JobState

        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        patch_chain_llm(monkeypatch, ChainFakeLlm())  # 同轮会执行 summarize：离线打桩
        conn = _db(cfg)
        try:
            queue = JobQueue(conn, svc.engine)
            job_id = stage_job(cfg, "index").job_id
            queue.claim("index", "dead:1", lease_seconds=60, now=DEAD_NOW)
            queue.transition(job_id, JobState.PROBING)
            queue.transition(job_id, JobState.METADATA_SAVED)
            queue.transition(job_id, JobState.PROCESSING)
        finally:
            conn.close()
        worker = make_worker(svc)
        events = worker.run_once()
        assert any(e.outcome == "recovered" for e in events)
        assert any(e.kind == "index" and e.outcome == "completed" for e in events)

        # 第二个 capture：耗尽 attempts 后恢复必须如实失败（不无限重试）
        conn = _db(cfg)
        try:
            rid2 = "RID-W-EXH"
            cid2 = "CAP-W-EXH"
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, part_id,"
                " content_type) VALUES (?, 'web', ?, NULL, 'article')",
                (rid2, "web://" + rid2),
            )
            conn.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url,"
                " captured_at, access_state, coverage_mode, dir)"
                " VALUES (?, ?, ?, '2026-10-06T00:00:00Z', 'public', 'full_text', 'x')",
                (cid2, rid2, "https://example.com/x"),
            )
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, text)"
                " VALUES ('D-W-EXH-1', ?, 0, '恢复耗尽路径的正文段')",
                (cid2,),
            )
            conn.commit()  # 显式提交：register_stage_jobs 自带 BEGIN（不能嵌套）
            job2 = register_stage_jobs(conn, rid2, cid2, kinds=("index",))[0]
            conn.execute(
                "UPDATE jobs SET state='processing', owner='dead:2',"
                " lease_expires_at=?, attempts=2 WHERE job_id=?",
                (DEAD_NOW, job2),
            )
            conn.commit()
        finally:
            conn.close()
        worker2 = make_worker(svc)
        events2 = worker2.run_once()
        assert any(
            e.outcome == "recover_failed" and e.detail == "attempts_exhausted"
            for e in events2
        )
        conn = _db(cfg)
        try:
            state = conn.execute(
                "SELECT state FROM jobs WHERE job_id=?", (job2,)
            ).fetchone()["state"]
        finally:
            conn.close()
        assert state == "unavailable"

    def test_live_mid_machine_job_not_touched(self, cfg, make_transport):
        """ownerless 在跑行（legacy runner 驱动、无租约）不被恢复扫描碰。"""
        from siftark.jobs import JobState
        from siftark.service.actions import ActionResult, ActionStatus

        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        # summarize 打桩（本测试只看恢复扫描，不让 summarize 真执行）
        svc.regenerate_summary = (
            lambda capture_id, *, fresh=False, auto=False: ActionResult(
                ok=True, action_status=ActionStatus.ACCEPTED, next_action="",
                message="stub", capture_id=capture_id,
            )
        )
        conn = _db(cfg)
        try:
            queue = JobQueue(conn, svc.engine)
            job_id = stage_job(cfg, "index").job_id
            queue.transition(job_id, JobState.PROBING)  # 无 claim（legacy 形态）
        finally:
            conn.close()
        worker = make_worker(svc, embedder=None)  # 也无 embedder：纯看扫描
        events = worker.run_once()
        assert not any(e.outcome in ("recovered", "recover_failed") for e in events)
        conn = _db(cfg)
        try:
            state = conn.execute(
                "SELECT state FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()["state"]
        finally:
            conn.close()
        assert state == "probing"  # 原样保留

    def test_lease_keeper_renews_during_long_job(self, cfg, make_transport):
        """长任务期间周期续约：租约保持新鲜（他方抢不走）+续约计数>0。"""
        from siftark.service.actions import ActionResult, ActionStatus

        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)

        def slow_summary(capture_id, *, fresh=False, auto=False):
            time.sleep(0.7)
            return ActionResult(
                ok=True,
                action_status=ActionStatus.ACCEPTED,
                next_action="",
                message="slow stub",
                capture_id=capture_id,
            )

        svc.regenerate_summary = slow_summary
        worker = StageWorker(
            svc,
            embedder=None,
            owner="w-slow",
            lease_seconds=0.9,  # 续约间隔 0.3s：0.7s 任务内至少一次续约
        )
        done = threading.Event()

        def run() -> None:
            worker.run_once()
            done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            time.sleep(0.35)  # 进入执行期
            # 租约已被续约过 → 竞争者抢不走
            conn = _db(cfg)
            try:
                stolen = JobQueue(conn, svc.engine).claim(
                    "summarize", "w-thief", lease_seconds=30
                )
            finally:
                conn.close()
            assert stolen is None
            assert done.wait(timeout=5.0)
        finally:
            thread.join(timeout=5.0)
        assert worker.stats.renews >= 1
        assert stage_job(cfg, "summarize").state == "completed"


# ---------------------------------------------------------------------------
# 计费不确定性（uncertain_paid_call 不无界重发）
# ---------------------------------------------------------------------------


class TestUncertainPaidCall:
    def test_exhausted_budget_does_not_reissue(self, cfg, make_transport, monkeypatch):
        """计费已计数+结果缺失+预算耗尽 → 不再发起付费调用，如实失败。"""
        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        chain = ChainFakeLlm()
        patch_chain_llm(monkeypatch, chain)
        conn = _db(cfg)
        try:
            queue = JobQueue(conn, svc.engine)
            job_id = stage_job(cfg, "summarize").job_id
            queue.claim("summarize", "dead:9", lease_seconds=60, now=DEAD_NOW)
            queue.record_cost(job_id, 3)  # 契约 §8 预算=3：崩溃前已计满
        finally:
            conn.close()
        worker = make_worker(svc)
        events = worker.run_once()
        marked = [e for e in events if e.uncertain_paid_call]
        assert marked and marked[0].outcome == "failed"
        assert marked[0].detail == "uncertain_paid_call_budget_exhausted"
        assert chain.calls == 0  # 零重发（幂等≠exactly-once：不无界重发收费）
        job = stage_job(cfg, "summarize")
        assert job.state == "unavailable" and job.last_error == "internal_error"

    def test_below_budget_allows_bounded_retry(self, cfg, make_transport, monkeypatch):
        """计费不确定但预算未尽 → 允许一次有界重试（每轮认领重检）。"""
        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        chain = ChainFakeLlm()
        patch_chain_llm(monkeypatch, chain)
        conn = _db(cfg)
        try:
            queue = JobQueue(conn, svc.engine)
            job_id = stage_job(cfg, "summarize").job_id
            queue.claim("summarize", "dead:8", lease_seconds=60, now=DEAD_NOW)
            queue.record_cost(job_id, 1)  # 崩溃前计过 1 次、结果缺失
        finally:
            conn.close()
        worker = make_worker(svc)
        events = worker.run_once()
        assert any(
            e.uncertain_paid_call and e.outcome == "completed" for e in events
        )
        assert chain.calls == 3  # 有界重试一轮（单批+整合+复核）
        job = stage_job(cfg, "summarize")
        assert job.state == "completed"
        assert job.cost_calls == 4  # 1（前次不确定）+3（本轮）——受检于下轮预算闸门

    def test_confirmed_result_is_not_uncertain(self, cfg, make_transport, monkeypatch):
        """计费已计数但摘要 artifact 已在（崩溃于落终态前）→ 非 uncertain，
        重跑走 noop 缓存（零新调用）收口。"""
        svc = ClipService(cfg, transport=make_transport())
        seed_captured(svc)
        chain = ChainFakeLlm()
        patch_chain_llm(monkeypatch, chain)
        worker = make_worker(svc)
        worker.run_once()  # 正常完成（artifact+cost_calls=3 落库）
        # 人为把 job 拉回 queued+过期租约（模拟「落终态前崩溃」的等价形态）
        conn = _db(cfg)
        try:
            job_id = stage_job(cfg, "summarize").job_id
            conn.execute(
                "UPDATE jobs SET state='queued', owner='dead:7', lease_expires_at=?"
                " WHERE job_id=?",
                (DEAD_NOW, job_id),
            )
            conn.commit()
        finally:
            conn.close()
        before = chain.calls
        events = worker.run_once()
        assert any(
            not e.uncertain_paid_call and e.outcome == "noop" for e in events
        )
        assert chain.calls == before  # 结果已确认：零新付费调用
