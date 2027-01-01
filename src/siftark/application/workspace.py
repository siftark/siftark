"""One set of execution, lease and shutdown rules for both desktop front ends."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta

from siftark.agent.integration import AgentManager
from siftark.application.experience import CAPTURE_CONNECT_SECONDS
from siftark.application.runner import JobRunner, recover_stale_jobs
from siftark.application.stage_loop import DesktopStages
from siftark.jobs import JobQueue
from siftark.jobs.asr_worker import DesktopAsrLoop
from siftark.policy import PolicyEngine
from siftark.service import ClipService

log = logging.getLogger(__name__)


class Workspace:
    def __init__(self, service: ClipService, *, agent_model=None, sample: bool = False) -> None:
        self.service = service
        self.sample = sample
        self.reading_index = service.reading_index()
        self.intake_lock = threading.Lock()
        self.runner = JobRunner()
        self.stages = DesktopStages(service, self.runner)
        self.asr_loop = DesktopAsrLoop(
            service,
            on_done=lambda _rid: self.stages.kick(),
            is_paused=self.runner.paused,
        )
        self.agent = AgentManager(service, self.runner, model=agent_model)
        self.runner.set_after_task(self.stages.kick)
        # Test clients and embedded callers can dispatch before ASGI startup.
        self.runner.start()

    def start(self) -> None:
        if self.sample:
            return
        self.runner.start()
        try:
            self.stages.start()
        except Exception:
            log.exception("startup stage scan failed")
        try:
            self.asr_loop.start()
        except Exception:
            log.exception("startup asr loop failed")
        with self.service.catalog_connection() as conn:
            count = recover_stale_jobs(conn, JobQueue(conn, PolicyEngine(self.service.policy)))
            conn.commit()
        if count:
            log.info("恢复扫描降级 %d 条遗留 processing job", count)

    def request_translation(self, capture: str, *, force_retranslate: bool = False) -> dict:
        """Queue one authorized translation. Reading an article never starts a request."""
        from siftark.application.experience import ai_wait_reason
        from siftark.service.translation import request

        if self.sample or ai_wait_reason(self.service):
            return {
                "ok": False,
                "message": "请先配置 AI 模型；若使用云端服务，请同时允许云端处理。",
                "href": "/settings",
            }
        with self.service.catalog_connection() as db:
            result = request(
                db,
                self.service.cfg.library_root,
                capture,
                force_retranslate=force_retranslate,
            )
        if result.get("queued"):
            self.stages.start()
            self.stages.kick()
        return result

    def prepare_refetch(self, rid: str) -> bool:
        """Keep active and owned work intact, even if a previous window disappeared."""
        if self.runner.has_resource(rid):
            return False
        # Explicit recovery of an abandoned queue record; live/claimed or
        # just-registered work is never cancelled. Keep its complete history.
        cutoff = (datetime.now(UTC) - timedelta(seconds=CAPTURE_CONNECT_SECONDS)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        with self.service.catalog_connection() as conn:
            conn.execute(
                "UPDATE jobs SET state='cancelled', "
                "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE job_id=(SELECT job_id FROM jobs WHERE resource_id=? AND kind='capture' "
                "AND NOT (state='completed' AND last_error IS 'duplicate') "
                "ORDER BY created_at DESC, job_id DESC LIMIT 1) "
                "AND state='queued' AND owner IS NULL AND updated_at<? "
                "AND NOT EXISTS (SELECT 1 FROM catalog_meta m "
                "WHERE m.key = 'bg_capture_job:' || jobs.job_id)",
                (rid, cutoff),
            )
            conn.commit()
        return True

    def close(self) -> None:
        self.reading_index.close()
        self.service.close_search_connections()
        self.asr_loop.stop()
        self.stages.stop()
        self.agent.shutdown()
        # Wake blocked inference before joining the runner. Otherwise a cold load
        # can outlast the join timeout and leave an owned index until lease expiry.
        close = getattr(self.service.embedder, "close", None)
        try:
            if callable(close):
                close()
        finally:
            self.runner.stop()
