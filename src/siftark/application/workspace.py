"""One set of execution, lease and shutdown rules for both desktop front ends."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from siftark.agent.integration import AgentManager
from siftark.application.experience import CAPTURE_CONNECT_SECONDS
from siftark.application.runner import JobRunner, recover_stale_jobs
from siftark.application.stage_loop import DesktopStages
from siftark.i18n import UiLocale, current_locale, tr
from siftark.jobs import JobQueue
from siftark.jobs.asr_worker import DesktopAsrLoop
from siftark.policy import PolicyEngine
from siftark.service import ClipService
from siftark.service.user_config import load_user_config

log = logging.getLogger(__name__)


class Workspace:
    def __init__(self, service: ClipService, *, agent_model=None, sample: bool = False) -> None:
        self.service = service
        self.sample = sample
        self.locale: UiLocale = load_user_config().ui_language
        self.reading_index = service.reading_index()
        self.intake_lock = threading.Lock()
        self._close_hooks_lock = threading.Lock()
        self._close_hooks: list[Callable[[], None]] = []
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

    def register_close_hook(self, hook: Callable[[], None]) -> None:
        with self._close_hooks_lock:
            if hook not in self._close_hooks:
                self._close_hooks.append(hook)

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
                "message": tr(
                    "请先配置 AI 模型；若使用云端服务，请同时允许云端处理。",
                    "Configure an AI model first; if using a cloud service, also allow cloud "
                    "processing.",
                ),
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
        if current_locale() == "en-US" and isinstance(result, dict):
            result = dict(result)
            msg = str(result.get("message") or "")
            if result.get("ok"):
                if result.get("queued"):
                    result["message"] = (
                        "Full-text translation queued. You can keep reading the original."
                    )
                elif "已有" in msg or "ready" in msg.lower():
                    result["message"] = "Translation is already ready."
                elif "正在翻译" in msg:
                    result["message"] = "Translation is in progress and will update automatically."
                elif "不需要" in msg or "无需" in msg:
                    result["message"] = "This article does not require translation."
                else:
                    result["message"] = "Translation request accepted."
            else:
                if "过长" in msg or "too long" in msg.lower():
                    result["message"] = "This article is too long for automatic translation."
                elif "不存在" in msg or "不可用" in msg:
                    result["message"] = "This snapshot is unavailable for translation."
                elif "正文" in msg:
                    result["message"] = "No readable text is available to translate."
                else:
                    result["message"] = "Could not queue translation for this item."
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
        with self._close_hooks_lock:
            hooks = list(self._close_hooks)
            self._close_hooks.clear()
        for hook in hooks:
            with suppress(Exception):
                hook()
        self.reading_index.close()
        self.stages.close_ro()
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
