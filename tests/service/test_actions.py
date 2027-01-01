"""service/actions 三动作之 retry / refetch（R02-T08；全离线 MockTransport）。

R01-11 验收锚点：503 后 retry 产生**第二次真实 mock 请求**并恢复；
正常重复提交仍只一次获取（幂等不被破坏）；refetch 新 capture 且旧原件
哈希不变；运行中重复点击 conflict；重启后以 jobs 表为准不卡死。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

import httpx
import pytest

from siftark.adapters.web import capture_web_page
from siftark.catalog import connect as catalog_connect
from siftark.identity.types import CanonicalIdentity, UrlIdentity
from siftark.jobs import JobQueue, JobState
from siftark.service import ClipService, LibraryConfig
from siftark.service.actions import (
    ActionStatus,
    auto_regenerate_budget,
    refetch,
    retry,
)

#: 与 tests/service/conftest.py 一致的文章页 URL（canonical=native_id）
ARTICLE_URL = "https://blog.example.com/posts/local-first-library"

# ---------------------------------------------------------------------------
# 基件：可控 MockTransport（按命中序返回页面响应；精确计数主页面请求）
# ---------------------------------------------------------------------------


class PageTransport(httpx.MockTransport):
    """对 ARTICLE_URL 按序返回 ``pages`` 里的 (status, html)；其余请求 404。

    ``page_hits`` 记录主页面命中序号列表（R01-11 的「真实请求次数」证据）。
    """

    def __init__(self, pages: list[tuple[int, str]]) -> None:
        self.page_hits: list[int] = []
        self._pages = list(pages)

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == ARTICLE_URL:
                self.page_hits.append(len(self.page_hits) + 1)
                status, html = self._pages.pop(0) if self._pages else (200, "<html></html>")
                return httpx.Response(
                    status, text=html, headers={"Content-Type": "text/html; charset=utf-8"}
                )
            return httpx.Response(404, text="not found")

        super().__init__(handler)


@pytest.fixture
def make_web_identity():
    def _make() -> UrlIdentity:
        return UrlIdentity(
            submitted_url=ARTICLE_URL,
            resolved_page_url=None,
            identity=CanonicalIdentity(
                platform="web", native_id=ARTICLE_URL, part_id=None, extra={}
            ),
        )

    return _make


class ActionsHarness:
    """服务 + 同库的动作层连接（模块级函数的 service 语境）。"""

    def __init__(self, cfg: LibraryConfig, transport: httpx.BaseTransport) -> None:
        self.cfg = cfg
        self.transport = transport
        self.service = ClipService(cfg, transport=transport)
        self.conn: sqlite3.Connection = catalog_connect(cfg.catalog_path)
        self.queue = JobQueue(self.conn, self.service.engine)

    def web_executor(self, conn, queue, job_id, resource_id):
        return capture_web_page(
            conn,
            queue,
            job_id,
            library_root=self.cfg.library_root,
            policy=self.service.policy,
            transport=self.transport,
            submitted_url=ARTICLE_URL,
        )

    def close(self) -> None:
        self.conn.close()


@pytest.fixture
def harness(cfg, load_fixture):
    """503 一次后恢复正常的文章页（R01-11 主链）。"""
    good = load_fixture("article.html")
    transport = PageTransport([(503, "service unavailable"), (200, good)])
    h = ActionsHarness(cfg, transport)
    yield h
    h.close()


@pytest.fixture
def two_page_harness(cfg, load_fixture):
    """两次成功但内容不同的文章页（refetch 新 capture 用）。"""

    def _make(first_html: str, second_html: str) -> ActionsHarness:
        return ActionsHarness(cfg, PageTransport([(200, first_html), (200, second_html)]))

    return _make


#: 各目标状态的合法路径（states 白名单内的边；失败态带类别）
_STATE_PATHS: dict[JobState, list[tuple[JobState, str | None]]] = {
    JobState.PROBING: [(JobState.PROBING, None)],
    JobState.METADATA_SAVED: [(JobState.PROBING, None), (JobState.METADATA_SAVED, None)],
    JobState.CONTENT_SAVED: [
        (JobState.PROBING, None),
        (JobState.METADATA_SAVED, None),
        (JobState.CONTENT_SAVED, None),
    ],
    JobState.PROCESSING: [
        (JobState.PROBING, None),
        (JobState.METADATA_SAVED, None),
        (JobState.PROCESSING, None),
    ],
    JobState.COMPLETED: [
        (JobState.PROBING, None),
        (JobState.METADATA_SAVED, None),
        (JobState.CONTENT_SAVED, None),
        (JobState.COMPLETED, None),
    ],
    JobState.AWAITING_DEEP_READ: [
        (JobState.PROBING, None),
        (JobState.METADATA_SAVED, None),
        (JobState.AWAITING_DEEP_READ, None),
    ],
    JobState.PARTIAL: [
        (JobState.PROBING, None),
        (JobState.METADATA_SAVED, None),
        (JobState.PARTIAL, "decode_error"),
    ],
    JobState.RETRYABLE_FAILURE: [(JobState.RETRYABLE_FAILURE, "network_error")],
    JobState.NEEDS_LOGIN: [(JobState.NEEDS_LOGIN, "auth_expired")],
    JobState.NEEDS_CLIENT: [(JobState.NEEDS_CLIENT, "needs_client")],
    JobState.NEEDS_FILE: [(JobState.NEEDS_FILE, "needs_file")],
    JobState.UNAVAILABLE: [(JobState.UNAVAILABLE, "upstream_gone")],
    JobState.CANCELLED: [(JobState.CANCELLED, None)],
}


def _drive_to(queue, job_id: str, state: JobState, category: str | None = None) -> None:
    for step, step_category in _STATE_PATHS[state]:
        queue.transition(job_id, step, error_category=step_category)
    if state in {JobState.PARTIAL, JobState.RETRYABLE_FAILURE, *(
        JobState.NEEDS_LOGIN,
        JobState.NEEDS_CLIENT,
        JobState.NEEDS_FILE,
        JobState.UNAVAILABLE,
    )} and category is not None:
        # 已在路径里带默认类别；调用方显式覆盖时重建该行（直接 UPDATE 保持简单）
        harness_conn = queue._conn  # noqa: SLF001  # 测试便利：改写 last_error
        harness_conn.execute(
            "UPDATE jobs SET last_error=? WHERE job_id=?", (category, job_id)
        )
        harness_conn.commit()


_SEED_SEQ = {"n": 0}


def _seed_job_at(
    harness,
    make_web_identity,
    state: JobState,
    category: str | None = None,
    *,
    unique: bool = True,
):
    """直接驱动到目标状态。unique=True 时每个资源独立（带后缀）身份，
    避免同测试多资源互相 duplicate；unique=False 用原 ARTICLE_URL 身份
    （随后要用 web_executor 真跑管道的资源必须用它——抓取按 native_id）。"""
    identity = make_web_identity()
    if unique:
        _SEED_SEQ["n"] += 1
        suffix = f"-seed{_SEED_SEQ['n']}"
        identity = UrlIdentity(
            submitted_url=identity.submitted_url + suffix,
            resolved_page_url=None,
            identity=CanonicalIdentity(
                platform="web",
                native_id=identity.identity.native_id + suffix,
                part_id=None,
                extra={},
            ),
        )
    submit = harness.queue.submit(identity)
    assert not submit.duplicate
    if state is not JobState.QUEUED:
        _drive_to(harness.queue, submit.job_id, state, category)
    return submit


# ---------------------------------------------------------------------------
# R01-11 主链：503 → retry 第二次真实请求并恢复；幂等不破坏
# ---------------------------------------------------------------------------


class TestRetryAfterServerErrors:
    def test_retry_makes_second_real_request_and_recovers(self, harness, load_fixture):
        """首次 503 → retryable_failure/network_error；retry 动作产生第二次
        真实 mock 请求并恢复 completed（R01-11 目标行为）。"""
        first = harness.service.capture_url(ARTICLE_URL)
        assert first.state == JobState.RETRYABLE_FAILURE.value
        assert harness.transport.page_hits == [1]  # 只发过一次真实请求

        result = retry(
            harness.conn,
            harness.queue,
            first.resource_id,
            executor=harness.web_executor,
        )
        assert result.ok
        assert result.action_status is ActionStatus.ACCEPTED
        assert result.job_state == JobState.COMPLETED.value
        assert result.error_category is None
        assert "network_error" in result.next_action  # 自动类别注记
        assert harness.transport.page_hits == [1, 2]  # 第二次真实请求
        # capture 已登记（第二次请求成功后管道建 capture）
        row = harness.conn.execute(
            "SELECT COUNT(*) AS n FROM captures WHERE resource_id = ?",
            (first.resource_id,),
        ).fetchone()
        assert row["n"] == 1
        assert result.capture_id is not None

    def test_resubmission_still_duplicate_single_fetch(self, harness):
        """正常重复提交幂等不被破坏：仍只一次获取、duplicate 标记返回。"""
        harness.service.capture_url(ARTICLE_URL)
        again = harness.service.capture_url(ARTICLE_URL)
        assert again.duplicate is True
        assert again.state == JobState.RETRYABLE_FAILURE.value  # 活跃 job 状态如实
        assert harness.transport.page_hits == [1]  # 没有第二次请求（幂等）

    def test_retry_without_executor_only_enqueues(self, harness):
        """executor=None：只入队（queued），交给 runner/CLI 拉起。"""
        first = harness.service.capture_url(ARTICLE_URL)
        result = retry(harness.conn, harness.queue, first.resource_id)  # 无 executor
        assert result.action_status is ActionStatus.ACCEPTED
        assert result.job_state == JobState.QUEUED.value
        assert result.error_category == "network_error"
        job = harness.queue.get(result.job_id)
        assert job.state is JobState.QUEUED
        assert job.attempts == 1  # 失败时已 +1；入队不重复计数（一轮一配额）

    def test_retry_category_note_for_manual_categories(self, cfg, load_fixture, make_web_identity):
        """captcha 等类别允许显式重试，next_action 注明人工/代码修复。"""
        harness = ActionsHarness(cfg, PageTransport([(200, load_fixture("article.html"))]))
        try:
            submit = _seed_job_at(
                harness,
                make_web_identity,
                JobState.RETRYABLE_FAILURE,
                "captcha_detected",
                unique=False,
            )
            result = retry(
                harness.conn,
                harness.queue, submit.resource_id, executor=harness.web_executor
            )
            assert result.action_status is ActionStatus.ACCEPTED
            assert result.job_state == JobState.COMPLETED.value
            assert "人工" in result.next_action
        finally:
            harness.close()

    def test_rate_limited_is_auto_category(self, harness, make_web_identity):
        submit = _seed_job_at(
            harness, make_web_identity, JobState.RETRYABLE_FAILURE, "rate_limited"
        )
        result = retry(harness.conn, harness.queue, submit.resource_id)
        assert result.action_status is ActionStatus.ACCEPTED
        assert "自动重试类别" in result.next_action

    def test_retry_exhausted_rejected(self, harness, make_web_identity):
        """次数耗尽（存量行 attempts=max）→ rejected，不复活 job。"""
        submit = _seed_job_at(
            harness, make_web_identity, JobState.RETRYABLE_FAILURE, "network_error"
        )
        harness.conn.execute(
            "UPDATE jobs SET attempts = max_attempts WHERE job_id = ?", (submit.job_id,)
        )
        harness.conn.commit()
        result = retry(harness.conn, harness.queue, submit.resource_id)
        assert not result.ok
        assert result.action_status is ActionStatus.REJECTED
        assert "耗尽" in result.message
        assert result.job_state == JobState.RETRYABLE_FAILURE.value

    def test_retry_unknown_resource(self, harness):
        result = retry(harness.conn, harness.queue, "01NOPE000000000000000000A")
        assert result.action_status is ActionStatus.UNKNOWN_RESOURCE
        assert not result.ok

    def test_retry_conflict_while_running(self, harness, make_web_identity):
        for state in (JobState.QUEUED, JobState.PROBING, JobState.PROCESSING):
            submit = _seed_job_at(harness, make_web_identity, state)
            result = retry(harness.conn, harness.queue, submit.resource_id)
            assert result.action_status is ActionStatus.CONFLICT, state
            assert not result.ok
            assert result.job_state == state.value

    def test_retry_needs_states_rejected_with_manual_next(self, harness, make_web_identity):
        """登录/客户端/文件/不可得 → rejected + 人工下一步（不盲目重试）。"""
        cases = [
            (JobState.NEEDS_LOGIN, "auth_expired"),
            (JobState.NEEDS_CLIENT, "needs_client"),
            (JobState.NEEDS_FILE, "needs_file"),
            (JobState.UNAVAILABLE, "upstream_gone"),
            (JobState.UNAVAILABLE, "policy_refused"),
        ]
        for state, category in cases:
            submit = _seed_job_at(harness, make_web_identity, state, category)
            result = retry(harness.conn, harness.queue, submit.resource_id)
            assert result.action_status is ActionStatus.REJECTED, (state, category)
            assert result.error_category == category
            assert "refetch" in result.next_action or "导入" in result.next_action

    def test_retry_completed_partial_cancelled_awaiting_rejected(
        self, harness, make_web_identity
    ):
        submit = _seed_job_at(harness, make_web_identity, JobState.COMPLETED)
        assert retry(harness.conn, harness.queue, submit.resource_id).action_status is (
            ActionStatus.REJECTED
        )
        submit = _seed_job_at(harness, make_web_identity, JobState.PARTIAL, "decode_error")
        result = retry(harness.conn, harness.queue, submit.resource_id)
        assert result.action_status is ActionStatus.REJECTED
        submit = _seed_job_at(harness, make_web_identity, JobState.CANCELLED)
        assert retry(harness.conn, harness.queue, submit.resource_id).action_status is (
            ActionStatus.REJECTED
        )
        submit = _seed_job_at(
            harness,
            make_web_identity,
            JobState.PROBING,
        )
        harness.queue.transition(submit.job_id, JobState.METADATA_SAVED)
        harness.queue.transition(submit.job_id, JobState.AWAITING_DEEP_READ)
        result = retry(harness.conn, harness.queue, submit.resource_id)
        assert result.action_status is ActionStatus.REJECTED
        assert "授权" in result.next_action

    def test_retry_only_duplicate_rows_rejected(self, harness, make_web_identity):
        """资源只剩 duplicate 标记行（真实行被清）→ rejected 并指向 refetch。"""
        identity = make_web_identity()
        submit = harness.queue.submit(identity)  # 真实行
        harness.queue.submit(identity)  # duplicate 标记行
        harness.conn.execute("DELETE FROM jobs WHERE job_id = ?", (submit.job_id,))
        harness.conn.commit()
        result = retry(harness.conn, harness.queue, submit.resource_id)
        assert result.action_status is ActionStatus.REJECTED
        assert "duplicate" in result.message

    def test_permission_change_kept_on_retry(self, harness, make_web_identity):
        """权限变化：approve 后快照写进同一 job 行，retry 重跑沿用授权。"""
        submit = _seed_job_at(
            harness, make_web_identity, JobState.RETRYABLE_FAILURE, "network_error"
        )
        harness.service.approve(submit.resource_id, ["asr"])
        result = retry(
            harness.conn, harness.queue, submit.resource_id, executor=harness.web_executor
        )
        assert result.action_status is ActionStatus.ACCEPTED
        job = harness.queue.get(submit.job_id)
        assert json.loads(job.permissions)["asr"] is True  # 授权未被重试丢弃


# ---------------------------------------------------------------------------
# refetch
# ---------------------------------------------------------------------------


class TestRefetch:
    def test_new_capture_old_bytes_untouched(self, two_page_harness, load_fixture):
        """refetch 产生新 capture；旧 capture 原件哈希与库内登记逐字不变。"""
        html_a = load_fixture("article.html")
        html_b = html_a.replace("<title>", "<title>changed ", 1)
        harness = two_page_harness(html_a, html_b)
        try:
            first = harness.service.capture_url(ARTICLE_URL)
            assert first.state == JobState.COMPLETED.value
            old_capture = harness.conn.execute(
                "SELECT capture_id FROM captures WHERE resource_id = ?",
                (first.resource_id,),
            ).fetchone()["capture_id"]
            old_artifacts = harness.conn.execute(
                "SELECT path, sha256 FROM artifacts WHERE capture_id = ?",
                (old_capture,),
            ).fetchall()
            assert old_artifacts
            old_file_bytes = {
                row["path"]: (
                    harness.cfg.library_root / "objects" / first.resource_id / row["path"]
                ).read_bytes()
                for row in old_artifacts
            }

            result = refetch(
                harness.conn,
                harness.queue,
                first.resource_id,
                executor=harness.web_executor,
            )
            assert result.action_status is ActionStatus.ACCEPTED
            assert result.job_state == JobState.COMPLETED.value
            assert result.capture_id is not None and result.capture_id != old_capture

            # 两个 capture 并存；旧 capture 的登记与文件都不动
            count = harness.conn.execute(
                "SELECT COUNT(*) AS n FROM captures WHERE resource_id = ?",
                (first.resource_id,),
            ).fetchone()["n"]
            assert count == 2
            after = harness.conn.execute(
                "SELECT path, sha256 FROM artifacts WHERE capture_id = ?",
                (old_capture,),
            ).fetchall()
            assert [dict(r) for r in after] == [dict(r) for r in old_artifacts]
            for path, blob in old_file_bytes.items():
                current = (
                    harness.cfg.library_root / "objects" / first.resource_id / path
                ).read_bytes()
                assert current == blob
                assert hashlib.sha256(current).hexdigest() == dict(
                    (r["path"], r["sha256"]) for r in after
                )[path]
        finally:
            harness.close()

    def test_refetch_bypasses_duplicate_semantics(self, cfg, load_fixture):
        """已完成资源 refetch 仍发起新获取（绕过「重复提交即返回」）；
        新一轮抓取的失败也如实落 retryable_failure（不包装成成功）。"""
        good = load_fixture("article.html")
        transport = PageTransport([(200, good), (503, "down")])
        harness = ActionsHarness(cfg, transport)
        try:
            first = harness.service.capture_url(ARTICLE_URL)
            assert first.state == JobState.COMPLETED.value
            # 重复提交：幂等返回 duplicate，零新请求
            again = harness.service.capture_url(ARTICLE_URL)
            assert again.duplicate is True
            assert transport.page_hits == [1]
            # refetch：绕过幂等，真实第二次请求（本次 503 → 如实失败）
            result = refetch(
                harness.conn,
                harness.queue,
                first.resource_id,
                executor=harness.web_executor,
            )
            assert result.action_status is ActionStatus.ACCEPTED
            assert result.job_state == JobState.RETRYABLE_FAILURE.value
            assert result.error_category == "network_error"
            assert transport.page_hits == [1, 2]
        finally:
            harness.close()

    def test_refetch_does_not_inherit_capture_scoped_permissions(
        self, two_page_harness, load_fixture
    ):
        html = load_fixture("article.html")
        harness = two_page_harness(html, html)
        try:
            first = harness.service.capture_url(ARTICLE_URL)
            harness.service.approve(first.resource_id, ["asr", "vision"])
            result = refetch(
                harness.conn,
                harness.queue,
                first.resource_id,
                executor=harness.web_executor,
            )
            assert result.action_status is ActionStatus.ACCEPTED
            job = harness.queue.get(result.job_id)
            snapshot = json.loads(job.permissions)
            assert snapshot["asr"] is False and snapshot["vision"] is False
            assert result.job_id != first.job_id  # 新 job（旧 job 不动）
        finally:
            harness.close()

    def test_refetch_conflict_while_running(self, harness, make_web_identity):
        submit = _seed_job_at(harness, make_web_identity, JobState.PROBING)
        result = refetch(harness.conn, harness.queue, submit.resource_id)
        assert result.action_status is ActionStatus.CONFLICT
        # 不重复入队：jobs 行数不变
        n = harness.conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE resource_id = ?", (submit.resource_id,)
        ).fetchone()["n"]
        assert n == 1

    def test_refetch_unknown_resource(self, harness):
        result = refetch(harness.conn, harness.queue, "01NOPE000000000000000000A")
        assert result.action_status is ActionStatus.UNKNOWN_RESOURCE

    def test_refetch_without_executor_enqueues_then_conflicts(self, harness):
        """运行中重复点击：第一次受理入队，第二次 conflict（R01-11 场景）。"""
        first = harness.service.capture_url(ARTICLE_URL)
        accepted = refetch(harness.conn, harness.queue, first.resource_id)
        assert accepted.action_status is ActionStatus.ACCEPTED
        assert accepted.job_state == JobState.QUEUED.value
        second = refetch(harness.conn, harness.queue, first.resource_id)
        assert second.action_status is ActionStatus.CONFLICT
        assert second.job_state == JobState.QUEUED.value


# ---------------------------------------------------------------------------
# 重启：以 jobs 表为准（无进程内队列/状态）
# ---------------------------------------------------------------------------


class TestRestartUsesJobsTable:
    def test_queued_job_survives_restart_and_completes(self, cfg, load_fixture):
        """入队后「重启」（关连接重开）：queued 行仍在库中，新进程的执行器
        直接拉起即完成——不引入进程内队列，永不因内存态丢失卡死。"""
        good = load_fixture("article.html")
        transport = PageTransport([(503, "down"), (200, good)])
        harness = ActionsHarness(cfg, transport)
        first = harness.service.capture_url(ARTICLE_URL)
        assert first.state == JobState.RETRYABLE_FAILURE.value
        result = retry(harness.conn, harness.queue, first.resource_id)  # 只入队
        assert result.job_state == JobState.QUEUED.value
        queued_job_id = result.job_id
        harness.close()  # 「进程重启」：连接关闭，进程内状态全丢

        # 新进程：新连接 + recover()（启动语义）+ 以 jobs 表为准拉起 queued
        conn2 = catalog_connect(cfg.catalog_path)
        try:
            service2 = ClipService(cfg, transport=transport)
            queue2 = JobQueue(conn2, service2.engine)
            recovered = queue2.recover()
            assert all(r.job_id != queued_job_id for r in recovered)  # queued 原样保留
            job = queue2.get(queued_job_id)
            assert job is not None and job.state is JobState.QUEUED  # 库里还在

            def executor(c, q, job_id, resource_id):
                return capture_web_page(
                    c,
                    q,
                    job_id,
                    library_root=cfg.library_root,
                    policy=service2.policy,
                    transport=transport,
                    submitted_url=ARTICLE_URL,
                )

            outcome = executor(conn2, queue2, queued_job_id, first.resource_id)
            assert outcome.state is JobState.COMPLETED  # 恢复完成，不卡死
            assert transport.page_hits == [1, 2]
            # 重启后动作层照常工作（例如再 retry → rejected：已完成）
            post = retry(conn2, queue2, first.resource_id)
            assert post.action_status is ActionStatus.REJECTED
        finally:
            conn2.close()


# ---------------------------------------------------------------------------
# 信封与常量
# ---------------------------------------------------------------------------


class TestEnvelope:
    def test_to_json_contract_shape(self, harness):
        result = retry(harness.conn, harness.queue, "01NOPE000000000000000000A")
        payload = result.to_json()
        assert set(payload) == {"ok", "action_status", "next_action", "message"}
        assert payload["action_status"] == "unknown_resource"
        assert payload["ok"] is False

    def test_ok_semantics(self, harness, make_web_identity):
        submit = _seed_job_at(
            harness, make_web_identity, JobState.RETRYABLE_FAILURE, "network_error"
        )
        accepted = retry(harness.conn, harness.queue, submit.resource_id)
        assert accepted.ok and accepted.action_status is ActionStatus.ACCEPTED
        conflict_state = _seed_job_at(harness, make_web_identity, JobState.QUEUED)
        conflict = retry(harness.conn, harness.queue, conflict_state.resource_id)
        assert not conflict.ok and conflict.action_status is ActionStatus.CONFLICT

    def test_auto_regenerate_budget_default_and_override(self):
        from types import SimpleNamespace

        from siftark.service.actions import AUTO_REGENERATE_BUDGET

        assert AUTO_REGENERATE_BUDGET == 0
        assert auto_regenerate_budget(None) == 0
        assert auto_regenerate_budget(SimpleNamespace()) == 0
        assert auto_regenerate_budget(SimpleNamespace(auto_regenerate_budget=2)) == 2
        assert auto_regenerate_budget(SimpleNamespace(auto_regenerate_budget=-1)) == 0
        assert auto_regenerate_budget(SimpleNamespace(auto_regenerate_budget="x")) == 0
