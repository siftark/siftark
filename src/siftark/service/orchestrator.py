"""Public library facade. Coordinate local sessions and dispatch to domain operations."""

from __future__ import annotations

import inspect
import json
import logging
import os
import socket
import sqlite3
import tempfile
import threading
import urllib.parse
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from siftark.adapters.capture import CaptureOutcome
from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db
from siftark.catalog.indexes import ensure_perf_indexes
from siftark.contracts import SaveIntent
from siftark.identity import is_file_link_url
from siftark.identity import parse as parse_identity
from siftark.identity.types import CanonicalIdentity, UrlIdentity
from siftark.jobs import JobQueue, JobRow, JobState
from siftark.jobs.guidance import next_action_text
from siftark.jobs.states import TERMINAL_STATES, is_duplicate_marker
from siftark.jobs.ulid import new_ulid
from siftark.media.retention import (
    KEEP_MEDIA_KEY,
    persist_media_choice,
    read_media_choice,
)
from siftark.objects.writer import CaptureWriter
from siftark.plugins import get_platform_plugin
from siftark.policy import (
    NetworkForbidden,
    NetworkGuard,
    PermissionSnapshot,
    Policy,
    PolicyEngine,
    load_policy,
    permission_scope,
)
from siftark.qa import AskOutcome, ask_library
from siftark.search.keyword import (
    MAX_HITS_PER_RESOURCE,
    MAX_TOTAL_HITS,
    SNIPPET_MAX_CHARS,
)
from siftark.search.scope import SearchScope
from siftark.service.actions import ActionResult, ActionStatus
from siftark.service.actions import (
    regenerate_summary as actions_regenerate,
)
from siftark.service.backup import DEFAULT_DRAIN_TIMEOUT_SECONDS, WriteCoordinator
from siftark.service.config import LibraryConfig
from siftark.service.library import init_library
from siftark.service.notes import persist_capture_note
from siftark.service.reader_nav import SpanDetail
from siftark.service.reader_nav import span_detail as _reader_span_detail
from siftark.service.reading_index import ReadingIndex
from siftark.service.results import (
    ApproveResult,
    CaptureUrlResult,
    ImportFileError,
    SearchHit,
    SearchOutcome,
    SiteSaveResult,
    SpanResult,
    StatusResult,
    SummarizeResult,
    UnknownJob,
    UnknownResource,
)
from siftark.service.stages import finalize_content_ready
from siftark.service.video_metadata import canonical_source_url
from siftark.snapshot import SnapshotError, take_snapshot
from siftark.summarize import (
    DeepSeekLlmProvider,
    LlmError,
    LlmProvider,
    SummarizeOutcome,
    default_llm_provider,
    summarize_resource,
)

if TYPE_CHECKING:
    import httpx

    from siftark.adapters.youtube.runner import YtDlpRunner as YoutubeRunner
    from siftark.asr import DeepReadOutcome
    from siftark.asr.provider import AsrProvider
    from siftark.search.embeddings import EmbeddingProvider
    from siftark.service.local_files import LocalFiles
    from siftark.vision.provider import DeepSeekVisionProvider
    from siftark.vision.sample import UniformStrategy, VisionSampleResult

log = logging.getLogger(__name__)

__all__ = [
    "APPROVE_SCOPES",
    "MAX_HITS_PER_RESOURCE",
    "MAX_TOTAL_HITS",
    "SNIPPET_MAX_CHARS",
    "ApproveResult",
    "AskOutcome",
    "CaptureUrlResult",
    "ImportFileError",
    "SiteSaveResult",
    "ClipService",
    "SearchHit",
    "SearchOutcome",
    "SpanResult",
    "StatusResult",
    "SummarizeResult",
    "UnknownJob",
    "UnknownResource",
    "next_action_text",
]


#: approve_deep_read 允许的 scope 集合（§6 契约：scopes:[asr,vision]）
APPROVE_SCOPES: frozenset[str] = frozenset({"asr", "vision"})
#: Minimum extracted character count to treat a deterministic capture as clean/non-thin.
_MIN_DETERMINISTIC_CHARS = 200


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def summarize_next_action(outcome: SummarizeOutcome) -> str:
    """摘要 Outcome → 「下一步需要用户做什么」中文文案（CLI 与 MCP 共用）。

    失败也如实说明原因（铁律 6）：作废给失败计数与重试路径，不包装成成功。
    """
    if outcome.ok:
        text = "摘要已入库且引用全部校验通过，可 search/read"
        if outcome.number_warnings:
            text += (
                f"（警示：{len(outcome.number_warnings)} 个数字未在原文出现，"
                "属换算/概括嫌疑，读摘要时请对照原文核对）"
            )
        return text
    if outcome.error_category == "no_transcript":
        return "没有可摘要的转写文本：先 approve asr 并 deep-read（或等平台字幕入库）"
    if outcome.error_category == "citation_failed":
        return (
            f"摘要作废：{outcome.citations_valid}/{outcome.citations_total} 处引用"
            "映射回原始 span，其余失败；可重跑（R02-T09 起失败结果不再当"
            "有效缓存复用，重跑会重新生成）或换模型再试"
        )
    if outcome.error_category == "empty_completion":
        return "模型返回空摘要：检查本地 LLM 服务后重跑"
    from siftark.agent.failures import summary_failure_guide

    guide = summary_failure_guide(outcome.error_category)
    if guide:
        return guide
    return f"摘要未完成（{outcome.error_category}）：检查本地 LLM 服务后重试"


# ---------------------------------------------------------------------------
# 检索常量与工具
# ---------------------------------------------------------------------------

#: 检索纪律常量（每资源段数上限 / 总命中上限 / 片段字符上限）自 P3-2 起
#: 单一事实来源在 siftark.search.keyword，顶部 import 已把它们绑定为
#: 本模块属性——``siftark.service`` 的既有导出路径不变（tests 在用）。

#: Phase 1 支持的 filters 键（§6 search_library filters）；校验在引擎内做
#: （search_keyword，错误文案与 P1 时代逐字一致）
SEARCH_FILTER_KEYS: frozenset[str] = frozenset({"platform", "content_type"})


# ---------------------------------------------------------------------------
# ClipService
# ---------------------------------------------------------------------------


def _resolve_lazy(name: str) -> Any:
    if name in globals():
        return globals()[name]
    if name == "DeepSeekVisionProvider":
        from siftark.vision.provider import DeepSeekVisionProvider as val
    elif name == "OmlxAsrProvider":
        from siftark.asr import OmlxAsrProvider as val
    elif name == "run_deep_read":
        from siftark.asr import run_deep_read as val
    elif name == "capture_web_page":
        from siftark.adapters.web import capture_web_page as val
    elif name == "capture_youtube_video":
        from siftark.adapters.youtube import capture_youtube_video as val
    elif name == "ensure_vision_job":
        from siftark.vision.sample import ensure_vision_job as val
    elif name == "run_vision_sampling":
        from siftark.vision.sample import run_vision_sampling as val
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = val
    return val


def __getattr__(name: str) -> Any:
    return _resolve_lazy(name)


def _close_search_ro_pool(
    lock: threading.Lock, pool: list[tuple[sqlite3.Connection, tuple[int, int]]]
) -> None:
    """Drain and close all pooled read-only search connections safely."""
    with lock:
        conns = [conn for conn, _ in pool]
        pool.clear()
    for conn in conns:
        with suppress(sqlite3.Error):
            conn.close()


_UNSET = object()


class _BufferedCursor:
    """In-memory cursor snapshot returned after releasing a short read session."""

    __slots__ = ("_rows", "_index", "rowcount", "lastrowid", "description")

    def __init__(
        self,
        rows: list[Any],
        rowcount: int,
        lastrowid: int | None,
        description: Any,
    ) -> None:
        self._rows = rows
        self._index = 0
        self.rowcount = rowcount
        self.lastrowid = lastrowid
        self.description = description

    def fetchone(self) -> Any:
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchmany(self, size: int = 1) -> list[Any]:
        if size <= 0:
            return []
        end = self._index + size
        chunk = self._rows[self._index : end]
        self._index = min(end, len(self._rows))
        return chunk

    def fetchall(self) -> list[Any]:
        rest = self._rows[self._index :]
        self._index = len(self._rows)
        return rest

    def __iter__(self) -> Iterator[Any]:
        while self._index < len(self._rows):
            row = self._rows[self._index]
            self._index += 1
            yield row

    def close(self) -> None:
        self._index = len(self._rows)


class _ShortSessionConnection:
    """Transaction-scoped sqlite3 proxy that releases WriteCoordinator between DB ops.

    Standalone reads acquire ``WriteCoordinator.session_guard()`` only for the
    duration of that query, materialize rows, and immediately exit the guard so
    long external I/O (ffmpeg, ASR, VLM, LLM HTTP, yt-dlp) never blocks backup
    drain windows. Transactions hold the guard only from ``BEGIN``/DML until
    ``commit()`` / ``rollback()`` / ``close()``.
    """

    __slots__ = (
        "_open_catalog",
        "_write_coord",
        "_tx_guard",
        "_tx_conn",
        "_row_factory",
    )

    def __init__(
        self,
        open_catalog: Callable[[], sqlite3.Connection],
        write_coord: WriteCoordinator,
    ) -> None:
        self._open_catalog = open_catalog
        self._write_coord = write_coord
        self._tx_guard: Any = None
        self._tx_conn: sqlite3.Connection | None = None
        self._row_factory: Any = sqlite3.Row

    @property
    def row_factory(self) -> Any:
        return self._row_factory

    @row_factory.setter
    def row_factory(self, factory: Any) -> None:
        self._row_factory = factory
        if self._tx_conn is not None:
            self._tx_conn.row_factory = factory

    @property
    def in_transaction(self) -> bool:
        return bool(self._tx_conn is not None and self._tx_conn.in_transaction)

    @property
    def total_changes(self) -> int:
        return self._tx_conn.total_changes if self._tx_conn is not None else 0

    def _release_tx(self) -> None:
        conn = self._tx_conn
        guard = self._tx_guard
        self._tx_conn = None
        self._tx_guard = None
        try:
            if conn is not None:
                with suppress(sqlite3.Error):
                    conn.close()
        finally:
            if guard is not None:
                guard.__exit__(None, None, None)

    def execute(self, sql: str, parameters: Any = _UNSET) -> Any:
        if self._tx_conn is not None:
            cur = (
                self._tx_conn.execute(sql)
                if parameters is _UNSET
                else self._tx_conn.execute(sql, parameters)
            )
            if not self._tx_conn.in_transaction:
                rows = cur.fetchall()
                buffered = _BufferedCursor(rows, cur.rowcount, cur.lastrowid, cur.description)
                self._release_tx()
                return buffered
            return cur

        guard = self._write_coord.session_guard()
        guard.__enter__()
        conn: sqlite3.Connection | None = None
        keep_open = False
        try:
            conn = self._open_catalog()
            if self._row_factory is not sqlite3.Row:
                conn.row_factory = self._row_factory
            cur = conn.execute(sql) if parameters is _UNSET else conn.execute(sql, parameters)
            if conn.in_transaction:
                self._tx_guard = guard
                self._tx_conn = conn
                keep_open = True
                return cur
            rows = cur.fetchall()
            return _BufferedCursor(rows, cur.rowcount, cur.lastrowid, cur.description)
        finally:
            if not keep_open:
                try:
                    if conn is not None:
                        with suppress(sqlite3.Error):
                            conn.close()
                finally:
                    guard.__exit__(None, None, None)

    def executemany(self, sql: str, seq_of_parameters: Any) -> Any:
        if self._tx_conn is not None:
            cur = self._tx_conn.executemany(sql, seq_of_parameters)
            if not self._tx_conn.in_transaction:
                rows = cur.fetchall()
                buffered = _BufferedCursor(rows, cur.rowcount, cur.lastrowid, cur.description)
                self._release_tx()
                return buffered
            return cur

        guard = self._write_coord.session_guard()
        guard.__enter__()
        conn: sqlite3.Connection | None = None
        keep_open = False
        try:
            conn = self._open_catalog()
            if self._row_factory is not sqlite3.Row:
                conn.row_factory = self._row_factory
            cur = conn.executemany(sql, seq_of_parameters)
            if conn.in_transaction:
                self._tx_guard = guard
                self._tx_conn = conn
                keep_open = True
                return cur
            rows = cur.fetchall()
            return _BufferedCursor(rows, cur.rowcount, cur.lastrowid, cur.description)
        finally:
            if not keep_open:
                try:
                    if conn is not None:
                        with suppress(sqlite3.Error):
                            conn.close()
                finally:
                    guard.__exit__(None, None, None)

    def commit(self) -> None:
        if self._tx_conn is None:
            return
        try:
            self._tx_conn.commit()
        finally:
            self._release_tx()

    def rollback(self) -> None:
        if self._tx_conn is None:
            return
        try:
            with suppress(sqlite3.Error):
                self._tx_conn.rollback()
        finally:
            self._release_tx()

    def close(self) -> None:
        if self._tx_conn is not None:
            try:
                if self._tx_conn.in_transaction:
                    with suppress(sqlite3.Error):
                        self._tx_conn.rollback()
            finally:
                self._release_tx()

    def __enter__(self) -> _ShortSessionConnection:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


