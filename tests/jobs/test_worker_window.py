"""R03-T13 执行器 × 备份窗（WriteCoordinator）测试：全离线。

验收 V21 备份窗三断言：

- 窗内不认领新任务（claim 在会话守卫入口等待，窗结束自动续跑）；
- 窗开启方有界等在飞会话退出（在跑任务落库一致性），超时如实
  ``BackupWindowTimeout``（窗已复位、调用方不得快照——backup.py 语义，
  此处以服务层原语直接验证）；
- 窗结束后被拦下的工作完整继续（状态落库正确，无丢任务）。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from siftark.jobs.worker import StageWorker, WorkerEvent
from siftark.policy import NetworkGuard, Policy
from siftark.search.embeddings import FakeEmbeddingProvider
from siftark.service import ClipService, LibraryConfig
from siftark.service.backup import BackupWindowTimeout

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"
FIXTURES_DIR = Path(__file__).parent.parent / "adapters" / "fixtures"
_PUBLIC_ADDR = ["93.184.216.34"]


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch):
    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)

    monkeypatch.setattr("siftark.adapters.web.pipeline.NetworkGuard", _factory)
    monkeypatch.setattr("siftark.service.orchestrator.NetworkGuard", _factory)


@pytest.fixture
def cfg(tmp_path: Path) -> LibraryConfig:
    return LibraryConfig(library_root=tmp_path / "libroot")


@pytest.fixture
def make_transport() -> Callable[[], httpx.MockTransport]:
    def _make() -> httpx.MockTransport:
        html = (FIXTURES_DIR / "article.html").read_text(encoding="utf-8")

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == ARTICLE_URL:
                return httpx.Response(
                    200,
                    text=html,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                )
            return httpx.Response(404, text="not found")

        return httpx.MockTransport(handler)

    return _make


def _seed(svc: ClipService) -> None:
    svc.capture_url(ARTICLE_URL)  # 正文可得 → summarize/index 阶段 job 入队


def _stub_summary(
    svc: ClipService, *, hold_session: float = 0.0, entered: threading.Event | None = None
) -> None:
    """regenerate 打桩：hold_session>0 时执行期间持有受守卫的 catalog 会话
    （模拟真实管道的在飞写会话）；entered 在**进入会话后**置位（时序锚点，
    供 drain 语义确定性验证）。"""
    from siftark.service.actions import ActionResult, ActionStatus

    def _run(capture_id, *, fresh=False, auto=False):
        if hold_session > 0:
            with svc.catalog_connection():
                if entered is not None:
                    entered.set()
                time.sleep(hold_session)
        return ActionResult(
            ok=True,
            action_status=ActionStatus.ACCEPTED,
            next_action="",
            message="stub",
            capture_id=capture_id,
        )

    svc.regenerate_summary = _run


def _job_row(cfg: LibraryConfig, kind: str) -> sqlite3.Row:
    conn = sqlite3.connect(cfg.catalog_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT job_id, state, owner FROM jobs WHERE kind=?"
            " ORDER BY created_at DESC LIMIT 1",
            (kind,),
        ).fetchone()
    finally:
        conn.close()


class TestBackupWindow:
    def test_window_blocks_new_claims_until_closed(self, cfg, make_transport):
        """窗内：worker 不认领新任务（owner 仍空、零事件）；窗关：续跑收口。"""
        svc = ClipService(cfg, transport=make_transport())
        _seed(svc)
        _stub_summary(svc)
        svc.begin_backup_window()  # 无在飞会话：立即开启成功
        worker = StageWorker(
            svc, embedder=FakeEmbeddingProvider(dim=1024), owner="w-win", lease_seconds=60
        )
        events: list[WorkerEvent] = []
        done = threading.Event()

        def run() -> None:
            events.extend(worker.run_once())
            done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            time.sleep(0.3)  # 窗开着：claim 应阻塞在会话守卫，不认领
            assert not done.is_set()
            assert events == []
            row = _job_row(cfg, "summarize")
            assert row["owner"] is None  # 未被认领（窗内不新增写入）
        finally:
            svc.end_backup_window()
            thread.join(timeout=5.0)
        assert done.wait(timeout=1.0)
        assert {e.kind: e.outcome for e in events}["summarize"] == "completed"
        assert _job_row(cfg, "summarize")["state"] == "completed"  # 窗后完整续跑

    def test_window_drain_waits_then_times_out_honestly(self, cfg, make_transport):
        """在飞会话：窗开启方有界等待；超时如实 BackupWindowTimeout（窗复位）。"""
        svc = ClipService(cfg, transport=make_transport())
        _seed(svc)
        entered = threading.Event()
        _stub_summary(svc, hold_session=0.6, entered=entered)
        worker = StageWorker(
            svc, embedder=FakeEmbeddingProvider(dim=1024), owner="w-slow", lease_seconds=60
        )
        events: list[WorkerEvent] = []
        done = threading.Event()

        def run() -> None:
            events.extend(worker.run_once())
            done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            assert entered.wait(timeout=3.0), "worker 未进入在飞会话（时序异常）"
            with pytest.raises(BackupWindowTimeout):
                svc.begin_backup_window(drain_timeout=0.15)  # 有界等待+如实超时
            # 窗已复位（超时回滚）：worker 的落库写不被永久卡死
            assert done.wait(timeout=5.0)
        finally:
            thread.join(timeout=5.0)
        assert {e.kind: e.outcome for e in events}["summarize"] == "completed"
        # 窗复位后可再次正常开启（语义未被超时破坏）
        svc.begin_backup_window()
        svc.end_backup_window()

    def test_drain_succeeds_after_inflight_exits(self, cfg, make_transport):
        """在飞会话退出后：窗开启方等到一致性（不超时），窗内静止可快照。"""
        svc = ClipService(cfg, transport=make_transport())
        _seed(svc)
        entered = threading.Event()
        _stub_summary(svc, hold_session=0.3, entered=entered)
        worker = StageWorker(
            svc, embedder=FakeEmbeddingProvider(dim=1024), owner="w-drain", lease_seconds=60
        )
        done = threading.Event()

        def run() -> None:
            worker.run_once()
            done.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            assert entered.wait(timeout=3.0), "worker 未进入在飞会话（时序异常）"
            svc.begin_backup_window(drain_timeout=5.0)  # 等待在飞退出（hold 结束）
            try:
                # 窗内静止：任务行不再变化（落库写在守卫处等待）
                row = _job_row(cfg, "summarize")
                time.sleep(0.1)
                assert dict(_job_row(cfg, "summarize")) == dict(row)
            finally:
                svc.end_backup_window()
            assert done.wait(timeout=5.0)
        finally:
            thread.join(timeout=5.0)
        assert _job_row(cfg, "summarize")["state"] == "completed"
