"""Desktop stage pump: durable claims, decoupled index, capture & slow AI lanes."""

from __future__ import annotations

import logging
import os
import socket
import threading
import uuid
from typing import Any

from siftark.application.experience import ai_wait_reason
from siftark.jobs.worker import WAITING_OUTCOMES, StageWorker

log = logging.getLogger(__name__)

_AI_KINDS: tuple[str, ...] = ("summarize", "translate")
_INDEX_KINDS: tuple[str, ...] = ("index",)
_AI_IDLE_POLL_S = 30.0
_AI_BUSY_POLL_S = 3.0
_INDEX_IDLE_POLL_S = 2.0
_CAPTURE_IDLE_POLL_S = 1.5


class DesktopStages:
    def __init__(self, service: Any, runner: Any) -> None:
        self.service, self.runner = service, runner
        self.worker = StageWorker(service, kinds=_AI_KINDS, on_event=self._event)
        self.index_worker = StageWorker(service, kinds=_INDEX_KINDS, on_event=self._event)
        self._wake = threading.Event()
        self._index_wake = threading.Event()
        self._capture_wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._pending = False
        self._rescan = False
        self._poll_interval = _AI_IDLE_POLL_S
        self._index_pending = False
        self._index_rescan = False
        self._index_poll_interval = _INDEX_IDLE_POLL_S
        self._capture_pending = False
        self._capture_rescan = False
        self._capture_owner = f"{socket.gethostname()}:{os.getpid()}:cap:{uuid.uuid4().hex[:8]}"
        self._thread: threading.Thread | None = None
        self._index_thread: threading.Thread | None = None
        self._capture_thread: threading.Thread | None = None

    def running(self) -> bool:
        alive = bool(
            (self._thread and self._thread.is_alive())
            or (self._index_thread and self._index_thread.is_alive())
            or (self._capture_thread and self._capture_thread.is_alive())
        )
        return bool(alive and not self._stop.is_set())

    def start(self) -> None:
        with self._lock:
            if self.running():
                return
            self._stop.clear()
            self.worker = StageWorker(self.service, kinds=_AI_KINDS, on_event=self._event)
            self.index_worker = StageWorker(self.service, kinds=_INDEX_KINDS, on_event=self._event)
            self._thread = threading.Thread(
                target=self._loop, name="clip-desktop-stages", daemon=True
            )
            self._index_thread = threading.Thread(
                target=self._index_loop, name="clip-desktop-stages-index", daemon=True
            )
            self._capture_thread = threading.Thread(
                target=self._capture_loop, name="clip-desktop-stages-capture", daemon=True
            )
            self._thread.start()
            self._index_thread.start()
            self._capture_thread.start()
        self.kick()

    def kick(self) -> None:
        with self._lock:
            if self._pending:
                self._rescan = True
            else:
                self._wake.set()
            if self._index_pending:
                self._index_rescan = True
            else:
                self._index_wake.set()
            if self._capture_pending:
                self._capture_rescan = True
            else:
                self._capture_wake.set()

    def kick_index(self) -> None:
        """Wake only the fast local index lane."""
        with self._lock:
            if self._index_pending:
                self._index_rescan = True
            else:
                self._index_wake.set()

    def kick_capture(self) -> None:
        """Wake only the concurrency-1 background video capture lane."""
        with self._lock:
            if self._capture_pending:
                self._capture_rescan = True
            else:
                self._capture_wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._index_wake.set()
        self._capture_wake.set()
        self.worker.stop()
        self.index_worker.stop()
        if self._thread:
            self._thread.join(2)
        if self._index_thread:
            self._index_thread.join(2)
        if self._capture_thread:
            self._capture_thread.join(2)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self._poll_interval)
            if self._stop.is_set():
                break
            with self._lock:
                if self._pending:
                    pending = True
                    self._wake.clear()
                else:
                    pending = False
                    self._wake.clear()
                    self._pending = True
            if pending:
                continue
            # All asset writes run inside JobRunner's active-task accounting.
            # pause_and_drain covers AI, index, and capture lanes.
            self.runner.submit(self._scan, event={"type": "stage_scan"})

    def _index_loop(self) -> None:
        while not self._stop.is_set():
            self._index_wake.wait(self._index_poll_interval)
            if self._stop.is_set():
                break
            with self._lock:
                if self._index_pending:
                    pending = True
                    self._index_wake.clear()
                else:
                    pending = False
                    self._index_wake.clear()
                    self._index_pending = True
            if pending:
                continue
            self.runner.submit_index(self._scan_index, event={"type": "stage_scan"})

    def _capture_loop(self) -> None:
        while not self._stop.is_set():
            self._capture_wake.wait(_CAPTURE_IDLE_POLL_S)
            if self._stop.is_set():
                break
            with self._lock:
                if self._capture_pending:
                    pending = True
                    self._capture_wake.clear()
                else:
                    pending = False
                    self._capture_wake.clear()
                    self._capture_pending = True
            if pending:
                continue
            submit_cap = getattr(self.runner, "submit_capture", self.runner.submit)
            submit_cap(self._scan_capture, event={"type": "stage_scan"})

    def _scan_capture(self) -> None:
        ran = None
        try:
            from siftark.service.video_intake import list_bg_capture_job_ids, run_bg_capture_job

            with self.service.catalog_connection() as conn:
                ids = list_bg_capture_job_ids(conn, limit=1)
            if not ids:
                return
            ran = run_bg_capture_job(self.service, owner=self._capture_owner)
            if ran is not None:
                self.runner.broadcast(
                    {
                        "type": "stage",
                        "resource_id": ran.get("resource_id"),
                        "kind": "capture",
                        "outcome": ran.get("state"),
                    }
                )
                if ran.get("state") == "completed":
                    self.kick()
        except Exception as exc:  # no values/content in diagnostics
            log.warning("desktop capture stage scan failed (%s)", type(exc).__name__)
        finally:
            with self._lock:
                self._capture_pending = False
                if ran is not None or self._capture_rescan:
                    self._capture_rescan = False
                    self._capture_wake.set()

    def _recover_pending_acquisitions(self) -> None:
        from siftark.agent.acquisition import recover_acquisition_checks

        with self.service.catalog_connection() as conn:
            recover_acquisition_checks(self.service, conn)

    def _scan(self) -> None:
        events = []
        try:
            try:
                self._recover_pending_acquisitions()
            except Exception as exc:  # no values/content in diagnostics
                log.warning("acquisition recovery check failed (%s)", type(exc).__name__)
            if ai_wait_reason(self.service):
                return
            self.worker.kinds = _AI_KINDS
            events = self.worker.run_once(limit=8)
        except Exception as exc:  # no values/content in diagnostics
            log.warning("desktop AI stage scan failed (%s)", type(exc).__name__)
        finally:
            progressed = len(events) >= 8 and any(e.outcome not in WAITING_OUTCOMES for e in events)
            with self._lock:
                self._pending = False
                self._poll_interval = _AI_BUSY_POLL_S if progressed else _AI_IDLE_POLL_S
                if progressed:
                    # The loop may already be waiting with the old idle timeout.
                    # Continue a full batch immediately, rather than leaving
                    # ready work behind that outstanding 30-second wait.
                    self._wake.set()
                if self._rescan:
                    self._rescan = False
                    self._wake.set()

    def _scan_index(self) -> None:
        events = []
        try:
            from siftark.search.embedder_factory import lazy_embedder

            with self.service.catalog_connection() as conn:
                has_work = conn.execute(
                    "SELECT 1 FROM jobs WHERE kind='index' AND "
                    "(state='queued' OR (owner IS NOT NULL AND state IN "
                    "('probing', 'metadata_saved', 'processing'))) LIMIT 1"
                ).fetchone()
            if not has_work:
                return
            self.index_worker.kinds = _INDEX_KINDS
            self.index_worker.embedder = self.service.embedder or lazy_embedder()
            events = self.index_worker.run_once(limit=8)
        except Exception as exc:  # no values/content in diagnostics
            log.warning("desktop index stage scan failed (%s)", type(exc).__name__)
        finally:
            progressed = len(events) >= 8 and any(e.outcome not in WAITING_OUTCOMES for e in events)
            with self._lock:
                self._index_pending = False
                self._index_poll_interval = _INDEX_IDLE_POLL_S
                if progressed:
                    self._index_wake.set()
                if self._index_rescan:
                    self._index_rescan = False
                    self._index_wake.set()

    def _event(self, event: Any) -> None:
        with self.service.catalog_connection() as conn:
            row = conn.execute(
                "SELECT resource_id FROM jobs WHERE job_id=?", (event.job_id,)
            ).fetchone()
        self.runner.broadcast(
            {
                "type": "stage",
                "resource_id": row[0] if row else None,
                "kind": event.kind,
                "outcome": event.outcome,
            }
        )