def _invoke_plugin_capture(
    capture_fn: Callable[..., Any],
    service: ClipService,
    job_id: str,
    identity: UrlIdentity,
    *,
    expected_owner: str | None = None,
) -> CaptureOutcome:
    """Invoke a platform plugin's capture hook, forwarding ``expected_owner`` when accepted."""
    if expected_owner is not None:
        try:
            params = inspect.signature(capture_fn).parameters
            accepts_owner = "expected_owner" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_owner = False
        if accepts_owner:
            return capture_fn(service, job_id, identity, expected_owner=expected_owner)
    return capture_fn(service, job_id, identity)


class ClipService:
    """面向桌面、网页、CLI 与 MCP 的资料库服务。

    构造即保证库就绪：``init_library``（幂等）+ policy fail-closed 加载
    （加载失败抛 :class:`~siftark.policy.PolicyLoadError`，绝不回退默认）。
    ``transport`` 透传给 web 抓取器与短链展开器（测试注入 MockTransport；
    生产 None）；``bili_runner`` 透传给 B站适配器、``youtube_runner`` 透传给
    YouTube 适配器（测试注入 fake runner；生产 None = 管道自建真实 runner）；
    ``embedder`` 透传给 search 的向量增强通道（P3-4：默认 None = 纯关键词
    检索，真实 FastembedProvider 由调用方显式构造注入）。
    """

    def __init__(
        self,
        cfg: LibraryConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        bili_runner: Any = None,
        youtube_runner: YoutubeRunner | None = None,
        embedder: EmbeddingProvider | None = None,
    ) -> None:
        self.cfg = cfg
        self.transport = transport
        self.bili_runner = bili_runner
        self.youtube_runner = youtube_runner
        # embedder 默认 None：**不自动加载真实模型**（重对象按需注入——
        # 冷启动秒级；向量索引由 clipctl reindex 显式预建，search 的向量
        # 增强只在调用方显式注入 embedder 时开启；暴露面由 P3-5 决定）
        self.embedder = embedder
        # R02-T19：写入暂停协调器（备份窗内新 catalog 会话等待、在飞会话
        # 由窗开启方等退）——_session 与公开 catalog_connection 都过它
        self._write_coord = WriteCoordinator()
        self._search_ro_lock = threading.Lock()
        self._search_ro_pool: list[tuple[sqlite3.Connection, tuple[int, int]]] = []
        self._search_ro_pool_max = 6
        self._search_ro_finalizer = weakref.finalize(
            self, _close_search_ro_pool, self._search_ro_lock, self._search_ro_pool
        )
        init_library(cfg)
        self.policy: Policy = load_policy(cfg.policy_path)
        self._policy_disk_sig = self._read_policy_disk_sig(cfg.policy_path)
        self.engine = PolicyEngine(self.policy)
        with suppress(sqlite3.Error), self.catalog_connection() as conn:
            ensure_perf_indexes(conn)
        # R2-02：启动时补发布缺失/滞后的图片资源清单（发布失败后的本地
        # 恢复入口之一；best-effort，失败不阻断构造——catalog 才是权威）
        self._repair_image_manifests()

    # ------------------------------------------------------------- connections

    @contextmanager
    def _short_session(self) -> Iterator[tuple[Any, JobQueue]]:
        """Yield a transaction-scoped connection proxy that releases WriteCoordinator during I/O."""
        with closing(_ShortSessionConnection(self._open_catalog, self._write_coord)) as conn:
            yield conn, JobQueue(conn, self.engine)

    @contextmanager
    def _session(self) -> Iterator[tuple[sqlite3.Connection, JobQueue]]:
        """短生命周期 catalog 连接 + 同连接的 JobQueue（用完即关）。

        R02-T19：入口过备份窗守卫——备份窗开启期间新会话在此等待（写入
        暂停），窗结束自动放行；进飞会话由 begin_backup_window 等退。
        """
        with self._write_coord.session_guard():
            conn = self._open_catalog()
            try:
                yield conn, JobQueue(conn, self.engine)
            finally:
                conn.close()

    def _open_catalog(self) -> sqlite3.Connection:
        if self.cfg.catalog_path.exists():
            return catalog_connect(self.cfg.catalog_path)
        # 防御：库文件被移走后按需重建（init_library 已在构造时保证过）
        return init_db(self.cfg.catalog_path)

    @contextmanager
    def catalog_connection(self) -> Iterator[sqlite3.Connection]:
        """受备份窗协调的公开 catalog 连接（R02-T19）。

        webui 的页面/写端点（app._catalog）复用它——与 ``_session`` 同一
        纪律：备份窗内新连接等待，窗结束放行。只读调用同样等待（窗口
        短暂；统一纪律避免读写两套口径）。
        """
        with self._write_coord.session_guard():
            conn = self._open_catalog()
            try:
                yield conn
            finally:
                conn.close()

    # ------------------------------------------------- R02-T19 备份写入暂停窗

    def reading_index(self) -> ReadingIndex:
        return ReadingIndex(self.cfg.catalog_path, self._write_coord)

    def close_search_connections(self) -> None:
        """Close pooled read-only search connections (dropping caches and mmap mappings)."""
        _close_search_ro_pool(self._search_ro_lock, self._search_ro_pool)

    @contextmanager
    def search_connection(self) -> Iterator[sqlite3.Connection]:
        """Managed persistent read-only connection for search hot paths.

        Reuses up to ``_search_ro_pool_max`` ``?mode=ro`` ``_CatalogConnection``
        handles so ``_SELECTED_CAPTURE_CACHE`` and ``vecindex._IN_MEMORY_CACHE``
        hit across repeated searches while keeping WAL checkpoints unblocked
        (no transaction held after return) and closing cleanly before backups.
        """
        from siftark.catalog.db import _CatalogConnection

        with self._write_coord.session_guard():
            if not self.cfg.catalog_path.exists():
                with self.catalog_connection() as conn:
                    yield conn
                return
            try:
                st = self.cfg.catalog_path.stat()
                identity = (st.st_dev, st.st_ino)
            except OSError:
                with self.catalog_connection() as conn:
                    yield conn
                return
            conn: sqlite3.Connection | None = None
            with self._search_ro_lock:
                while self._search_ro_pool:
                    cand, cand_id = self._search_ro_pool.pop()
                    if cand_id == identity:
                        conn = cand
                        break
                    with suppress(sqlite3.Error):
                        cand.close()
            reusable = True
            if conn is None:
                db: sqlite3.Connection | None = None
                try:
                    db = sqlite3.connect(
                        self.cfg.catalog_path.resolve().as_uri() + "?mode=ro",
                        uri=True,
                        check_same_thread=False,
                        timeout=30.0,
                        factory=_CatalogConnection,
                    )
                    db._siftark_persistent_ro = True
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA busy_timeout=30000")
                    db.execute("PRAGMA query_only=ON")
                    db.execute("PRAGMA temp_store=MEMORY")
                    db.execute("PRAGMA cache_size=-16384")
                    db.execute("PRAGMA mmap_size=134217728")
                    conn = db
                except sqlite3.Error:
                    if db is not None:
                        with suppress(sqlite3.Error):
                            db.close()
                    reusable = False
                    conn = self._open_catalog()
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        reusable = False
                if reusable:
                    dropped: sqlite3.Connection | None = None
                    with self._search_ro_lock:
                        if len(self._search_ro_pool) < self._search_ro_pool_max:
                            self._search_ro_pool.append((conn, identity))
                        else:
                            dropped = conn
                    if dropped is not None:
                        with suppress(sqlite3.Error):
                            dropped.close()
                else:
                    with suppress(sqlite3.Error):
                        conn.close()

    def begin_backup_window(self, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS) -> None:
        """开启备份写入暂停窗：新 catalog 会话等待，等在飞会话退出。

        :raises siftark.service.backup.BackupWindowTimeout: 在飞会话
            超时未退（窗已复位，调用方不得继续快照）。
        """
        self._write_coord.begin_window(drain_timeout)
        self.close_search_connections()

    def end_backup_window(self) -> None:
        """关闭备份窗并放行全部等待会话（备份 finally 必达）。"""
        self._write_coord.end_window()

    # ----------------------------------------------------------- P1-T5 备忘

    @staticmethod
    def _active_job_of(jobs: Sequence[JobRow]) -> JobRow:
        """活跃 job = 最新非 duplicate 的 job（真实进度源）；全部是 duplicate
        行时回退最后一行（防御：正常数据流不可能出现）。

        R02-T10：阶段 job（summarize/index）不参与竞争——重复提交与
        get_status 反映**获取**进度，阶段进度在任务列表单独可见；资源
        只有阶段 job（异常情形）时回退最新任意行。
        """
        real = [job for job in jobs if not is_duplicate_marker(job.state, job.last_error)]
        pool = real or list(jobs)
        captures = [job for job in pool if job.kind == "capture"]
        return (captures or pool)[-1]

    # --------------------------------------------------------------- save_site

    @staticmethod
    def _sanitize_submitted_url(url: str) -> str:
        """Strip userinfo and sensitive query/fragment tokens before persisting submitted_url."""
        import re

        from siftark.export.public_text import contains_credentials

        sensitive_keys = frozenset(
            {
                "xsec_token",
                "token",
                "access_token",
                "access-token",
                "refresh_token",
                "refresh-token",
                "api_key",
                "api-key",
                "apikey",
                "access_key",
                "access-key",
                "private_key",
                "private-key",
                "secret",
                "password",
                "passwd",
                "cookie",
                "sessdata",
                "pass_ticket",
                "__biz",
                "chksm",
                "signature",
                "session_id",
                "sessionid",
                "authorization",
            }
        )

        def _filter_query(raw_query: str) -> tuple[str, bool]:
            if not raw_query:
                return "", False
            pairs = urllib.parse.parse_qsl(raw_query, keep_blank_values=True)
            kept: list[tuple[str, str]] = []
            changed = False
            for k, v in pairs:
                dec_k = urllib.parse.unquote(k)
                dec_k2 = urllib.parse.unquote(dec_k)
                dec_v = urllib.parse.unquote(v)
                dec_v2 = urllib.parse.unquote(dec_v)
                if (
                    k.strip().lower() in sensitive_keys
                    or dec_k.strip().lower() in sensitive_keys
                    or dec_k2.strip().lower() in sensitive_keys
                    or contains_credentials(f"{k}={v}")
                    or contains_credentials(f"{dec_k}={dec_v}")
                    or contains_credentials(f"{dec_k2}={dec_v2}")
                ):
                    changed = True
                    continue
                kept.append((k, v))
            if not changed:
                return raw_query, False
            return urllib.parse.urlencode(kept, doseq=True), True

        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if (
            parts.scheme.lower() in ("http", "https")
            and host == "mp.weixin.qq.com"
            and parts.username is None
            and parts.password is None
            and parts.path in ("/s", "/s/")
        ):
            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
                if k == "sn" and re.fullmatch(r"[A-Za-z0-9_-]{4,128}", v.strip()):
                    return f"https://mp.weixin.qq.com/s/{v.strip()}"

        netloc = parts.netloc
        changed = False
        if parts.username is not None or parts.password is not None:
            host_fmt = (
                f"[{parts.hostname}]"
                if parts.hostname and ":" in parts.hostname
                else (parts.hostname or "")
            )
            netloc = f"{host_fmt}:{parts.port}" if parts.port is not None else host_fmt
            changed = True

        query, q_changed = _filter_query(parts.query)
        changed = changed or q_changed

        fragment = parts.fragment
        if fragment:
            if "?" in fragment:
                frag_path, frag_query = fragment.split("?", 1)
                clean_fq, fq_changed = _filter_query(frag_query)
                candidate = f"{frag_path}?{clean_fq}" if clean_fq else frag_path
                if fq_changed:
                    changed = True
                dec_cand = urllib.parse.unquote(urllib.parse.unquote(candidate))
                if contains_credentials(candidate) or contains_credentials(dec_cand):
                    changed = True
                    fragment = ""
                elif fq_changed:
                    fragment = candidate
            else:
                dec_frag = urllib.parse.unquote(urllib.parse.unquote(fragment))
                if contains_credentials(fragment) or contains_credentials(dec_frag):
                    changed = True
                    fragment = ""

        if not changed:
            return url
        return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, fragment))

    def save_site(
        self,
        url: str,
        title: str | None = None,
        note: str | None = None,
        tags: Sequence[str] = (),
    ) -> SiteSaveResult:
        """「保存为网站入口」（R02-T14）：显式动作，不抓取站点。

        与 capture_url 的分工：网站入口登记 metadata_only capture（标题/
        URL/说明/标签；最近检查状态是 T18 动作，缺省=未检查），**不抓
        正文、不爬站点、不要求摘要**；普通文章继续走 capture_url（绝不
        按首页 URL 外观推断类型）。同身份已存在 → reused=True（幂等，
        补标签/说明不覆盖既有行）。

        :raises siftark.identity.IdentityError: URL 无法解析身份。
        """
        from siftark.export.redact import redact_credentials

        raw_identity = parse_identity(url)
        clean_url = self._sanitize_submitted_url(raw_identity.submitted_url)
        identity = parse_identity(clean_url)
        platform, native_id, part_id = identity.identity.dedup_key()
        parsed = urllib.parse.urlparse(clean_url)
        hostname = parsed.hostname if parsed.scheme else None
        resolved_title = redact_credentials((title or "").strip() or hostname or clean_url)
        clean_note = redact_credentials(note) if note else note
        with self._session() as (conn, _queue):
            from siftark.service import notes as notes_mod
            from siftark.service import organize as _organize

            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT resource_id, save_intent FROM resources "
                    "WHERE platform=? AND native_id=? AND part_id IS ?",
                    (platform, native_id, part_id),
                ).fetchone()
                if existing is not None:
                    rid = str(existing["resource_id"])
                    if existing["save_intent"] != "site_entry":
                        # 显式网站入口动作=最新用户选择（契约 §2.3 存储以用户
                        # 选择为准；该路径只经用户显式触发，无自动调用方）
                        conn.execute(
                            "UPDATE resources SET save_intent='site_entry' WHERE resource_id=?",
                            (rid,),
                        )
                    conn.commit()
                    reused = True
                else:
                    resource_id, capture_id = new_ulid(), new_ulid()
                    conn.execute(
                        "INSERT INTO resources "
                        "(resource_id, platform, native_id, part_id, content_type, "
                        "title, author, save_intent) "
                        "VALUES (?, ?, ?, ?, 'site', ?, NULL, 'site_entry')",
                        (resource_id, platform, native_id, part_id, resolved_title),
                    )
                    conn.execute(
                        "INSERT INTO captures "
                        "(capture_id, resource_id, submitted_url, resolved_page_url, captured_at, "
                        "access_state, adapter, adapter_revision, coverage_mode, "
                        "coverage_complete, missing, published_at, dir) "
                        "VALUES (?, ?, ?, NULL, ?, 'public', 'manual', 'r02-t14', "
                        "'metadata_only', 1, '[]', NULL, '')",
                        (capture_id, resource_id, clean_url, _utc_now_iso()),
                    )
                    if clean_note:
                        conn.execute(
                            "INSERT INTO documents (doc_id, capture_id, ord, "
                            "start_ms, end_ms, text, origin) "
                            "VALUES (?, ?, 0, NULL, NULL, ?, 'user_note')",
                            (new_ulid(), capture_id, clean_note),
                        )
                    conn.commit()
                    rid = resource_id
                    reused = False
            except BaseException:
                conn.rollback()
                raise
            for tag in tags:
                _organize.add_tag(conn, rid, tag)
            if clean_note:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    notes_mod.attach_note(
                        conn, rid, clean_note, source="manual" if reused else "capture"
                    )
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
            return SiteSaveResult(
                resource_id=rid,
                capture_id=None if reused else capture_id,
                reused=reused,
            )

    @staticmethod
    def _llm_is_local(policy) -> bool:
        from siftark.summarize.llm import is_local_loopback_llm

        return is_local_loopback_llm(policy)

    def set_save_intent(self, resource_id: str, intent: str) -> str:
        """用户显式改保存意图（R03-T18；契约 §2.3「存储以用户选择为准」）。

        四值封闭集校验（SaveIntent）；意图只影响展示/整理语义，**不改
        采集行为**（site_entry 不会触发抓取、file_register 不会下载）。
        :raises LookupError: 资源不存在。
        :raises ValueError: intent 不在封闭集。
        """
        value = SaveIntent.value_of(intent).value
        with self._session() as (conn, _queue):
            row = conn.execute(
                "SELECT save_intent FROM resources WHERE resource_id=?",
                (resource_id,),
            ).fetchone()
            if row is None:
                msg = f"资源不存在: {resource_id[:8]}…"
                raise LookupError(msg)
            conn.execute("BEGIN")
            try:
                conn.execute(
                    "UPDATE resources SET save_intent=? WHERE resource_id=?",
                    (value, resource_id),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return value

    # ------------------------------------------------- 专题/批注（R03-T20）

    def _topics_txn(self, fn):  # type: ignore[no-untyped-def]
        """topics 模块调用方管事务的统一包裹（BEGIN→fn(conn)→commit）。"""
        from siftark.service import topics as topics_mod

        with self._session() as (conn, _queue):
            conn.execute("BEGIN")
            try:
                result = fn(conn, topics_mod)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return result

    def _topics_read(self, fn):  # type: ignore[no-untyped-def]
        from siftark.service import topics as topics_mod

        with self._session() as (conn, _queue):
            return fn(conn, topics_mod)

    def topic_create(self, title: str, description: str | None = None):
        """建专题（V27 链起点）。"""
        return self._topics_txn(
            lambda conn, m: m.create_topic(conn, title=title, description=description)
        )

    def topic_list(self):
        return self._topics_read(lambda conn, m: m.list_topics(conn))

    def topic_details(self, topic_id: str):
        return self._topics_read(lambda conn, m: m.topic_details(conn, topic_id))

    def topic_delete(self, topic_id: str) -> None:
        self._topics_txn(lambda conn, m: m.delete_topic(conn, topic_id))

    def topic_add_member(self, topic_id: str, resource_id: str, reason: str | None = None):
        return self._topics_txn(
            lambda conn, m: m.add_member(conn, topic_id, resource_id, reason=reason)
        )

    def topic_remove_member(self, topic_id: str, resource_id: str) -> None:
        self._topics_txn(lambda conn, m: m.remove_member(conn, topic_id, resource_id))

    def topic_reorder(self, topic_id: str, ordered_ids) -> None:
        self._topics_txn(lambda conn, m: m.reorder_members(conn, topic_id, ordered_ids))

    def annotate_resource(
        self,
        resource_id: str,
        body: str,
        capture_id: str | None = None,
        doc_id: str | None = None,
    ) -> str:
        """写段落批注（V27：绑定 capture/doc，重抓后原位置保留）。"""
        return self._topics_txn(
            lambda conn, m: m.annotate(
                conn,
                resource_id=resource_id,
                body=body,
                capture_id=capture_id,
                doc_id=doc_id,
            )
        )

    def annotations_of(self, resource_id: str):
        return self._topics_read(lambda conn, m: m.list_annotations(conn, resource_id))

    def decide_suggestion(self, note_id: str, *, accept: bool):
        """用户确认/拒绝 Agent 建议（决策只能来自人类；返回 SuggestionDecision）。"""
        return self._topics_txn(lambda conn, m: m.decide_suggestion(conn, note_id, accept=accept))

    def suggestions_pending(self):
        """待确认 Agent 建议清单（默认 pending；确认流 UI 数据源）。"""
        return self._topics_read(lambda conn, m: m.list_suggestions(conn, None, status="pending"))

    # ------------------------------------------------------------- capture_url

    def capture_url(
        self,
        url: str,
        note: str | None = None,
        requested_level: str | None = None,
    ) -> CaptureUrlResult:
        """提交 URL 采集（幂等；重复提交返回已有资源的活跃 job 状态）。

        短链（b23.tv / v.douyin.com）在身份解析阶段经真实展开器展开
        （P04）：展开成功 → 与原链提交命中同一资源（dedup 三元组一致），
        submitted_url 仍存档短链原串；展开失败 → 以短链原串登记资源 +
        needs_client（next_action 注明「短链展开失败：<脱敏类别>」）；
        展开链路被网络闸门拒绝（如 302 跳内网）→ unavailable/policy_refused
        （与 web 管道既有 NetworkForbidden 处理同口径）。

        :param url: 用户提交的原始串（裸 URL 或含 URL 的分享文案）
        :param note: 用户备注（R02-T04 起落 user_notes；capture 来源同 body 幂等）
        :param requested_level: 请求的获取深度（R03-T15 起实义化）：``page``|
            ``report``|``deep``——**不静默忽略**：未知值 ValueError 如实报错；
            ``deep`` 的采集计划即深读路线（正文照常，深读仍须 approve asr/
            vision 停授权门——requested_level 只是计划意图，不是授权）；
            ``report``（R03-T18）＝时点报告意图：resources.save_intent 落
            ``report``，采集仍是当前页快照（不自动扩站/不定期重抓——刷新
            快照走显式 refetch）；``page``/None 按普通页收藏（意图由读侧
            按 content_type 推断）。
        :raises siftark.identity.IdentityError: URL 无法解析出平台身份
            （含展开后仍停在短链域等展开不终止情形；展开失败不抛——落
            needs_client，见上）
        """
        if requested_level is not None and requested_level not in (
            "page",
            "report",
            "deep",
        ):
            msg = (
                f"未知 requested_level: {requested_level!r}"
                "（只接受 page/report/deep；分级采集意图如实校验，不静默忽略）"
            )
            raise ValueError(msg)
        from siftark.service.shortlink import HttpShortLinkExpander, ShortLinkExpandError

        expander = HttpShortLinkExpander(NetworkGuard(self.policy), transport=self.transport)
        expanded_from: list[str] = []

        def expanding(short_url: str) -> str:
            # 记录最近一次展开的短链原串：展开失败/被闸门拒时兜底登记用
            expanded_from.append(short_url)
            return expander(short_url)

        try:
            identity = parse_identity(url, expander=expanding)
        except ShortLinkExpandError as exc:
            # 防御：该异常只可能来自 expander 调用内部，此时必有记录
            short = expanded_from[-1] if expanded_from else url
            return self._capture_short_link(short, note=note, expand_error=exc.category)
        except NetworkForbidden:
            # 闸门拒绝是政策决定：不折算成展开失败，落 unavailable/policy_refused
            short = expanded_from[-1] if expanded_from else url
            return self._capture_short_link(short, note=note, policy_refused=True)

        with self._session() as (_conn, queue):
            # R03-T18：report 是用户显式意图（时点报告）→ 落 save_intent；
            # page/deep 不落（读侧按 content_type 推断，不产生伪显式值）
            explicit_intent = "report" if requested_level == "report" else None
            result = queue.submit(identity, note=note, save_intent=explicit_intent)
            persist_capture_note(_conn, result.resource_id, note)
            if result.duplicate:
                active = self._active_job_of(queue.get_by_resource(result.resource_id))
                return CaptureUrlResult(
                    job_id=active.job_id,
                    resource_id=result.resource_id,
                    state=active.state.value,
                    next_action=next_action_text(active.state, active.last_error),
                    duplicate=True,
                )

            def fetch_current_link():
                plat = identity.identity.platform
                if plat == "web":
                    outcome = self._run_web_capture(result.job_id, identity)
                    state, category, hint = outcome.state, outcome.error_category, None
                elif plat == "youtube":
                    from siftark.adapters.youtube import (
                        PLAYLIST_NEEDS_VIDEO_ACTION,
                        UNAVAILABLE_NOTES,
                    )

                    outcome = self._run_youtube_capture(result.job_id, identity)
                    state, category = outcome.state, outcome.error_category
                    if state is JobState.NEEDS_CLIENT:
                        return CaptureUrlResult(
                            job_id=result.job_id,
                            resource_id=result.resource_id,
                            state=state.value,
                            next_action=PLAYLIST_NEEDS_VIDEO_ACTION,
                            duplicate=False,
                        )
                    if state is JobState.UNAVAILABLE and category in UNAVAILABLE_NOTES:
                        return CaptureUrlResult(
                            job_id=result.job_id,
                            resource_id=result.resource_id,
                            state=state.value,
                            next_action=UNAVAILABLE_NOTES[category],
                            duplicate=False,
                        )
                    hint = None
                else:
                    plugin = get_platform_plugin(plat)
                    if plugin is not None and plugin.capture is not None:
                        outcome = plugin.capture(self, result.job_id, identity)
                        state, category = outcome.state, outcome.error_category
                        if getattr(outcome, "next_action", None):
                            return CaptureUrlResult(
                                job_id=result.job_id,
                                resource_id=result.resource_id,
                                state=state.value,
                                next_action=outcome.next_action,
                                duplicate=False,
                            )
                        hint = None
                    else:
                        queue.transition(
                            result.job_id,
                            JobState.NEEDS_CLIENT,
                            error_category="needs_client",
                        )
                        state, category = JobState.NEEDS_CLIENT, "needs_client"
                        hint = f"{plat} 平台"
                return CaptureUrlResult(
                    job_id=result.job_id,
                    resource_id=result.resource_id,
                    state=state.value,
                    next_action=next_action_text(state, category, platform_hint=hint),
                    duplicate=False,
                )

            # Deterministic Tier 3 bookmark short-circuit for plugin platforms without capture.
            plugin_for_plat = get_platform_plugin(identity.identity.platform)
            if (
                plugin_for_plat is not None
                and plugin_for_plat.client_required_bookmark
                and plugin_for_plat.capture is None
            ):
                from siftark.service.browser_records import register_social_bookmark

                plat = identity.identity.platform
                hint = identity.identity.extra.get("content_type_hint")
                canonical = identity.resolved_page_url or identity.submitted_url
                if plugin_for_plat.build_playback is not None:
                    pb = plugin_for_plat.build_playback(
                        identity.identity.native_id,
                        identity.identity.part_id,
                        extra=identity.identity.extra,
                    )
                    if isinstance(pb, dict) and pb.get("watch_url"):
                        canonical = str(pb["watch_url"])
                elif plugin_for_plat.canonicalize_clip_url is not None:
                    cand = plugin_for_plat.canonicalize_clip_url(canonical)
                    if cand:
                        canonical = cand
                cid = register_social_bookmark(
                    _conn,
                    result.resource_id,
                    canonical,
                    platform=plat,
                    content_type_hint=hint,
                    captured_at=_utc_now_iso(),
                )
                _conn.execute(
                    "UPDATE jobs SET capture_id=? WHERE job_id=?",
                    (cid, result.job_id),
                )
                _conn.commit()
                queue.transition(result.job_id, JobState.PROBING)
                queue.transition(
                    result.job_id,
                    JobState.NEEDS_CLIENT,
                    error_category="needs_client",
                )
                return CaptureUrlResult(
                    job_id=result.job_id,
                    resource_id=result.resource_id,
                    state=JobState.NEEDS_CLIENT.value,
                    next_action=(
                        f"{plugin_for_plat.label}内容已保存为链接书签；"
                        "请在浏览器打开原页并使用浏览器扩展保存可见正文，或导入本地媒体文件。"
                    ),
                    duplicate=False,
                )
            # Deterministic-first acquisition: hold the in-process active-check guard and
            # persist the durable recovery marker BEFORE fetch_current_link() so same-process
            # recovery never races deterministic fetch/agent start, while a crash after the
            # capture commits completed is always recovered by recover_acquisition_checks().
            from siftark.agent.acquisition import hold_active_check

            with hold_active_check(result.job_id):
                pending_key = (
                    f"acquisition-pending:{socket.gethostname()}:{os.getpid()}:{result.job_id}"
                )
                _conn.execute(
                    "UPDATE jobs SET idempotency_key=? WHERE job_id=?",
                    (pending_key, result.job_id),
                )
                _conn.commit()
                deterministic = fetch_current_link()
                acquired = deterministic
                if deterministic.state == "completed":
                    from siftark.agent.acquisition import AcquisitionTools

                    inspector = AcquisitionTools(
                        self, _conn, lambda: deterministic, result.resource_id, result.job_id
                    )
                    inspector.fetch_attempted = True
                    inspector.result = deterministic
                    status = inspector.inspect()
                    cap_row = _conn.execute(
                        "SELECT c.missing FROM captures c "
                        "JOIN jobs j ON j.capture_id=c.capture_id "
                        "WHERE j.job_id=? AND j.resource_id=?",
                        (result.job_id, result.resource_id),
                    ).fetchone()
                    has_missing = False
                    if cap_row and cap_row[0]:
                        try:
                            parsed_missing = json.loads(cap_row[0])
                            has_missing = bool(parsed_missing)
                        except (TypeError, ValueError):
                            has_missing = True
                    is_clean_file = status.get("type") == "file"
                    needs_agent = not is_clean_file and (
                        not status.get("ready")
                        or has_missing
                        or status.get("characters", 0) < _MIN_DETERMINISTIC_CHARS
                    )
                    if needs_agent:
                        # Only newly submitted work enters the acquisition Agent.
                        # Duplicate jobs and old queues cannot restart cloud inspection.
                        llm = self.policy.llm
                        from siftark.policy.chat import valid_model_id
                        from siftark.policy.secrets import secret_is_available
                        from siftark.summarize.llm import is_local_loopback_llm

                        llm_is_local = is_local_loopback_llm(self.policy)
                        llm_key_ready = bool(
                            llm
                            and (
                                (llm_is_local and not llm.key_ref)
                                or secret_is_available(llm.key_ref)
                            )
                        )
                        if (
                            llm
                            and (self.policy.permissions_default.cloud_processing or llm_is_local)
                            and valid_model_id(llm.model)
                            and llm_key_ready
                        ):
                            from siftark.agent.acquisition import acquire_with_agent
                            from siftark.summarize.llm import LlmError

                            try:
                                provider = default_llm_provider(
                                    self.policy, transport=self.transport
                                )
                            except (LlmError, NetworkForbidden):
                                acquired = deterministic
                            else:
                                acquired = acquire_with_agent(
                                    self,
                                    _conn,
                                    lambda: deterministic,
                                    resource_id=result.resource_id,
                                    job_id=result.job_id,
                                    platform=identity.identity.platform,
                                    provider=provider,
                                    expected_key=pending_key,
                                )
                if acquired.acquisition_ready is None:
                    cap = _conn.execute(
                        "SELECT capture_id FROM jobs WHERE job_id=?", (result.job_id,)
                    ).fetchone()
                    _conn.execute("BEGIN IMMEDIATE")
                    try:
                        if acquired.state == "completed" and cap and cap[0]:
                            finalize_content_ready(
                                _conn,
                                self.cfg.library_root,
                                result.resource_id,
                                cap[0],
                                policy=self.policy,
                                include_translation=True,
                            )
                        _conn.execute(
                            "UPDATE jobs SET idempotency_key=? "
                            "WHERE job_id=? AND idempotency_key=?",
                            (f"acquisition-checked:{result.job_id}", result.job_id, pending_key),
                        )
                        _conn.commit()
                    except BaseException:
                        _conn.rollback()
                        raise
                return acquired

    def _capture_short_link(
        self,
        short_url: str,
        *,
        note: str | None,
        expand_error: str | None = None,
        policy_refused: bool = False,
    ) -> CaptureUrlResult:
        """短链展开失败兜底（P04）：以短链原串为 web 身份登记资源。

        - ``expand_error``：HttpShortLinkExpander 的脱敏失败类别 →
          needs_client，next_action 注明「短链展开失败：<类别>」（网络
          恢复后重提、或直接提交长链即可继续）；
        - ``policy_refused``：展开链路被网络闸门拒绝（如 302 跳内网）→
          unavailable/policy_refused（政策拒绝重试无意义，与 web 管道同口径）。
        展开成功路径不进本方法：capture_url 已解析出真实平台身份，短链
        提交与原链提交命中同一资源；此后同一短链展开成功会以真实身份建
        新资源（dedup 三元组不同，与既有迁移语义一致）。
        """
        from siftark.identity.parsers import _strip_xsec_params

        clean_short = self._sanitize_submitted_url(_strip_xsec_params(short_url))
        identity = UrlIdentity(
            submitted_url=clean_short,
            resolved_page_url=None,
            identity=CanonicalIdentity(
                platform="web", native_id=clean_short, part_id=None, extra={}
            ),
        )
        with self._session() as (_conn, queue):
            result = queue.submit(identity, note=note)
            persist_capture_note(_conn, result.resource_id, note)
            if result.duplicate:
                active = self._active_job_of(queue.get_by_resource(result.resource_id))
                state, category = active.state, active.last_error
                return CaptureUrlResult(
                    job_id=active.job_id,
                    resource_id=result.resource_id,
                    state=state.value,
                    next_action=next_action_text(state, category),
                    duplicate=True,
                )
            if policy_refused:
                state, category = JobState.UNAVAILABLE, "policy_refused"
            else:
                state, category = JobState.NEEDS_CLIENT, "needs_client"
            queue.transition(result.job_id, state, error_category=category)
            if policy_refused:
                next_action = next_action_text(state, category)
            else:
                detail = (
                    f"短链展开失败：{expand_error}" if expand_error else "短链未展开（无展开器）"
                )
                next_action = (
                    f"{next_action_text(state, category)}：{detail}（资源已登记，可提交长链继续）"
                )
            return CaptureUrlResult(
                job_id=result.job_id,
                resource_id=result.resource_id,
                state=state.value,
                next_action=next_action,
                duplicate=False,
            )

    def _run_web_capture(self, job_id: str, identity: UrlIdentity) -> CaptureOutcome:
        """在默认权限快照的 permission_scope 内执行 web 抓取（P1-T7 管道）。"""
        capture_web_page_fn = _resolve_lazy("capture_web_page")

        snapshot = self.engine.effective_permissions(None)
        with self._session() as (conn, queue), permission_scope(snapshot):
            return capture_web_page_fn(
                conn,
                queue,
                job_id,
                library_root=self.cfg.library_root,
                policy=self.policy,
                transport=self.transport,
                submitted_url=identity.submitted_url,
            )

    # ------------------------------------------------------------------ P2-G2

    #: 人工导入文件上限（浏览器保存的页面/文本；防误传超大文件）
    IMPORT_MAX_BYTES = 20 * 1024 * 1024

    def _local_files(self) -> LocalFiles:
        from siftark.service.local_files import LocalFiles

        return LocalFiles(self.cfg.library_root, self.engine, self._session, self.IMPORT_MAX_BYTES)

    def import_manual_file(
        self,
        file_path: str | Path,
        url: str,
        *,
        note: str | None = None,
        display_name: str | None = None,
    ) -> CaptureUrlResult:
        return self._local_files().import_manual_file(
            file_path, url, note=note, display_name=display_name
        )

    def import_image_file(
        self,
        file_path: str | Path,
        *,
        source_url: str | None = None,
        note: str | None = None,
        display_name: str | None = None,
    ) -> CaptureUrlResult:
        return self._local_files().import_image_file(
            file_path, source_url=source_url, note=note, display_name=display_name
        )

    def import_video_file(
        self,
        file_path: str | Path,
        url: str,
        *,
        note: str | None = None,
        platform: str | None = None,
        display_name: str | None = None,
    ) -> CaptureUrlResult:
        return self._local_files().import_video_file(
            file_path, url, note=note, platform=platform, display_name=display_name
        )

    def repair_image_manifest(
        self, conn: sqlite3.Connection, resource_id: str
    ) -> dict[str, str | None]:
        return self._local_files().images.repair_image_manifest(conn, resource_id)

    def image_availability(
        self, conn: sqlite3.Connection, resource_id: str, capture_id: str | None = None
    ) -> str:
        return self._local_files().images.image_availability(conn, resource_id, capture_id)

    def recover_pending_browser_x(self, *, lock: bool = True, strict: bool = False) -> None:
        """Crash recovery for uncommitted staged captures without re-entering session_guard."""
        from contextlib import closing, nullcontext

        from siftark.objects.layout import reject_symlinked_ancestors
        from siftark.service.backup import browser_write_window
        from siftark.service.capture_journal import (
            capture_publish_lock,
            iter_all_pending_dirs,
            recover_all_pending_journals,
        )

        def _has_pending() -> bool:
            found = False
            for rel_dir in iter_all_pending_dirs():
                pending_dir = self.cfg.library_root / rel_dir
                if not pending_dir.exists() and not pending_dir.is_symlink():
                    continue
                reject_symlinked_ancestors(self.cfg.library_root, pending_dir)
                if not pending_dir.is_dir():
                    raise ValueError("unsafe_journal")
                if any(p.suffix == ".json" for p in pending_dir.iterdir()):
                    found = True
            return found

        guard = browser_write_window(self.cfg.library_root, timeout=2) if lock else nullcontext()
        uri = self.cfg.catalog_path.resolve().as_uri() + "?mode=ro"
        try:
            if not strict and not _has_pending():
                return
            with guard, capture_publish_lock(self.cfg.library_root, timeout=10.0):
                if not _has_pending():
                    return
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
                    conn.row_factory = sqlite3.Row
                    recover_all_pending_journals(conn, self.cfg.library_root)
        except Exception:  # noqa: BLE001 — fail closed when strict (backup), isolate on startup
            if strict:
                raise
            return

    def _repair_image_manifests(self) -> None:
        """启动遍历：仅检查存在未完成 capture 任务的图片资源（best-effort）。

        R3-03：按**资源隔离**——一个资源的 manifest 形态损坏、路径异常、
        原件变化等预期失败只影响该资源（状态如实保留：清单不伪造、job
        不假完成），不得阻断其他资源收敛、更不得把异常抛出构造器令整个
        服务无法启动。已完成导入的健康图片资源跳过启动磁盘读取（后续读侧
        懒修复与显式 retry 仍随时可触发）。范围收敛：platform='image'。
        """
        self.recover_pending_browser_x()
        try:
            with self.catalog_connection() as conn:
                rid_sql = (
                    "SELECT DISTINCT r.resource_id "
                    "FROM resources r "
                    "WHERE r.platform = 'image' "
                    "  AND ("
                    "    EXISTS ("
                    "      SELECT 1 FROM jobs j "
                    "      WHERE j.resource_id = r.resource_id "
                    "        AND j.kind = 'capture' "
                    "        AND j.state != 'completed'"
                    "    ) "
                    "    OR NOT EXISTS ("
                    "      SELECT 1 FROM jobs j "
                    "      WHERE j.resource_id = r.resource_id "
                    "        AND j.kind = 'capture' "
                    "        AND j.state = 'completed'"
                    "    )"
                    "  )"
                )
                rids = [r["resource_id"] for r in conn.execute(rid_sql).fetchall()]
                for rid in rids:
                    try:
                        self.repair_image_manifest(conn, rid)
                    except Exception:  # noqa: BLE001 — 资源级隔离：坏一个不倒一片
                        continue
        except sqlite3.Error:
            return

    def _run_youtube_capture(
        self, job_id: str, identity: UrlIdentity, *, expected_owner: str | None = None
    ) -> CaptureOutcome:
        """Execute YouTube subtitle/metadata capture pipeline (zero credentials)."""
        capture_youtube_video_fn = _resolve_lazy("capture_youtube_video")

        with self._short_session() as (conn, queue):
            return capture_youtube_video_fn(
                conn,
                queue,
                job_id,
                library_root=self.cfg.library_root,
                runner=self.youtube_runner,
                submitted_url=identity.submitted_url,
                policy=self.policy,
                cover_transport=self.transport,
                expected_owner=expected_owner,
            )

    # --------------------------------------------------------------- get_status

    def get_status(self, resource_id: str | None = None, job_id: str | None = None) -> StatusResult:
        """查任务状态（resource_id 或 job_id 二选一）。

        真实进度源是活跃 job（P1-T5 备忘）：即使传入的是 duplicate 标记行的
        job_id，也返回该资源活跃 job 的状态。coverage/missing 取最新 capture 行。
        """
        if (resource_id is None) == (job_id is None):
            msg = "get_status 需要 resource_id 或 job_id 二选一（当前给了两个或一个都没给）"
            raise ValueError(msg)
        with self._session() as (conn, queue):
            if job_id is not None:
                job = queue.get(job_id)
                if job is None or job.resource_id is None:
                    raise UnknownJob(f"job 不存在: {job_id}")
                resource_id = job.resource_id
            assert resource_id is not None
            jobs = queue.get_by_resource(resource_id)
            if not jobs:
                raise UnknownResource(f"资源不存在: {resource_id}")
            active = self._active_job_of(jobs)
            capture = conn.execute(
                "SELECT coverage_mode, missing, capture_id FROM captures WHERE resource_id=? "
                "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                (resource_id,),
            ).fetchone()
            missing = json.loads(capture["missing"]) if capture is not None else None
            category = active.last_error
            if category == "duplicate":  # 防御：活跃行不应是 duplicate 标记
                category = None
            # R03 契约 §4.1：阶段 job 与分层质量（同一事实源 jobs/capture_quality，
            # CLI/UI/MCP 同源不同展示；capture 缺失/未评估 → None）
            stages: dict[str, dict[str, str]] = {}
            sql_stages = "SELECT kind, state, job_id FROM jobs WHERE resource_id=? AND kind IN ('summarize', 'index') ORDER BY created_at, job_id"  # noqa: E501
            for row in conn.execute(sql_stages, (resource_id,)).fetchall():
                stages[row["kind"]] = {"job_id": row["job_id"], "state": row["state"]}
            quality = None
            if capture is not None:
                from siftark.service.quality_check import read_quality

                quality = read_quality(conn, capture["capture_id"])
            return StatusResult(
                resource_id=resource_id,
                job_id=active.job_id,
                state=active.state.value,
                coverage=capture["coverage_mode"] if capture is not None else None,
                missing=missing,
                last_error_category=category,
                next_action=next_action_text(active.state, category),
                stages=stages or None,
                quality=quality,
            )

    # ------------------------------------------------------------------ approve

    def approve(
        self,
        resource_id: str,
        scopes: Sequence[str],
        keep_media: bool = False,
        *,
        channel: str = "cli",
        capture_id: str | None = None,
    ) -> ApproveResult:
        """深读授权：合并权限快照写进该资源全部真实 job 的 jobs.permissions。

        Phase 1 无 ASR 执行路径——approve **只改权限快照，不触发转写**（P2）；
        keep_media 接受并记录进返回旁注（不落库、不加列）。scopes ⊆ {asr,vision}。

        R03-T15 人类确认流（铁律 1 / V22-V23）：``channel`` 区分调用方——

        - ``"cli"``/``"ui"``（可信人类通道，缺省 cli）：直接合并快照，并在
          approval_requests 落人类批准记录（create+decide，decided_by=通道）；
        - ``"mcp"``（Agent 通道）：**不产生授权**——除非该 (resource, scopes)
          已有人类批准记录（effective_approval 覆盖每个 scope）。无记录 →
          创建 pending 请求并返回 ``awaiting_human_confirmation``（快照保持
          现状）；已有人类批准 → 同参数再调用合并快照（契约 §4.1）。
          调用方布尔值/重放他资源请求/改 scope 均不产生或扩大授权（服务端
          按 (resource_id, scopes) 绑定判定）。
        """
        if channel not in ("cli", "ui", "mcp"):
            msg = f"unknown channel {channel!r}; expected cli/ui/mcp"
            raise ValueError(msg)
        scope_set = {scope.strip() for scope in scopes if scope and scope.strip()}
        if not scope_set:
            msg = "scopes 不能为空：至少给出 asr/vision 之一"
            raise ValueError(msg)
        unknown = scope_set - APPROVE_SCOPES
        if unknown:
            msg = f"未知授权 scope: {', '.join(sorted(unknown))}；只接受 asr/vision"
            raise ValueError(msg)
        from siftark.service import approvals as approvals_mod

        with self._session() as (conn, queue):
            jobs = queue.get_by_resource(resource_id)
            if not jobs:
                # 区分两种「无」：资源本身不存在 vs 存在但无任务行（后者
                # 授权无从挂靠——错误文案如实，不误报资源不存在）
                if (
                    conn.execute(
                        "SELECT 1 FROM resources WHERE resource_id=?", (resource_id,)
                    ).fetchone()
                    is None
                ):  # noqa: E501
                    raise UnknownResource(f"资源不存在: {resource_id}")
                raise UnknownResource(f"资源 {resource_id} 没有可授权的任务（无 jobs 行）")
            real = [job for job in jobs if not is_duplicate_marker(job.state, job.last_error)]
            if capture_id is not None:
                targets = [
                    job
                    for job in real
                    if job.capture_id == capture_id and job.kind in ("capture", "asr", "vision")
                ]
                if not targets:
                    raise UnknownResource(
                        f"资源 {resource_id} 的版本 {capture_id} 没有可授权的任务"
                    )
            else:
                primary_job = self._active_job_of(real or list(jobs))
                vision_targets: list[JobRow] = []
                if "vision" in scope_set and primary_job.capture_id is not None:
                    vision_targets = [
                        job
                        for job in real
                        if job.job_id != primary_job.job_id
                        and job.kind == "vision"
                        and job.capture_id == primary_job.capture_id
                        and job.state not in TERMINAL_STATES
                    ]
                targets = [*vision_targets, primary_job]
            target_capture_id = targets[-1].capture_id
            if channel == "mcp":
                covered = target_capture_id is not None and all(
                    approvals_mod.effective_approval(
                        conn, resource_id, scope, capture_id=target_capture_id
                    )
                    is not None
                    for scope in scope_set
                )
                if not covered:
                    record = approvals_mod.create_request(
                        conn,
                        resource_id,
                        sorted(scope_set),
                        requested_by="mcp",
                        note="MCP approve_deep_read：等待人类确认",
                        capture_id=target_capture_id,
                    )
                    conn.commit()
                    current = targets[-1]
                    snapshot_now = json.loads(current.permissions or "{}")
                    return ApproveResult(
                        job_id=current.job_id,
                        permissions_snapshot=snapshot_now,
                        keep_media=keep_media,
                        next_action=(
                            "已创建待确认请求（awaiting_human_confirmation）："
                            "等待用户经 CLI/UI 批准后同参数再调用即合并授权；"
                            "用户也可直接在 CLI/UI 发起 approve（人类通道直接生效）"
                        ),
                        note="MCP 通道不产生授权（铁律 1）；请求已登记等待人类确认",
                        status="awaiting_human_confirmation",
                        request_id=record.request_id,
                    )
            # 人类通道（cli/ui）或 MCP 已有人类批准记录 → 合并快照
            approvals: dict[str, bool] = {scope: True for scope in scope_set}
            snapshot = None
            effective_keep = keep_media
            for job in targets:
                existing_choice = read_media_choice(job.permissions)
                snapshot = queue.set_permissions(job.job_id, approvals)
                if channel == "mcp":
                    # MCP 不得改写人类已确定的媒体保留选择。
                    if existing_choice is not None:
                        persist_media_choice(
                            conn,
                            job.job_id,
                            existing_choice.keep_audio,
                            existing_choice.keep_video,
                        )
                        effective_keep = existing_choice.keep_audio
                    else:
                        effective_keep = False
                else:
                    # R02-T11：keep_media 持久化进快照（读-改-写增键，必须在
                    # set_permissions 整体覆盖**之后**，否则新键被丢）
                    persist_media_choice(conn, job.job_id, keep_media, keep_media)
            assert snapshot is not None  # jobs 非空则 targets 非空
            # 人类批准记录（幂等：已有覆盖该版本的批准记录则不重复登记）
            already_covered = target_capture_id is not None and all(
                approvals_mod.effective_approval(
                    conn, resource_id, scope, capture_id=target_capture_id
                )
                is not None
                for scope in scope_set
            )
            if not already_covered:
                matched_pending = None
                if channel in ("cli", "ui"):
                    target_scopes = sorted(scope_set)
                    for req in approvals_mod.list_requests(
                        conn, resource_id=resource_id, status="pending"
                    ):
                        try:
                            req_scopes = sorted(json.loads(req.scopes))
                        except (TypeError, ValueError):
                            continue
                        if req_scopes == target_scopes and req.capture_id == target_capture_id:
                            matched_pending = req
                            break
                if matched_pending is not None:
                    approvals_mod.decide(
                        conn, matched_pending.request_id, "approved", decided_by=channel
                    )
                else:
                    record = approvals_mod.create_request(
                        conn,
                        resource_id,
                        sorted(scope_set),
                        requested_by=channel,
                        note="人类通道直接批准",
                        capture_id=target_capture_id,
                    )
                    if record.status == "pending":
                        approvals_mod.decide(
                            conn, record.request_id, "approved", decided_by=channel
                        )
                conn.commit()
            approved_via = (
                "MCP 复核人类批准记录后合并"
                if channel == "mcp"
                else f"人类通道（{channel}）直接批准并登记"
            )
            return ApproveResult(
                job_id=targets[-1].job_id,
                permissions_snapshot=snapshot.to_json(),
                keep_media=effective_keep,
                next_action=(
                    "授权已记录（仅权限快照，不触发转写）；深读转写由 Phase 2 ASR 管道按此快照执行"
                ),
                note=(
                    f"{approved_via}；"
                    + (
                        "keep_media 已持久化进权限快照（R02-T11）：deep_read 执行期按此"
                        "决定媒体保留/清理"
                        if effective_keep
                        else "keep_media=False 已记录：执行期按现行政策清理本次临时媒体"
                    )
                ),
            )

    @staticmethod
    def _read_policy_disk_sig(path: Path) -> tuple[int, str] | None:
        if not path.is_file():
            return None
        import hashlib

        data = path.read_bytes()
        return (len(data), hashlib.sha256(data).hexdigest())

    def decide_approval_request(
        self,
        request_id: str,
        *,
        approve: bool,
        decided_by: str = "cli",
        note: str | None = None,
    ) -> tuple[Any, ApproveResult | None]:
        """Atomically decide an approval request and bind permissions to its exact capture."""
        from siftark.service import approvals as approvals_mod

        with self._session() as (conn, _queue):
            conn.execute("BEGIN IMMEDIATE")
            try:
                has_col = approvals_mod._has_capture_id_col(conn)
                cols = approvals_mod._select_cols(conn)
                row = conn.execute(
                    f"SELECT {cols} FROM approval_requests WHERE request_id=?",
                    (request_id,),
                ).fetchone()
                if row is None:
                    raise LookupError(f"审批请求不存在: {request_id}")
                if row["status"] != "pending":
                    raise ValueError(
                        f"审批请求 {request_id} 状态为 {row['status']}，不能再次裁决。"
                    )
                if not approve:
                    record = approvals_mod.decide(
                        conn, request_id, "denied", decided_by=decided_by, note=note
                    )
                    conn.commit()
                    return record, None

                resource_id = str(row["resource_id"])
                scopes = sorted(json.loads(row["scopes"]))
                bound_cid = row["capture_id"] if has_col else None
                bound_cid_from_fallback = False
                if bound_cid is None:
                    caps = conn.execute(
                        "SELECT capture_id, captured_at FROM captures "
                        "WHERE resource_id=? ORDER BY captured_at ASC, capture_id ASC",
                        (resource_id,),
                    ).fetchall()
                    if len(caps) == 1 and str(caps[0]["captured_at"] or "") <= str(
                        row["created_at"] or ""
                    ):
                        bound_cid = str(caps[0]["capture_id"])
                        bound_cid_from_fallback = True
                    else:
                        raise ValueError(
                            "该旧审批请求未绑定版本且无法唯一确定目标版本，请针对具体版本重新确认。"
                        )

                job_rows = conn.execute(
                    "SELECT job_id, capture_id, state, last_error, permissions FROM jobs "
                    "WHERE resource_id=? ORDER BY created_at, job_id",
                    (resource_id,),
                ).fetchall()
                real = [
                    j
                    for j in job_rows
                    if not is_duplicate_marker(JobState(j["state"]), j["last_error"])
                ]
                targets = [j for j in real if j["capture_id"] == bound_cid]
                if not targets and bound_cid_from_fallback:
                    targets = [j for j in real if j["capture_id"] is None]
                if not targets:
                    raise UnknownResource(f"资源 {resource_id} 的版本 {bound_cid} 没有可授权的任务")

                record = approvals_mod.decide(
                    conn, request_id, "approved", decided_by=decided_by, note=note
                )
                stamp = _utc_now_iso()
                snapshot = None
                last_keep_media = False
                for job in targets:
                    raw_perms = job["permissions"]
                    existing_choice = read_media_choice(raw_perms)
                    existing_doc = json.loads(raw_perms)
                    merged_approvals: dict[str, bool] = {
                        k: True
                        for k in ("asr", "vision", "cloud_processing")
                        if existing_doc.get(k) is True
                    }
                    for scope in scopes:
                        merged_approvals[scope] = True
                    snapshot = self.engine.effective_permissions(merged_approvals)
                    updated_doc = {**existing_doc, **snapshot.to_json()}
                    if existing_choice is not None:
                        updated_doc[KEEP_MEDIA_KEY] = {
                            "keep_audio": existing_choice.keep_audio,
                            "keep_video": existing_choice.keep_video,
                        }
                        last_keep_media = bool(existing_choice.keep_audio)
                    else:
                        last_keep_media = False
                    conn.execute(
                        "UPDATE jobs SET permissions=?, updated_at=? WHERE job_id=?",
                        (json.dumps(updated_doc, ensure_ascii=False), stamp, job["job_id"]),
                    )
                assert snapshot is not None
                conn.commit()
                return (
                    record,
                    ApproveResult(
                        job_id=targets[-1]["job_id"],
                        permissions_snapshot=snapshot.to_json(),
                        keep_media=last_keep_media,
                        next_action=(
                            "授权已记录（仅权限快照，不触发转写）；"
                            "深读转写由 Phase 2 ASR 管道按此快照执行"
                        ),
                        note=f"人类通道（{decided_by}）裁决批准并绑定版本",
                        status="approved",
                        request_id=record.request_id,
                    ),
                )
            except BaseException:
                conn.rollback()
                raise

    # ----------------------------------------------------------------- deep_read

    def _deep_media_fetcher(
        self,
        conn: sqlite3.Connection,
        resource_id: str,
        *,
        capture_id: str | None = None,
    ) -> Path | None:
        """Delegate authorized ASR audio gap fetch to the platform plugin if registered."""
        row = conn.execute(
            "SELECT platform FROM resources WHERE resource_id = ?", (resource_id,)
        ).fetchone()
        if row is None:
            return None
        plugin = get_platform_plugin(row["platform"])
        if plugin is None or plugin.ensure_asr_media is None:
            return None
        return plugin.ensure_asr_media(
            conn,
            resource_id,
            library_root=self.cfg.library_root,
            policy=self.policy,
            capture_id=capture_id,
            temporary=False,
            runner=self.bili_runner,
        )

    def _vision_media_fetcher(
        self,
        conn: sqlite3.Connection,
        resource_id: str,
        *,
        capture_id: str | None = None,
    ) -> Path | None:
        """Delegate authorized vision video fetch to the platform plugin if registered."""
        row = conn.execute(
            "SELECT platform FROM resources WHERE resource_id = ?", (resource_id,)
        ).fetchone()
        if row is None:
            return None
        plugin = get_platform_plugin(row["platform"])
        if plugin is None or plugin.ensure_vision_media is None:
            return None
        return plugin.ensure_vision_media(
            conn,
            resource_id,
            library_root=self.cfg.library_root,
            policy=self.policy,
            capture_id=capture_id,
        )

    def deep_read(
        self,
        resource_id: str,
        *,
        provider: AsrProvider | None = None,
        capture_id: str | None = None,
        job_id: str | None = None,
        preflight_check=None,
        commit_guard=None,
        finalize_in_tx=None,
        progress_cb=None,
        temporary_audio: bool = False,
        allow_audio_fetch: bool = True,
        max_duration_s: float | None = None,
        duration_check=None,
        local_only: bool = False,
    ) -> DeepReadOutcome:
        """深读编排（P2-A3 + 2026-10-05 媒体缺口闭合）：对 awaiting_deep_read
        的活跃 job 跑统一后处理。

        授权前提：job 的权限快照须已批 asr（``approve`` 写入）——快照未批
        则 :class:`~siftark.policy.PermissionDenied` 且转写调用零次，
        job 保持 awaiting_deep_read（G1-2 语义）。provider 默认
        ``OmlxAsrProvider(policy)``（transport 透传，测试可注入 MockTransport），
        也可显式传入任何 AsrProvider 实现。

        媒体缺口补取：资源无登记媒体时按平台分发取媒体（当前 bilibili →
        yt-dlp 拉最佳音频轨）——只在授权执行期发生（授权经济，铁律 1 的
        下载面），下载失败如实落旁路态（不包装成 needs_file）。

        :raises UnknownResource: 资源不存在
        :raises ValueError: 资源存在但没有 awaiting_deep_read 的活跃 job
            （先 capture/import-video 停靠授权门）
        :raises siftark.asr.AsrError: 默认 provider 构造被网络闸门拒绝
            （端点不在 local_model 白名单，fail-closed）
        :raises siftark.policy.PermissionDenied: 权限快照未批 asr
        :raises siftark.jobs.IllegalTransition: 活跃 job 状态竞争变化
        """
        omlx_asr_cls = _resolve_lazy("OmlxAsrProvider")
        run_deep_read_fn = _resolve_lazy("run_deep_read")

        restore_preflight = False
        if provider is None:
            provider = omlx_asr_cls(
                self.policy,
                transport=self.transport,
                local_only=local_only,
                preflight_check=preflight_check,
            )
        elif (
            isinstance(provider, omlx_asr_cls)
            and getattr(provider, "_preflight_check", None) is None
            and preflight_check is not None
        ):
            provider._preflight_check = preflight_check
            restore_preflight = True
        # Short preflight session: resolve job & capture, then release WriteCoordinator
        # BEFORE long ffmpeg/ASR I/O.
        with self._session() as (conn, queue):
            if job_id is not None:
                job = queue.get(job_id)
                if job is None or job.resource_id != resource_id:
                    raise UnknownResource(f"任务不存在或不属于资源: {resource_id}")
            else:
                jobs = queue.get_by_resource(resource_id)
                if not jobs:
                    raise UnknownResource(f"资源不存在: {resource_id}")
                candidates = [
                    candidate
                    for candidate in jobs
                    if candidate.state is JobState.AWAITING_DEEP_READ
                    and (capture_id is None or candidate.capture_id == capture_id)
                ]
                if not candidates:
                    msg = (
                        f"资源 {resource_id} 没有 awaiting_deep_read 的活跃 job"
                        "（深读须先经 capture/import-video 停靠授权门并 approve asr）"
                    )
                    raise ValueError(msg)
                job = candidates[-1]  # 最新一条待深读 job
            bound_cid = job.capture_id or capture_id
            if bound_cid is None:
                latest_cap = conn.execute(
                    "SELECT capture_id FROM captures WHERE resource_id = ? "
                    "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                    (resource_id,),
                ).fetchone()
                bound_cid = str(latest_cap["capture_id"]) if latest_cap is not None else None
            target_job_id = job.job_id

        def _temp_fetcher(
            inner_conn: sqlite3.Connection, rid: str, work_dir: Path
        ) -> Path | None:
            row = inner_conn.execute(
                "SELECT platform FROM resources WHERE resource_id = ?", (rid,)
            ).fetchone()
            if row is None:
                return None
            plugin = get_platform_plugin(row["platform"])
            if plugin is None or plugin.ensure_asr_media is None:
                return None
            return plugin.ensure_asr_media(
                inner_conn,
                rid,
                library_root=self.cfg.library_root,
                policy=self.policy,
                work_dir=work_dir,
                temporary=True,
                runner=self.bili_runner,
            )

        try:
            with self._short_session() as (conn, queue):
                return run_deep_read_fn(
                    conn,
                    queue,
                    target_job_id,
                    library_root=self.cfg.library_root,
                    policy=self.policy,
                    provider=provider,
                    resource_id=resource_id,
                    capture_id=bound_cid,
                    media_fetcher=(
                        (lambda c, rid: self._deep_media_fetcher(c, rid, capture_id=bound_cid))
                        if (allow_audio_fetch and not temporary_audio and preflight_check is None)
                        else None
                    ),
                    temp_media_fetcher=(
                        _temp_fetcher
                        if (allow_audio_fetch and (temporary_audio or preflight_check is not None))
                        else None
                    ),
                    preflight_check=preflight_check,
                    commit_guard=commit_guard,
                    finalize_in_tx=finalize_in_tx,
                    progress_cb=progress_cb,
                    temporary_audio=temporary_audio,
                    max_duration_s=max_duration_s,
                    duration_check=duration_check,
                )
        finally:
            if restore_preflight and isinstance(provider, omlx_asr_cls):
                provider._preflight_check = None

    # ------------------------------------------------------------- vision_sample

    def vision_sample(
        self,
        resource_id: str,
        *,
        capture_id: str | None = None,
        provider: DeepSeekVisionProvider | None = None,
        strategy: UniformStrategy | None = None,
    ) -> VisionSampleResult:
        """授权视觉抽帧入库（R02-S02）：抽样抽帧 → OCR → documents 可检索。

        job 模型：``kind='vision'``（DDL 枚举值），活跃 job 复用、否则新建
        queued 并继承该资源最近真实 job 的权限快照（approve 写过的授权不
        丢失）。**双闸门在管道入口**（vision scope + 云 provider 的
        cloud_processing）：未授权 → :class:`PermissionDenied` 且 provider
        零调用、job 停留 queued（waiting_auth，T10 同款语义）。

        provider 默认 ``DeepSeekVisionProvider(policy)``——policy.llm 未配
        deepseek 时构造期 VisionError 如实上抛（P09 纪律：绝不本地↔云端
        互相兜底）。**抽样非逐帧完整理解**（strategy 缺省均匀 6 帧）。

        :raises UnknownResource: 资源不存在
        :raises siftark.vision.VisionError: 默认 provider 构造被闸门拒绝
        :raises siftark.policy.PermissionDenied: 快照未批 vision /
            cloud_processing（先 ``approve --scopes vision``）
        :raises siftark.jobs.IllegalTransition: 活跃视觉 job 状态竞争
        """
        vision_provider_cls = _resolve_lazy("DeepSeekVisionProvider")
        ensure_vision_job_fn = _resolve_lazy("ensure_vision_job")
        run_vision_sampling_fn = _resolve_lazy("run_vision_sampling")

        # Short preflight session: validate resource, ensure job, release WriteCoordinator
        # BEFORE long ffmpeg frame extraction and VLM HTTP calls.
        with self._session() as (conn, queue):
            jobs = queue.get_by_resource(resource_id)
            if not jobs:
                raise UnknownResource(f"资源不存在: {resource_id}")
            if provider is None:
                # 资源校验之后才构造（未知资源优先如实报 UnknownResource，
                # 而不是被 provider 构造错误抢先；policy.llm 未配时 VisionError
                # 如实上抛——P09 纪律：绝不本地↔云端互相兜底）
                provider = vision_provider_cls(self.policy, transport=self.transport)
            job_id = ensure_vision_job_fn(
                conn,
                queue,
                resource_id,
                default_permissions=json.dumps(self.engine.effective_permissions(None).to_json()),
                capture_id=capture_id,
            )
            vision_job = queue.get(job_id)
            bound_cid = (vision_job.capture_id if vision_job is not None else None) or capture_id
            if bound_cid is None:
                latest_cap = conn.execute(
                    "SELECT capture_id FROM captures WHERE resource_id = ? "
                    "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                    (resource_id,),
                ).fetchone()
                bound_cid = str(latest_cap["capture_id"]) if latest_cap is not None else None

        with self._short_session() as (conn, queue):
            return run_vision_sampling_fn(
                conn,
                queue,
                job_id,
                library_root=self.cfg.library_root,
                policy=self.policy,
                provider=provider,
                resource_id=resource_id,
                strategy=strategy,
                media_fetcher=(
                    lambda c, rid: self._vision_media_fetcher(c, rid, capture_id=bound_cid)
                ),
            )

    # ---------------------------------------------------------------- summarize

    def _check_agent_cloud_permission(self, provider=None) -> None:
        """A settings revocation stops the next request in an in-flight run."""
        if provider is None:
            is_local = self._llm_is_local(self.policy)
        else:
            from siftark.summarize.llm import provider_is_local_loopback

            is_local = provider_is_local_loopback(provider, self.policy)
        if not (self.policy.permissions_default.cloud_processing or is_local):
            from siftark.agent.model import AgentModelError

            raise AgentModelError("cloud_not_allowed", "你已关闭 AI 处理，后续请求已停止。")

    def bind_llm_usage(
        self,
        provider,
        *,
        purpose: str,
        run_id: str | None = None,
        job_id: str | None = None,
    ) -> None:
        """Attach local metadata accounting only to real HTTP providers."""
        from siftark.summarize.llm import OmlxLlmProvider
        from siftark.usage.ledger import UsageRecorder

        if isinstance(provider, (DeepSeekLlmProvider, OmlxLlmProvider)):
            lease = self._write_coord.current_lease

            @contextmanager
            def usage_connection():
                with self._write_coord.session_guard(lease=lease):
                    connection = self._open_catalog()
                    try:
                        yield connection
                    finally:
                        connection.close()

            provider.usage_recorder = UsageRecorder(
                usage_connection,
                purpose=purpose,
                run_id=run_id,
                job_id=job_id,
            )

    def _summarize_cost_recorder(
        self,
        conn: sqlite3.Connection,
        queue: JobQueue,
        resource_id: str,
        *,
        cloud: bool = False,
        provider=None,
    ) -> Callable[[int], None] | None:
        """摘要计费落账回调（R03-T10 接线）：累计到资源最近一条
        summarize job 的 ``jobs.cost_calls``（T02 record_cost，事务安全；
        含失败/作废路径的已发生调用）。无 job 行（未过阶段登记的直调）
        返回 None——计数仍进 ``Outcome.cost_calls``，展示面不丢。"""
        s = "SELECT job_id FROM jobs WHERE resource_id=? AND kind='summarize' ORDER BY created_at DESC, job_id DESC LIMIT 1"  # noqa: E501
        row = conn.execute(s, (resource_id,)).fetchone()
        if row is None and not cloud:
            return None

        def record(n: int) -> None:
            if cloud:
                self._check_agent_cloud_permission(provider)
            if row is not None:
                queue.record_cost(row["job_id"], n)

        return record

    def summarize(
        self,
        resource_id: str,
        *,
        provider: LlmProvider | None = None,
    ) -> SummarizeResult:
        """摘要编排（P2-S1）：对 completed 资源的最新 documents span 跑摘要管道。

        前提：资源已有 completed 的 job（获取/深读收口）；有没有可摘要的
        转写由管道判定（无 span → Outcome(no_transcript)，不是异常）。
        provider 默认走 :func:`default_llm_provider`（P09：policy.llm 配了
        deepseek → 云端 + permissions_default 派生的 cloud_processing 快照；
        缺块 → 本地 oMLX，D7 无授权闸门；测试可注入任何 LlmProvider 实现）。
        永不本地↔云端互相兜底（用户决定 2026-10-05）。

        :raises UnknownResource: 资源不存在
        :raises ValueError: 资源尚无 completed 的 job（先 capture/deep-read）
        :raises siftark.summarize.LlmError: 默认 provider 构造被网络
            闸门拒绝（fail-closed）
        :raises PermissionDenied: 云端 provider 且 cloud_processing 未授权
        """
        if provider is None:
            provider = default_llm_provider(self.policy, transport=self.transport)
        # 云端 provider（无论谁构造）一律包 cloud_processing 快照——CLI 曾
        # 显式传 provider 绕过包裹（live 教训）；本地 provider 不需要
        from siftark.summarize.llm import provider_is_local_loopback

        if isinstance(provider, DeepSeekLlmProvider) and not provider_is_local_loopback(
            provider, self.policy
        ):
            snapshot_cm = permission_scope(
                PermissionSnapshot(
                    asr=self.policy.permissions_default.asr,
                    vision=self.policy.permissions_default.vision,
                    cloud_processing=self.policy.permissions_default.cloud_processing,
                )
            )
        else:
            snapshot_cm = nullcontext(None)
        # Short preflight session: verify resource + completed job + usage job ID,
        # then release WriteCoordinator BEFORE long LLM HTTP requests.
        with self._session() as (conn, _queue):
            row = conn.execute(
                "SELECT 1 FROM resources WHERE resource_id = ?", (resource_id,)
            ).fetchone()
            if row is None:
                raise UnknownResource(f"资源不存在: {resource_id}")
            done = conn.execute(
                "SELECT 1 FROM jobs WHERE resource_id = ? AND state = 'completed' LIMIT 1",
                (resource_id,),
            ).fetchone()
            if done is None:
                msg = (
                    f"资源 {resource_id} 尚无完成任务（摘要只对 completed 的资源做；"
                    "先 capture / deep-read 到收口）"
                )
                raise ValueError(msg)
            usage_job = conn.execute(
                "SELECT job_id FROM jobs WHERE resource_id=? AND kind='summarize' "
                "ORDER BY created_at DESC, job_id DESC LIMIT 1",
                (resource_id,),
            ).fetchone()
            usage_job_id = usage_job["job_id"] if usage_job else None

        with snapshot_cm, self._short_session() as (conn, queue):
            self.bind_llm_usage(provider, purpose="summary", job_id=usage_job_id)
            outcome = summarize_resource(
                conn,
                library_root=self.cfg.library_root,
                policy=self.policy,
                provider=provider,
                resource_id=resource_id,
                # R03-T10 接线：单批+整合+复核=3 次计费（契约 §8 上限）；
                # 复核开关走 policy.llm（缺省开）；计费落 jobs.cost_calls
                # （T02 record_cost；找不到 summarize job 则不落账——计数
                # 仍进 Outcome.cost_calls，展示面不丢）
                max_span_chars_per_call=60_000,
                semantic_review=(
                    True
                    if self.policy.llm is None
                    else getattr(self.policy.llm, "semantic_review", True)
                ),
                cost_recorder=self._summarize_cost_recorder(
                    conn,
                    queue,
                    resource_id,
                    cloud=isinstance(provider, DeepSeekLlmProvider),
                    provider=provider,
                ),
            )
            return SummarizeResult(
                resource_id=resource_id,
                outcome=outcome,
                next_action=summarize_next_action(outcome),
            )

    # --------------------------------------------------- R02-T08 三动作挂接

    def _fetch_executor(self):
        """retry/refetch 的平台分派闭包：按 resources.platform 重跑与
        capture_url 相同的管道（复用各 _run_*_capture runner，特殊文案
        分支不需要——actions 层按落库终态出信封）。返回 CaptureOutcome
        （FetchExecutor 契约；R02-S01 修复：原实现各分支不 return，执行
        后 _envelope_after_execution 取 outcome.capture_id 必崩——此前
        服务级测试全部注入自定义 executor，未暴露该缺口）。"""

        def executor(conn, queue, job_id, resource_id, *, expected_owner: str | None = None):
            row = conn.execute(
                "SELECT platform, native_id, part_id FROM resources WHERE resource_id = ?",
                (resource_id,),
            ).fetchone()
            if row is None:
                msg = f"资源不存在: {resource_id}"
                raise UnknownResource(msg)
            cap = conn.execute(
                "SELECT submitted_url FROM captures WHERE resource_id = ?"
                " ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                (resource_id,),
            ).fetchone()
            key = CanonicalIdentity(
                platform=row["platform"],
                native_id=row["native_id"],
                part_id=row["part_id"],
                extra={},
            )
            if cap is not None and cap["submitted_url"]:
                submitted = str(cap["submitted_url"])
            else:
                submitted = canonical_source_url(str(row["native_id"]), key)
            identity = UrlIdentity(
                submitted_url=submitted,
                resolved_page_url=None,
                identity=key,
            )
            platform = row["platform"]
            if platform == "web":
                return self._run_web_capture(job_id, identity)
            if platform == "youtube":
                return self._run_youtube_capture(
                    job_id, identity, expected_owner=expected_owner
                )
            plugin = get_platform_plugin(platform)
            if plugin is not None and plugin.capture is not None:
                return _invoke_plugin_capture(
                    plugin.capture,
                    self,
                    job_id,
                    identity,
                    expected_owner=expected_owner,
                )
            queue.transition(
                job_id,
                JobState.NEEDS_CLIENT,
                error_category="needs_client",
                expected_owner=expected_owner,
            )
            return CaptureOutcome(
                job_id=job_id,
                resource_id=resource_id,
                capture_id=None,
                state=JobState.NEEDS_CLIENT,
                coverage_mode=None,
                capture_dir=None,
                error_category="needs_client",
            )

        return executor

    def retry_resource(self, resource_id: str) -> ActionResult:
        """R02-T08 retry：对最新失败尝试重试（契约 §2.4）。

        R2-02：图片资源例外——重试动作是**本地**补发布资源清单（发布
        失败的恢复），不走不支持的远程抓取分派（needs_client 死路），
        也不要求用户再导一次图。
        """
        from siftark.service.actions import retry as actions_retry

        with self._session() as (conn, queue):
            img_sql = "SELECT platform FROM resources WHERE resource_id=?"
            row = conn.execute(img_sql, (resource_id,)).fetchone()
            if row is not None and row["platform"] == "image":
                return self._local_files().images.retry(conn, queue, resource_id)
            return actions_retry(
                conn,
                queue,
                resource_id,
                executor=self._fetch_executor(),
                library_root=self.cfg.library_root,
            )

    def refetch(self, resource_id: str) -> ActionResult:
        """R02-T08 refetch：同资源创建新 capture（旧 capture/原件不动）。"""
        from siftark.service.actions import refetch as actions_refetch

        with self._session() as (conn, queue):
            return actions_refetch(
                conn,
                queue,
                resource_id,
                executor=self._fetch_executor(),
                library_root=self.cfg.library_root,
            )

    def regenerate_summary(
        self,
        capture_id: str,
        *,
        fresh: bool = False,
        auto: bool = False,
        claim_job_id: str | None = None,
        claim_owner: str | None = None,
        lease_lost: object | None = None,
    ) -> ActionResult:
        """R02-T08 regenerate：只影响该 capture 的派生摘要（fresh=受控
        代际绕过一次；auto=受预算的自动路径，T10 用）。云端授权包裹与
        summarize() 同款（不绕过，P09 教训）。"""
        from siftark.summarize.llm import provider_is_local_loopback

        # Enforce persisted job-level local-only scope BEFORE constructing the
        # provider (avoids DNS lookups or HTTP clients for cloud endpoints).
        job_cloud_denied = False
        denied_resource_id: str | None = None
        if claim_job_id is not None:
            with self._session() as (perm_conn, _queue):
                perm_row = perm_conn.execute(
                    "SELECT resource_id, permissions FROM jobs WHERE job_id=?",
                    (claim_job_id,),
                ).fetchone()
            if perm_row is not None and perm_row["permissions"]:
                try:
                    job_perms = json.loads(perm_row["permissions"])
                except (TypeError, ValueError):
                    job_perms = None
                if isinstance(job_perms, dict) and job_perms.get("cloud_processing") is False:
                    job_cloud_denied = True
                    denied_resource_id = perm_row["resource_id"]
                    if not self._llm_is_local(self.policy):
                        return ActionResult(
                            ok=False,
                            action_status=ActionStatus.REJECTED,
                            message="该摘要任务仅限本地模型处理，当前配置为云端模型，已停止外发。",
                            next_action="请切回本机模型，或在确认后手动重新发起摘要。",
                            resource_id=denied_resource_id,
                            capture_id=capture_id,
                            job_id=claim_job_id,
                            error_category="cloud_not_allowed",
                        )

        provider = default_llm_provider(self.policy, transport=self.transport)
        is_local_provider = provider_is_local_loopback(provider, self.policy)
        if job_cloud_denied and not is_local_provider:
            return ActionResult(
                ok=False,
                action_status=ActionStatus.REJECTED,
                message="该摘要任务仅限本地模型处理，当前配置为云端模型，已停止外发。",
                next_action="请切回本机模型，或在确认后手动重新发起摘要。",
                resource_id=denied_resource_id,
                capture_id=capture_id,
                job_id=claim_job_id,
                error_category="cloud_not_allowed",
            )
        if isinstance(provider, DeepSeekLlmProvider) and not is_local_provider:
            snapshot_cm = permission_scope(
                PermissionSnapshot(
                    asr=self.policy.permissions_default.asr,
                    vision=self.policy.permissions_default.vision,
                    cloud_processing=self.policy.permissions_default.cloud_processing,
                )
            )
        else:
            snapshot_cm = nullcontext(None)
        if claim_job_id is not None:
            usage_job_id: str | None = claim_job_id
        else:
            with self._session() as (conn, _queue):
                usage_job = conn.execute(
                    "SELECT job_id FROM jobs WHERE capture_id=? AND kind='summarize' "
                    "ORDER BY created_at DESC, job_id DESC LIMIT 1",
                    (capture_id,),
                ).fetchone()
                usage_job_id = usage_job["job_id"] if usage_job else None
        with snapshot_cm, self._short_session() as (conn, _queue):
            self.bind_llm_usage(provider, purpose="summary", job_id=usage_job_id)
            return actions_regenerate(
                conn,
                library_root=self.cfg.library_root,
                capture_id=capture_id,
                provider=provider,
                policy=self.policy,
                fresh=fresh,
                auto=auto,
                request_gate=lambda: self._check_agent_cloud_permission(provider),
                claim_job_id=claim_job_id,
                claim_owner=claim_owner,
                lease_lost=lease_lost,
            )

    # ------------------------------------------------------------------- search

    def search(
        self,
        query: str,
        filters: Mapping[str, str] | None = None,
        *,
        include_history: bool = False,
        exclude_removed: bool = True,
        scope=None,
        cursor: str | None = None,
        limit: int | None = None,
        keyword_only: bool = False,
    ) -> SearchOutcome:
        """检索（P3-2 关键词三通道 + P3-4 混合融合）。

        - ``keyword_only=True`` 供即时搜索使用，跳过向量模型，不影响其他检索调用。
        - ``embedder`` 未注入（默认）：走 :func:`search_keyword` 纯关键词
          路径——mode/score/契约与 P3-2 **逐字不变**（既有调用方零感知）；
        - ``embedder`` 已注入：走 :func:`search_hybrid` 混合路径——查询分类
          （precise：关键词命中优先；semantic：RRF k=60 融合），mode 变为
          ``hybrid_precise(<kw_mode>)`` / ``hybrid_semantic(<kw_mode>)``；
          向量通道不可用时透明降级 keyword_only（mode 注记，不炸）。

        契约层职责不变：空查询 ValueError；filters 白名单校验在引擎内；
        片段 ≤200 字符窗口（D7）；每资源最多 3 段、总上限 50（融合后裁）；
        total = 截断前命中总数。score 口径见引擎模块 docstring（不冒充
        语义相似度；final_score 跨查询不可比——service 层只透出 score）。

        R02-T13：``exclude_removed=True``（默认）后滤软移除资源——软移除是
        用户动作（收藏页可见、可恢复），检索默认不可见；total 按本页可见
        命中中的移除数扣减（超出 50 上限之外的移除命中不可见，total 为
        上界近似；传 False 可关）。
        """
        needle = (query or "").strip()
        if not needle:
            msg = "search query 不能为空"
            raise ValueError(msg)
        # R03-T08 接线：统一出口（候选生成前过滤——V13 反例的服务层根因
        # 即原「引擎取前 50 → 后滤移除」路径；软移除/当前集合/topic 等范围
        # 全部前置）。旧 filters/include_history/exclude_removed 经
        # scope_from_legacy 兼容映射（报错口径不变）；显式 scope 直传。
        from siftark.search.retrieval import search_scoped
        from siftark.search.scope import scope_from_legacy

        effective_scope = (
            scope
            if scope is not None
            else scope_from_legacy(
                filters, include_history=include_history, exclude_removed=exclude_removed
            )
        )
        kwargs: dict = {}
        if limit is not None:
            kwargs["limit"] = limit
        else:
            kwargs["limit"] = MAX_TOTAL_HITS  # 既有调用方页大小兼容（契约 20 默认在 MCP/CLI 层）
        with self.search_connection() as conn:
            outcome = search_scoped(
                conn,
                needle,
                effective_scope,
                embedder=None if keyword_only else self.embedder,
                cursor=cursor,
                **kwargs,
            )
        kept = tuple(
            SearchHit(
                resource_id=hit.resource_id,
                title=hit.title,
                doc_id=hit.doc_id,
                capture_id=hit.capture_id,
                snippet=hit.snippet,
                score=hit.score,
                coverage=hit.coverage,
                origin=hit.origin,
                channel=hit.channel,
                locator=hit.locator,
            )
            for hit in outcome.hits
        )
        return SearchOutcome(
            hits=kept,
            total=outcome.total,
            mode=outcome.mode,
            next_cursor=outcome.next_cursor,
            consistency=outcome.consistency,
        )

    # ----------------------------------------------------------------- read_span

    def read_span(self, doc_id: str) -> SpanDetail | None:
        """读单个检索单元（文章段落 / 视频时间片段）；不存在返回 None。

        R03-T11 起走 reader_nav.span_detail：返回 SpanResult 超集（含
        section/anchor/origin/kind/meta/end_ms/timecode_precision 与
        current/revision/version_note 历史标注——历史 doc_id 读到旧一代文本
        时 current=False 并带 revision）。doc_id 不存在的既有契约保持返回
        None（CLI/MCP 兼容；LookupError 分类消息含 id 前缀脱敏，仅在直接调
        reader_nav 时可见）。

        D7：云辅助模式下正文只经此通道按需暴露（单 span，不吐整篇）。
        """
        with self._session() as (conn, _queue):
            try:
                return _reader_span_detail(conn, doc_id)
            except LookupError:
                return None

    # ---------------------------------------------------------------------- ask

    def ask(
        self,
        question: str,
        *,
        embedder: EmbeddingProvider | None = None,
        llm: LlmProvider | None = None,
        scope: SearchScope | None = None,
    ) -> AskOutcome:
        """引用式问答（P3-5）：search → read_source_span 证据包 → 回答附引用。

        连接管理同 search（短生命周期连接）。管道本体在
        :func:`siftark.qa.answer.ask_library`，本方法只做两件事：

        - ``embedder``：None → 沿用构造服务时注入的 ``self.embedder``
          （也未注入则纯关键词检索）；显式传入则覆盖（测试注入口）；
        - ``scope``（R03-T20）：限定检索/证据范围（如专题维度）；None →
          SearchScope 默认（V27 专题问答与检索同范围出口）；
        - ``llm``：None → **尝试默认构造**（P09 起走 ``default_llm_provider``：
          policy.llm 配了 deepseek → 云端，缺块 → 本地 oMLX，
          白名单 fail-fast，CLI/MCP 的默认体验完整）；构造失败（如端点
          配错非回环/不在白名单 → LlmError）**降级证据包模式**，不炸问答
          ——mode 注记 ``; llm=degraded(<类别>)``。运行期 LLM 调用失败由
          管道捕获，同样降级为证据包（AskOutcome.error_category 如实报类别）。

        零联网铁律（§10.3）：问答只查本地库，代码层无任何联网补答路径。

        :raises ValueError: 问题为空（口径同 search）
        """
        needle = (question or "").strip()
        if not needle:
            msg = "ask question 不能为空"
            raise ValueError(msg)
        effective_embedder = embedder if embedder is not None else self.embedder
        llm_note: str | None = None
        ask_scope: object = nullcontext(None)
        if llm is None:
            try:
                llm = default_llm_provider(self.policy, transport=self.transport)
                if isinstance(llm, DeepSeekLlmProvider):
                    if self._llm_is_local(self.policy):
                        llm_note = "default(local_openai)"
                    elif not self.policy.permissions_default.cloud_processing:
                        # 未授权即降级（与构造失败同语义），不进入调用
                        llm = None
                        llm_note = "degraded(cloud_processing not granted)"
                    else:
                        llm_note = f"default({llm.provider_name})"
                        ask_scope = permission_scope(
                            PermissionSnapshot(
                                asr=self.policy.permissions_default.asr,
                                vision=self.policy.permissions_default.vision,
                                cloud_processing=True,
                            )
                        )
                else:
                    llm_note = "default(omlx)"
            except LlmError as exc:
                # 构造即 fail-fast（端点非回环/不在 local_model 白名单）：
                # 如实降级为证据包模式，mode 注明——绝不冒充已生成回答
                llm = None
                llm_note = f"degraded({exc.category})"
        with ask_scope, self.search_connection() as conn:
            self.bind_llm_usage(llm, purpose="qa")
            outcome = ask_library(conn, needle, embedder=effective_embedder, llm=llm, scope=scope)
        if llm_note is not None:
            outcome = replace(outcome, mode=f"{outcome.mode or '-'}; llm={llm_note}")
        return outcome

    # ----------------------------------------------------------------- snapshot

    def snapshot(
        self,
        resource_id: str,
        *,
        chrome_bin: str | None = None,
        cwebp_bin: str = "cwebp",
    ) -> dict[str, Any]:
        """对资源**最新 capture** 的页面渲染快照截图并入库（P1-T10）。

        管道：无头 Chrome 渲染 → cwebp 无损 → 政策红线（500KB/1600px 从
        policy 的 snapshot 节读，不硬编码）→ 经 CaptureWriter 写入该
        capture 的 screenshots/ 子目录（T6 备忘：artifacts[].path 保持
        ``captures/<cid>/`` 前缀，写入统一走 CaptureWriter 保证一致）→
        catalog artifacts 行 + resource 级 manifest 增补。

        - 渲染 URL：最新 capture 的 resolved_page_url，无则 submitted_url，
          再无则 canonical（web 平台 resources.native_id）；
        - manifest 已存在 → 重写 resource 级 manifest 增补 screenshot 项
          （其余字段从现有 manifest 读回）；manifest 不存在（回填资源无
          资料包）→ 只登记 catalog artifacts 行 + 返回路径，不造资料包；
        - 网络闸门在渲染之前（内网/回环拒绝 → SnapshotError(policy_refused)）。

        :param chrome_bin: Chrome 可执行文件（默认 snapshot.render 的 macOS 位置）
        :param cwebp_bin: cwebp 可执行文件（默认 PATH 上的 ``cwebp``）
        :raises UnknownResource: 资源不存在
        :raises ValueError: 资源存在但尚无任何 capture（无可渲染 URL）
        :raises siftark.snapshot.SnapshotError: 渲染/编码失败、闸门拒绝
        :raises siftark.objects.ArtifactExistsError: 同日快照已存在（不覆盖）
        """
        with self._session() as (conn, _queue):
            resource = conn.execute(
                "SELECT platform, native_id FROM resources WHERE resource_id=?",
                (resource_id,),
            ).fetchone()
            if resource is None:
                raise UnknownResource(f"资源不存在: {resource_id}")
            capture = conn.execute(
                "SELECT capture_id, resolved_page_url, submitted_url FROM captures "
                "WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                (resource_id,),
            ).fetchone()
            if capture is None:
                msg = "该资源尚无 capture，没有可渲染的页面 URL（先 capture）"
                raise ValueError(msg)
            capture_id: str = capture["capture_id"]
            render_url = (
                capture["resolved_page_url"] or capture["submitted_url"] or resource["native_id"]
            )
            # R02-T02：文件直链不进浏览器快照（铁律 2——文件只登记，渲染
            # 无意义且会拉起无头 Chrome 消费资源）。URL 后缀 + 资源登记的
            # content_type 双判（审查 P2：无后缀文件经 content_type 兜住）
            content_row = conn.execute(
                "SELECT content_type FROM resources WHERE resource_id = ?",
                (resource_id,),
            ).fetchone()
            is_file_resource = content_row is not None and content_row["content_type"] == "file"
            if is_file_link_url(render_url) or is_file_resource:
                msg = f"文件直链不渲染快照（仅登记）: {render_url}"
                raise ValueError(msg)
            guard = NetworkGuard(self.policy)
            # 管道在系统临时目录产出（临时文件由管道自清理），最终字节经
            # CaptureWriter 写入库——库内不出现绕过 writer 的文件
            with tempfile.TemporaryDirectory(prefix="clip-snapshot-") as tmpdir:
                try:
                    result = take_snapshot(
                        render_url,
                        Path(tmpdir),
                        policy=self.policy,
                        guard=guard,
                        chrome_bin=chrome_bin,
                        cwebp_bin=cwebp_bin,
                    )
                except NetworkForbidden as exc:
                    # 闸门拒绝是政策决定：脱敏包装（policy_refused），URL 不外泄
                    raise SnapshotError("policy_refused") from exc
                webp_bytes = (Path(tmpdir) / result.webp_path).read_bytes()

            writer = CaptureWriter(self.cfg.library_root, resource_id, capture_id)
            record = writer.write_artifact(
                kind="screenshot",
                filename=result.webp_path.name,
                data=webp_bytes,
                mime="image/webp",
                subdir="screenshots",
            )
            manifest_path = writer.manifest_path
            if manifest_path.is_file():
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["artifacts"].append(asdict(record))
                writer.write_manifest(manifest)
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    new_ulid(),
                    capture_id,
                    record.kind,
                    record.path,
                    record.mime,
                    record.bytes,
                    record.sha256,
                ),
            )
            conn.commit()
            return {
                "resource_id": resource_id,
                "capture_id": capture_id,
                "path": record.path,
                "bytes": record.bytes,
                "downsampled": result.downsampled,
            }

    # ------------------------------------------------------------- html_report

    def html_report(self) -> Path:
        """生成 HTML 状态报告页（P1-T11）：薄接线到 reporting.html_report。

        实现全部在 :mod:`siftark.reporting`（徽标/转义/原子写）；本方法
        只开一个短生命周期 catalog 连接并传库根（写入 exports/status.html）。
        import 放函数内：reporting 顶层复用本模块的 next_action_text，
        顶层互导会成环。
        """
        from siftark.reporting import html_report as reporting_html_report

        # R02-T19：受备份窗协调的连接（原 _connect 裸连绕过写入暂停窗）
        with self.catalog_connection() as conn:
            return reporting_html_report(conn, self.cfg.library_root)
