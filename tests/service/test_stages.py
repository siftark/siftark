"""自动阶段调度测试（R02-T10，对应 R01-8/R01-9）。

登记幂等、正文取得才登记、执行（fake LLM/embedder）、未授权停留 queued、
重启安全（新实例捞起）、正文成功不依赖摘要成功、阶段 job 在任务列表可见。
"""

from __future__ import annotations

import sqlite3

import pytest

from siftark.service import ClipService
from siftark.service.stages import register_stage_jobs, run_due_stages

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"


def _stage_rows(cfg) -> list[tuple]:
    conn = sqlite3.connect(cfg.catalog_path)
    try:
        return conn.execute(
            "SELECT kind, state, last_error FROM jobs WHERE kind IN ('summarize','index')"
            " ORDER BY kind"
        ).fetchall()
    finally:
        conn.close()


class TestRegistration:
    def test_capture_with_body_registers_both_stages(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        svc.capture_url(ARTICLE_URL)
        rows = _stage_rows(cfg)
        kinds = {r[0] for r in rows}
        assert kinds == {"summarize", "index"}
        assert all(r[1] == "queued" for r in rows)

    def test_registration_idempotent(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        result = svc.capture_url(ARTICLE_URL)
        conn = sqlite3.connect(cfg.catalog_path)
        try:
            capture_id = conn.execute(
                "SELECT capture_id FROM captures WHERE resource_id=?",
                (result.resource_id,),
            ).fetchone()[0]
            # 重复登记幂等（零新增）
            assert register_stage_jobs(conn, result.resource_id, capture_id) == []
        finally:
            conn.close()

    def test_failed_capture_registers_nothing(self, cfg, load_fixture):
        import httpx

        def handler(request):
            return httpx.Response(404, text="gone")

        svc = ClipService(cfg, transport=httpx.MockTransport(handler))
        svc.capture_url(ARTICLE_URL)
        assert _stage_rows(cfg) == []


class _StubbedRegenerate:
    """实例级打桩：计数的 regenerate（stages 编排测试不耦合摘要管道内部，
    管道行为由 tests/summarize 自测）。"""

    def __init__(self, svc):
        self.svc = svc
        self.calls = 0
        self._orig = svc.regenerate_summary
        svc.regenerate_summary = self._run

    def _run(self, capture_id, *, fresh=False, auto=False):
        from siftark.service.actions import ActionResult, ActionStatus

        self.calls += 1
        return ActionResult(
            ok=True,
            action_status=ActionStatus.ACCEPTED,
            resource_id=None,
            capture_id=capture_id,
            message="stubbed",
            next_action=None,
        )

    def restore(self):
        self.svc.regenerate_summary = self._orig


class TestExecution:
    @pytest.fixture
    def seeded(self, cfg, make_transport):
        svc = ClipService(cfg, transport=make_transport())
        result = svc.capture_url(ARTICLE_URL)
        return svc, result

    def test_run_due_completes_stages_with_stub(self, cfg, seeded, monkeypatch):
        svc, _result = seeded
        stub = _StubbedRegenerate(svc)
        # embedder 确定性打桩为不可用（本机装了 fastembed 会真执行，断言失稳）
        monkeypatch.setattr(
            "siftark.search.embedder_factory.lazy_embedder", lambda: None
        )
        try:
            # index 执行需要 embedder：None 时跳过（诚实，留 queued）
            events = run_due_stages(svc)
        finally:
            stub.restore()
        outcomes = {e.kind: e.outcome for e in events if e.kind == "summarize"}
        assert outcomes.get("summarize") == "completed"
        rows = {r[0]: r[1] for r in _stage_rows(cfg)}
        assert rows["summarize"] == "completed"
        assert rows["index"] == "queued"  # 无 embedder：index 留 queued 等可用

    def test_rerun_does_not_rebill(self, seeded, monkeypatch):
        """幂等调度：阶段完成后不重复执行（再跑=零新调用）。"""
        svc, _ = seeded
        monkeypatch.setattr(
            "siftark.search.embedder_factory.lazy_embedder", lambda: None
        )
        stub = _StubbedRegenerate(svc)
        try:
            run_due_stages(svc)
            calls_after_first = stub.calls
            run_due_stages(svc)
        finally:
            stub.restore()
        assert stub.calls == calls_after_first  # 零新调用

    def test_restart_safe_new_instance_picks_up(self, cfg, seeded):
        """重启（新服务实例）后 queued 阶段照常捞起执行。"""
        svc, _ = seeded
        svc2 = ClipService(cfg, transport=None)  # 新实例=重启
        stub = _StubbedRegenerate(svc2)
        try:
            events = run_due_stages(svc2)
        finally:
            stub.restore()
        assert any(e.kind == "summarize" and e.outcome == "completed" for e in events)


class TestWaitingAuth:
    def test_unauthorized_cloud_stays_queued(self, cfg, make_transport, monkeypatch):
        """云端 provider 未授权 cloud_processing → 阶段停留 queued（零 LLM 调用）。"""
        from siftark.policy.gate import PermissionDenied

        svc = ClipService(cfg, transport=make_transport())
        svc.capture_url(ARTICLE_URL)
        calls = []

        def denied(capture_id, *, fresh=False, auto=False):
            calls.append(capture_id)
            raise PermissionDenied("cloud_processing", "未授权（测试桩）")

        svc.regenerate_summary = denied
        events = run_due_stages(svc)
        assert any(e.outcome == "waiting_auth" for e in events)
        rows = {r[0]: r[1] for r in _stage_rows(cfg)}
        assert rows["summarize"] == "queued"  # 等授权，不算失败、零 LLM 调用
        assert len(calls) == 1


class TestRealChainFailureDisplay:
    """R02-T12 审查修复回归：真链路（orchestrator→actions→pipeline）+
    fake provider 出坏输出 → 阶段 job 必须落失败态（不得 completed）。"""

    def test_citation_failure_lands_unavailable_stage(self, cfg, make_transport, monkeypatch):
        class _EndlessBad:
            """无论调用多少次都返回无引文的坏输出（v5 管道多段多调）。"""

            provider_name = "bad-fake"

            def complete(self, system, user, *, timeout_s=600):
                return "没有任何引用的空泛要点"

            def caps(self):
                from siftark.summarize.llm import LlmCaps

                return LlmCaps(provider_name="bad-fake", endpoint="local", model_id="bad-1")

        svc = ClipService(cfg, transport=make_transport())
        svc.capture_url(ARTICLE_URL)
        monkeypatch.setattr(
            "siftark.service.orchestrator.default_llm_provider",
            lambda policy, transport=None: _EndlessBad(),
        )
        events = run_due_stages(svc)
        summarize_events = [e for e in events if e.kind == "summarize"]
        assert summarize_events, "阶段未被扫描执行"
        assert summarize_events[0].outcome == "failed"
        assert summarize_events[0].detail == "citation_failed"
        import sqlite3 as _s3

        conn = _s3.connect(cfg.catalog_path)
        try:
            row = conn.execute(
                "SELECT state, last_error FROM jobs WHERE kind='summarize'"
            ).fetchone()
            assert row[0] == "unavailable"  # 确定性失败独立显示（G-A9）
            assert row[1] == "citation_failed"  # 持久保留具体失败原因
        finally:
            conn.close()

    def test_retry_never_targets_stage_job(self, cfg, make_transport):
        """审查 P1①：阶段 job 处于失败态时，retry 不得把它当重试对象。"""

        svc = ClipService(cfg, transport=make_transport())
        result = svc.capture_url(ARTICLE_URL)
        # 人为把 summarize 阶段 job 落失败态（模拟阶段失败后）
        import sqlite3 as _s3

        conn = _s3.connect(cfg.catalog_path)
        conn.execute(
            "UPDATE jobs SET state='retryable_failure', last_error='internal_error'"
            " WHERE kind='summarize'"
        )
        conn.commit()
        conn.close()
        action = svc.retry_resource(result.resource_id)
        # capture job 已 completed → retry 拒绝（而不是在阶段 job 上跑抓取）
        assert action.action_status.value == "rejected"
        conn = _s3.connect(cfg.catalog_path)
        try:
            kinds = conn.execute(
                "SELECT kind, state FROM jobs WHERE kind='summarize'"
            ).fetchall()
            # 阶段 job 未被当 capture 重跑（仍失败态、未变 queued）
            assert all(k[1] == "retryable_failure" for k in kinds)
        finally:
            conn.close()
