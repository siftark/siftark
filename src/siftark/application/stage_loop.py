"""Desktop stage pump: durable claims, coalesced wakeups, runner backup guard."""

from __future__ import annotations

import logging
import threading
from typing import Any

from siftark.application.experience import ai_wait_reason
from siftark.jobs.worker import StageWorker

log = logging.getLogger(__name__)


class DesktopStages:
    def __init__(self, service: Any, runner: Any) -> None:
        self.service, self.runner = service, runner
        self.worker = StageWorker(service, on_event=self._event)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._pending = False
        self._rescan = False
        self._poll_interval = 30.0
        self._thread: threading.Thread | None = None

    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def start(self) -> None:
        with self._lock:
            if self.running():
                return
            self._stop.clear()
            self.worker = StageWorker(self.service, on_event=self._event)
            self._thread = threading.Thread(
                target=self._loop, name="clip-desktop-stages", daemon=True
            )
            self._thread.start()
        self.kick()

    def kick(self) -> None:
        with self._lock:
            if self._pending:
                self._rescan = True
            else:
                self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.worker.stop()
        if self._thread:
            self._thread.join(2)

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
            # pause_and_drain covers these writes, including long summaries.
            self.runner.submit(self._scan, event={"type": "stage_scan"})

    def _scan(self) -> None:
        events = []
        try:
            from siftark.search.embedder_factory import lazy_embedder

            self.worker.kinds = (
                ("index",) if ai_wait_reason(self.service) else ("summarize", "translate", "index")
            )
            with self.service.catalog_connection() as conn:
                has_index = conn.execute(
                    "SELECT 1 FROM jobs WHERE kind='index' AND state='queued' LIMIT 1"
                ).fetchone()
            if has_index:
                self.worker.embedder = self.service.embedder or lazy_embedder()
            events = self.worker.run_once(limit=8)
        except Exception as exc:  # no values/content in diagnostics
            log.warning("desktop stage scan failed (%s)", type(exc).__name__)
        finally:
            with self._lock:
                self._pending = False
                self._poll_interval = 3.0 if len(events) >= 8 else 30.0
                if len(events) >= 8:
                    # The loop may already be waiting with the old idle timeout.
                    # Continue a full batch immediately, rather than leaving
                    # ready work behind that outstanding 30-second wait.
                    self._wake.set()
                if self._rescan:
                    self._rescan = False
                    self._wake.set()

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
