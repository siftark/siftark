"""Concurrency tests for decoupled fast index lane and slow AI lane."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from siftark.application.runner import JobRunner
from siftark.application.stage_loop import DesktopStages
from siftark.jobs.worker import WorkerEvent
from siftark.policy import Policy
from siftark.policy.default import DEFAULT_POLICY_DICT


class _FakeConn:
    def __init__(self, has_index: bool = True) -> None:
        self._has_index = has_index

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params=()):
        row = (1,) if (self._has_index and "kind='index'" in sql) else None
        return SimpleNamespace(fetchone=lambda: row)


class _FakeService:
    def __init__(self, *, has_index: bool = True) -> None:
        self.policy = Policy.from_dict(DEFAULT_POLICY_DICT)
        self.embedder = object()
        self._has_index = has_index

    def catalog_connection(self):
        return _FakeConn(self._has_index)


class _StubWorker:
    def __init__(self, fn) -> None:
        self._fn = fn
        self.kinds: tuple[str, ...] = ()
        self.embedder = None
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run_once(self, *, limit: int = 8):
        return self._fn(limit)


def test_runner_fast_index_lane_not_blocked_by_slow_lane():
    runner = JobRunner()
    runner.start()
    slow_started = threading.Event()
    release_slow = threading.Event()
    index_done = threading.Event()
    slow_done = threading.Event()
    try:
        def slow_task():
            slow_started.set()
            release_slow.wait(5.0)
            slow_done.set()
            return {"lane": "slow"}

        def index_task():
            index_done.set()
            return {"lane": "index"}

        runner.submit(slow_task, event={"type": "summary"})
        assert slow_started.wait(2.0)

        runner.submit_index(index_task, event={"type": "stage_scan"})
        assert index_done.wait(1.0), "index lane was HOL-blocked by slow lane"
        assert not slow_done.is_set()

        # pause_and_drain must wait for active slow task before returning True.
        assert runner.pause_and_drain(0.05) is False
        release_slow.set()
        assert runner.pause_and_drain(2.0) is True
        assert slow_done.is_set()
    finally:
        release_slow.set()
        runner.resume()
        runner.stop(timeout=2.0)


def test_runner_pause_and_drain_waits_for_fast_index_lane():
    runner = JobRunner()
    runner.start()
    index_started = threading.Event()
    release_index = threading.Event()
    index_done = threading.Event()
    try:
        def blocking_index():
            index_started.set()
            release_index.wait(5.0)
            index_done.set()
            return None

        runner.submit_index(blocking_index, event={"type": "stage_scan"})
        assert index_started.wait(2.0)

        assert runner.pause_and_drain(0.05) is False
        release_index.set()
        assert runner.pause_and_drain(2.0) is True
        assert index_done.is_set()
    finally:
        release_index.set()
        runner.resume()
        runner.stop(timeout=2.0)


def test_desktop_stages_runs_index_while_summarize_is_blocked(monkeypatch):
    monkeypatch.setattr("siftark.application.stage_loop.ai_wait_reason", lambda _svc: None)
    runner = JobRunner()
    runner.start()
    service = _FakeService(has_index=True)
    stages = DesktopStages(service, runner)
    assert stages._index_poll_interval == 2.0
    assert stages._poll_interval == 30.0

    ai_started = threading.Event()
    release_ai = threading.Event()
    index_finished = threading.Event()

    def slow_ai(_limit: int):
        ai_started.set()
        release_ai.wait(5.0)
        return [WorkerEvent("j1", "summarize", "c1", "completed")]

    def fast_index(_limit: int):
        index_finished.set()
        return [WorkerEvent("j2", "index", "c1", "completed")]

    stages.worker = _StubWorker(slow_ai)
    stages.index_worker = _StubWorker(fast_index)

    try:
        runner.submit(stages._scan, event={"type": "stage_scan"})
        assert ai_started.wait(2.0)

        # Index scan runs on the fast lane even while AI lane is blocked.
        runner.submit_index(stages._scan_index, event={"type": "stage_scan"})
        assert index_finished.wait(1.5), "DesktopStages index scan blocked by slow summarize"

        assert runner.pause_and_drain(0.05) is False
        release_ai.set()
        assert runner.pause_and_drain(2.0) is True
        # Give finally blocks a moment to clear pending flags cleanly.
        deadline = time.monotonic() + 1.0
        while (stages._pending or stages._index_pending) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not stages._pending and not stages._index_pending
    finally:
        release_ai.set()
        runner.resume()
        runner.stop(timeout=2.0)


def test_desktop_stages_recovers_acquisitions_when_ai_unconfigured_and_no_index(monkeypatch):
    import siftark.agent.acquisition as acq_mod

    recovered_calls: list[object] = []
    monkeypatch.setattr(
        "siftark.application.stage_loop.ai_wait_reason", lambda _svc: "unconfigured"
    )
    monkeypatch.setattr(
        acq_mod,
        "recover_acquisition_checks",
        lambda svc, conn: recovered_calls.append((svc, conn)) or 1,
    )

    runner = JobRunner()
    service = _FakeService(has_index=False)
    stages = DesktopStages(service, runner)
    ai_ran = []
    stages.worker = _StubWorker(lambda _limit: ai_ran.append(True) or [])
    stages.index_worker = _StubWorker(lambda _limit: ai_ran.append(True) or [])

    stages._scan()
    stages._scan_index()
    assert len(recovered_calls) == 1
    assert ai_ran == []


def test_runner_pause_and_drain_waits_for_capture_lane():
    runner = JobRunner()
    runner.start()
    cap_started = threading.Event()
    release_cap = threading.Event()
    cap_done = threading.Event()
    index_done = threading.Event()
    try:
        def blocking_capture():
            cap_started.set()
            release_cap.wait(5.0)
            cap_done.set()
            return {"lane": "capture"}

        runner.submit_capture(blocking_capture, event={"type": "stage_scan"})
        assert cap_started.wait(2.0)

        # Index lane must remain unblocked while capture lane runs.
        runner.submit_index(lambda: (index_done.set(), None)[1], event={"type": "stage_scan"})
        assert index_done.wait(1.0)

        assert runner.pause_and_drain(0.05) is False
        release_cap.set()
        assert runner.pause_and_drain(2.0) is True
        assert cap_done.is_set()
    finally:
        release_cap.set()
        runner.resume()
        runner.stop(timeout=2.0)
