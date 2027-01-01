"""库一致性备份与恢复（R02-T19）。

修复旧「checkpoint 后直接复制」（drill/backup.py，P1-T12）在桌面并发写
场景的前提：本模块实现**受协调的写入暂停与快照**——

1. :class:`WriteCoordinator`：service 层的写入暂停协调器。备份窗开启后
   新的 catalog 会话（``ClipService._session`` 与 webui 的
   ``catalog_connection``）在入口等待，窗开启方等待已在飞（in-flight）
   会话退出（条件变量，上限 ``drain_timeout``，超时如实失败）；
2. :func:`create_backup`：窗内先用 SQLite 在线 backup API
   （``sqlite3.Connection.backup``）快照 catalog.sqlite，再复制文件资产
   （articles/ assets/ objects/ + articles.md sites.md 及订阅清单），逐文件 sha256
   记 manifest.json——数据库与文件对应同一可恢复状态（同一窗内静止快照）。

内容白名单（个人笔记/标签/状态/进度/旧文章/所有 capture/保留媒体都在
catalog + objects/articles/assets 里）；**排除** cache/ exports/ jobs/
临时区与 ``catalog.sqlite-wal/-shm`` 侧车。旧版本登记在 cache/media 的
现存音视频单独打包；已清理的 video_cache 在清单中如实登记不可恢复。
**policy/ 目录不打包**——
policy.secrets_refs 按 schema 只存路径引用，但 string 字段无法在备份期
证明不含凭证值，恢复副本运行时由 init_library 重建默认 policy（零凭证
铁律优先）。

失败语义（铁律 6）：任何异常 → dest 写 ``BACKUP-FAILED.txt`` 标记 +
返回 ok=False 的 :class:`BackupResult`；manifest.json 只在全部文件
复制并哈希完成后原子写入——失败绝不留下「成功备份」标记（无 manifest
即无成功；状态扫描只认 manifest 且排除有失败标记的目录）。

恢复语义：默认演练到**新的空目录**（:func:`restore_backup`，target 非空
即 ValueError，绝不原地恢复）；:func:`restore_check` 校验 integrity /
user_version / manifest 逐文件 sha / 资源计数。真实库原地恢复是独立高
影响操作，本模块不提供。

SQL 纪律：全部字面语句（计数表清单是有限常量表，逐表写字面 SELECT）。
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from siftark.catalog import schema as catalog_schema
from siftark.file_hash import sha256_and_size
from siftark.jobs.ulid import new_ulid
from siftark.media.retention import (
    _PENDING_RETENTION_DIR,
    MediaRetentionError,
    capture_has_conflicted_cache_audio,
    is_audio_file,
    resolve_pending_retention_plan,
)
from siftark.objects.layout import UnsafePathError, require_safe_id, validate_filename
from siftark.service import subscriptions
from siftark.service.user_config import DEFAULT_BACKUP_ROOT

__all__ = [
    "APP_REVISION",
    "BACKUP_DIR_PREFIX",
    "DEFAULT_BACKUP_BASE",
    "DEFAULT_DRAIN_TIMEOUT_SECONDS",
    "FAILURE_MARKER_NAME",
    "MANIFEST_NAME",
    "BackupResult",
    "BackupWindowTimeout",
    "RestoreCheck",
    "WriteCoordinator",
    "create_backup",
    "latest_backup_status",
    "restore_backup",
    "restore_check",
    "snapshot_library",
]

#: 备份产物标识（git describe 不可用的回退字面值）
APP_REVISION = "r02-t19"

#: manifest 文件名（备份目录内的成功快照清单）
MANIFEST_NAME = "manifest.json"

#: 失败标记文件名（存在即该目录不是成功备份）
FAILURE_MARKER_NAME = "BACKUP-FAILED.txt"

#: 默认排空等待上限（秒）：在飞写会话超时即如实失败，不无限挂
DEFAULT_DRAIN_TIMEOUT_SECONDS = 30.0

#: Default backup base directory (overridable via config.json backup_root / SIFTARK_BACKUP_ROOT).
DEFAULT_BACKUP_BASE = DEFAULT_BACKUP_ROOT

#: 备份目录名前缀（真实跑生成 ``siftark-backup-YYYYMMDD-HHMMSS/``）
BACKUP_DIR_PREFIX = "siftark-backup-"
COMPAT_BACKUP_DIR_PREFIXES: tuple[str, ...] = ("siftark-backup-", "web-clips-backup-")

#: 打包的顶层目录（相对库根；存在才复制）
INCLUDED_TOP_DIRS: tuple[str, ...] = ("articles", "assets", "objects")

#: 打包的顶层文件（相对库根；存在才复制）
INCLUDED_TOP_FILES: tuple[str, ...] = (
    "articles.md",
    "sites.md",
    subscriptions.FILENAME,
)

#: 目录树内排除的文件名（系统杂物）
EXCLUDED_FILE_NAMES: frozenset[str] = frozenset({".DS_Store"})

#: manifest 的内容清单版本（结构变更时递增）
MANIFEST_VERSION = 1

#: 代码已知最新 user_version（schema.MIGRATIONS 注册表顶格版本）
_KNOWN_LATEST_VERSION = max(catalog_schema.MIGRATIONS)

#: v0.1.0 manifest_version=1 原始 8 表计数集（兼容旧备份校验与恢复）
_LEGACY_V1_TABLES: frozenset[str] = frozenset(
    {
        "resources",
        "captures",
        "artifacts",
        "documents",
        "user_notes",
        "resource_user_state",
        "capture_progress",
        "link_checks",
    }
)

#: 计数表 → 字面 SELECT（覆盖 v1-v9 全部业务表，逐表写死杜绝动态拼接）
_COUNT_SQL: dict[str, str] = {
    "resources": "SELECT COUNT(*) AS n FROM resources",
    "captures": "SELECT COUNT(*) AS n FROM captures",
    "artifacts": "SELECT COUNT(*) AS n FROM artifacts",
    "jobs": "SELECT COUNT(*) AS n FROM jobs",
    "documents": "SELECT COUNT(*) AS n FROM documents",
    "relations": "SELECT COUNT(*) AS n FROM relations",
    "user_notes": "SELECT COUNT(*) AS n FROM user_notes",
    "resource_user_state": "SELECT COUNT(*) AS n FROM resource_user_state",
    "capture_progress": "SELECT COUNT(*) AS n FROM capture_progress",
    "link_checks": "SELECT COUNT(*) AS n FROM link_checks",
    "derived_sets": "SELECT COUNT(*) AS n FROM derived_sets",
    "capture_quality": "SELECT COUNT(*) AS n FROM capture_quality",
    "topics": "SELECT COUNT(*) AS n FROM topics",
    "topic_members": "SELECT COUNT(*) AS n FROM topic_members",
    "approval_requests": "SELECT COUNT(*) AS n FROM approval_requests",
    "agent_sessions": "SELECT COUNT(*) AS n FROM agent_sessions",
    "agent_runs": "SELECT COUNT(*) AS n FROM agent_runs",
    "agent_messages": "SELECT COUNT(*) AS n FROM agent_messages",
    "llm_requests": "SELECT COUNT(*) AS n FROM llm_requests",
    "llm_prices": "SELECT COUNT(*) AS n FROM llm_prices",
    "action_requests": "SELECT COUNT(*) AS n FROM action_requests",
    "action_events": "SELECT COUNT(*) AS n FROM action_events",
    "action_grants": "SELECT COUNT(*) AS n FROM action_grants",
}

#: restore_check 逐文件 sha 复核的错误上限（防错误串无限膨胀）
_MAX_CHECK_ERRORS = 8

_MEDIA_SUFFIXES = frozenset(
    {
        ".mp3",
        ".mp4",
        ".m4a",
        ".wav",
        ".webm",
        ".mov",
        ".mkv",
        ".flac",
        ".ogg",
        ".aac",
        ".opus",
        ".avi",
        ".mpeg",
        ".mpg",
        ".m4v",
        ".ts",
        ".m2ts",
        ".wmv",
        ".wma",
        ".aiff",
        ".aif",
        ".3gp",
    }
)

ProgressFn = Callable[[str, str], None]


class BackupWindowTimeout(RuntimeError):
    """备份窗开启失败：等待在飞写会话退出超时（如实失败，窗已回滚关闭）。"""


# ---------------------------------------------------------------------------
# 写入暂停协调器
# ---------------------------------------------------------------------------


@dataclass
class WriteLease:
    """A live in-flight session may finish its nested work during backup drain."""

    coordinator: object
    active: bool = True


class WriteCoordinator:
    """备份写入暂停协调：窗内新会话等待，窗开启方等在飞会话退出。

    线程模型：同一进程内的全部 catalog 会话（CLI 直调与 webui 请求）都经
    :meth:`session_guard` 进出——入口在条件变量下检查窗标志，窗开着就等；
    进飞即计数，退出即减计数并唤醒等待方。窗开启方 :meth:`begin_window`
    原子地置标志并等 ``in_flight`` 归零（标志与检查同锁，无「检查过但未
    计数」的竞态窗口）。跨进程并发（如备份 CLI 与桌面 App 同时跑）不在
    本协调器范围——已知边界，见模块 docstring 与任务报告。
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._window_open = False
        self._in_flight = 0
        self._local = threading.local()

    @property
    def current_lease(self) -> WriteLease | None:
        return getattr(self._local, "lease", None)

    @property
    def in_flight(self) -> int:
        with self._cond:
            return self._in_flight

    @contextmanager
    def session_guard(self, *, lease: WriteLease | None = None) -> Iterator[WriteLease]:
        """Block new work, but drain existing sessions including their children.

        Same-thread nesting inherits its live lease. A worker thread must be
        given the original lease explicitly. Expired/foreign leases cannot
        enter a backup window; all admitted children remain in the drain count.
        """
        parent = lease if lease is not None else self.current_lease
        with self._cond:
            if parent is not None and (parent.coordinator is not self or not parent.active):
                raise RuntimeError("catalog session lease is no longer active")
            while self._window_open and parent is None:
                self._cond.wait()
            self._in_flight += 1
            current = WriteLease(self)
        previous = self.current_lease
        self._local.lease = current
        try:
            yield current
        finally:
            self._local.lease = previous
            with self._cond:
                current.active = False
                self._in_flight -= 1
                self._cond.notify_all()

    def begin_window(self, drain_timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS) -> None:
        """开启备份窗：新会话开始等待；等在飞会话退出（超时回滚窗）。

        :raises BackupWindowTimeout: 在飞会话超时未退——窗标志已复位
            （新会话恢复通行），调用方不得继续快照。
        """
        with self._cond:
            if self._window_open:
                msg = "备份窗已开启（不支持并发备份）"
                raise RuntimeError(msg)
            self._window_open = True
            deadline = time.monotonic() + drain_timeout
            while self._in_flight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._window_open = False
                    self._cond.notify_all()
                    msg = (
                        f"等待在飞写会话退出超时（{drain_timeout}s，"
                        f"in_flight={self._in_flight}）——备份未开始，窗已关闭"
                    )
                    raise BackupWindowTimeout(msg)
                self._cond.wait(remaining)

    def end_window(self) -> None:
        """关闭备份窗并唤醒全部等待会话（finally 必达）。"""
        with self._cond:
            self._window_open = False
            self._cond.notify_all()


# ---------------------------------------------------------------------------
# 结果类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BackupResult:
    """一次备份的结果（失败时 ok=False + error，绝不包装成功）。"""

    backup_id: str
    dest: Path
    started_at: str
    finished_at: str
    files_n: int
    bytes_n: int
    ok: bool
    error: str | None = None
    #: manifest.json 落盘路径（失败未写出时为 None）
    manifest_path: Path | None = None


@dataclass(frozen=True, slots=True)
class RestoreCheck:
    """备份目录（或恢复出的目录）的一致性校验结果。"""

    ok: bool
    integrity_ok: bool
    manifest_ok: bool
    counts_match: bool
    user_version: int
    needs_migration: bool
    #: 实测计数（表缺失记 None——旧版本库没有 v4 表是常态不是损坏）
    counts: dict[str, int | None] = field(default_factory=dict)
    manifest_counts: dict[str, int | None] = field(default_factory=dict)
    files_n: int = 0
    bytes_n: int = 0
    extra_files_n: int = 0
    errors: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sanitize_error(exc: BaseException) -> str:
    """失败标记/结果里的错误文案：类型 + 消息，截断压行（不含凭证——
    本模块从不读取 secrets，异常消息只可能是路径/IO 类信息）。"""
    text = f"{type(exc).__name__}: {exc}".replace("\n", " ")
    return text[:400]


def _validate_backup_args(root: Path, dest: Path) -> Path:
    """备份前置校验（参数错误直接 raise，不产生任何产物）。"""
    root = Path(root)
    dest = Path(dest)
    if not root.is_dir():
        msg = f"库根不存在或不是目录: {root}"
        raise ValueError(msg)
    catalog = root / "catalog.sqlite"
    if not catalog.is_file():
        msg = f"库根缺 catalog.sqlite（不是有效库根）: {root}"
        raise ValueError(msg)
    root_resolved = root.resolve()
    if catalog.resolve() != root_resolved / "catalog.sqlite":
        raise ValueError("资料目录越出许可范围，备份未开始")
    dest_resolved = dest.resolve()
    if dest_resolved == root_resolved or dest_resolved.is_relative_to(root_resolved):
        raise ValueError(f"备份目标不能位于库根内: {dest}")
    if dest.exists():
        msg = f"备份目标已存在（不覆盖）: {dest}"
        raise ValueError(msg)
    return catalog


def _mark_failed(dest: Path, exc: BaseException, backup_id: str) -> BackupResult:
    """失败路径：写 FAILURE 标记 + 返回 ok=False 的结果（不留成功标记）。"""
    now = _utcnow()
    message = _sanitize_error(exc)
    # 标记写不进（如磁盘满）也无妨：无 manifest 即无成功
    with contextlib.suppress(OSError):
        (dest / FAILURE_MARKER_NAME).write_text(
            f"backup_id={backup_id}\nfailed_at={now}\nerror={message}\n",
            encoding="utf-8",
        )
    return BackupResult(
        backup_id=backup_id,
        dest=dest,
        started_at=now,
        finished_at=now,
        files_n=0,
        bytes_n=0,
        ok=False,
        error=message,
        manifest_path=None,
    )


def _atomic_write_json(path: Path, doc: dict[str, Any]) -> None:
    """manifest 原子落盘（tmp + replace：读方要么看到完整清单要么没有）。"""
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _collect_copied_files(dest: Path, rel_root: str, files: dict[str, dict[str, Any]]) -> None:
    """对已复制进 dest 的子树逐文件哈希，登记进 manifest files（rel_root
    是该子树在库根下的相对路径，如 'articles' 或 '' 表示 dest 根）。"""
    scan_root = dest if not rel_root else dest / rel_root
    if not scan_root.is_dir():
        return
    for path in sorted(scan_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(dest).as_posix()
        if any(part in EXCLUDED_FILE_NAMES for part in path.parts):
            continue
        sha, size = sha256_and_size(path)
        files[rel] = {"sha256": sha, "bytes": size}


def _contained_manifest_path(root: Path, rel: str) -> Path:
    """Validate before stat/read/copy; the manifest cannot address sibling files."""
    if not isinstance(rel, str) or not rel or any(char in rel for char in ("\\", "\0")):
        raise ValueError("备份清单包含非法路径，拒绝恢复")
    if rel[1:2] == ":" and rel[:1].isascii() and rel[:1].isalpha():
        raise ValueError("备份清单包含盘符路径，拒绝恢复")
    path = Path(rel)
    if path.is_absolute() or path.as_posix() != rel or ".." in path.parts or path == Path("."):
        raise ValueError("备份清单包含非法路径，拒绝恢复")
    base = root.resolve()
    resolved = (base / path).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError("备份清单路径越出许可目录，拒绝恢复")
    return resolved


def _count_catalog(conn: sqlite3.Connection) -> dict[str, int | None]:
    """按 _COUNT_SQL 字面语句计数；表不存在（旧版本库）记 None。"""
    present = {
        row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    counts: dict[str, int | None] = {}
    for table, sql in _COUNT_SQL.items():
        if table not in present:
            counts[table] = None
            continue
        counts[table] = int(conn.execute(sql).fetchone()["n"])
    return counts


def _read_catalog(path: Path) -> sqlite3.Connection:
    """Read an existing catalog without creating or changing a backup file."""
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _copy_registered_cache_media(
    root: Path,
    dest: Path,
    files: dict[str, dict[str, Any]],
) -> list[str]:
    """Preserve registered legacy media; never copy the whole cache directory."""
    conn = _read_catalog(dest / "catalog.sqlite")
    try:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifacts'"
        ).fetchone():
            return []
        rows = conn.execute(
            "SELECT path, MAX(kind != 'video_cache') AS retained FROM artifacts "
            "WHERE kind IN ('audio','video','video_cache') "
            "GROUP BY path ORDER BY path"
        ).fetchall()
    finally:
        conn.close()
    allowed = root.resolve() / "cache" / "media"
    unavailable = []
    for row in rows:
        rel = Path(row["path"])
        if (
            rel.is_absolute()
            or rel.as_posix() != row["path"]
            or ".." in rel.parts
            or "\\" in row["path"]
            or not rel.parts
        ):
            raise ValueError("登记的缓存媒体路径或类型不受支持，备份未完成")
        if rel.parts[0] != "cache":
            continue
        if rel.parts[:2] != ("cache", "media") or rel.suffix.lower() not in _MEDIA_SUFFIXES:
            raise ValueError("登记的缓存媒体路径或类型不受支持，备份未完成")
        source = (root / rel).resolve()
        if not source.is_relative_to(allowed):
            raise ValueError("登记的缓存媒体越出许可目录，备份未完成")
        if not source.is_file():
            if source.exists() or row["retained"]:
                raise ValueError("登记的保留媒体缺失或不是文件，备份未完成")
            unavailable.append(rel.as_posix())
            continue
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        sha, size = sha256_and_size(target)
        files[rel.as_posix()] = {"sha256": sha, "bytes": size}
    return unavailable


def _assert_no_symlink_components(root: Path, rel: Path) -> None:
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("待归档媒体路径含符号链接，备份未完成")


def _validate_rel_posix(rel_str: str) -> Path:
    if not isinstance(rel_str, str) or not rel_str or any(ch in rel_str for ch in ("\\", "\0")):
        raise ValueError("待归档媒体路径非法，备份未完成")
    if rel_str[1:2] == ":" and rel_str[:1].isascii() and rel_str[:1].isalpha():
        raise ValueError("待归档媒体路径非法，备份未完成")
    rel = Path(rel_str)
    if rel.is_absolute() or rel.as_posix() != rel_str or ".." in rel.parts or rel == Path("."):
        raise ValueError("待归档媒体路径非法，备份未完成")
    return rel


def _is_hex64(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdefABCDEF" for ch in value)
    )


def _copy_verified_cache_file(
    root: Path,
    dest: Path,
    rel_str: str,
    files: dict[str, dict[str, Any]],
    *,
    allowed_root: Path,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
    require_audio: bool = False,
) -> tuple[str, int]:
    rel = _validate_rel_posix(rel_str)
    _assert_no_symlink_components(root, rel)
    source = root / rel
    resolved = source.resolve()
    if not resolved.is_relative_to(allowed_root) or not source.is_file() or source.is_symlink():
        raise ValueError("待归档媒体文件越界或不可读取，备份未完成")
    if require_audio and not is_audio_file(source):
        raise ValueError("待归档媒体文件不是有效音频，备份未完成")
    src_sha, src_size = sha256_and_size(source)
    if require_audio and src_size <= 0:
        raise ValueError("待归档音频文件为空，备份未完成")
    if expected_sha is not None and src_sha != expected_sha:
        raise ValueError("待归档媒体摘要不匹配，备份未完成")
    if expected_bytes is not None and src_size != expected_bytes:
        raise ValueError("待归档媒体大小不匹配，备份未完成")
    target = dest / rel
    if rel_str in files:
        recorded = files[rel_str]
        if recorded.get("sha256") != src_sha or recorded.get("bytes") != src_size:
            raise ValueError("待归档媒体清单摘要不一致，备份未完成")
        if not target.is_file() or sha256_and_size(target) != (src_sha, src_size):
            raise ValueError("待归档媒体备份副本校验失败，备份未完成")
        return src_sha, src_size
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    dst_sha, dst_size = sha256_and_size(target)
    if dst_sha != src_sha or dst_size != src_size:
        raise ValueError("待归档媒体复制校验失败，备份未完成")
    files[rel_str] = {"sha256": dst_sha, "bytes": dst_size}
    return dst_sha, dst_size


def _parse_committed_audio_detail(detail_json: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "keep_audio": False,
        "expected_sha": None,
        "expected_bytes": None,
        "source_in_objects": False,
        "expected_source_rel": None,
    }
    if not detail_json:
        return out
    try:
        doc = json.loads(detail_json)
    except (TypeError, ValueError):
        return out
    if not isinstance(doc, dict):
        return out
    out["keep_audio"] = bool(doc.get("keep_audio"))
    exp = doc.get("expected_audio")
    if isinstance(exp, dict):
        sha = exp.get("sha256")
        nbytes = exp.get("bytes")
        if (
            _is_hex64(sha)
            and isinstance(nbytes, int)
            and not isinstance(nbytes, bool)
            and nbytes > 0
        ):
            out["expected_sha"] = str(sha)
            out["expected_bytes"] = nbytes
        out["source_in_objects"] = bool(exp.get("source_in_objects"))
        src_rel = exp.get("source_rel")
        if isinstance(src_rel, str) and src_rel.startswith("cache/"):
            out["expected_source_rel"] = src_rel
    return out


def _has_verified_backup_objects_audio(
    conn: sqlite3.Connection,
    dest: Path,
    resource_id: str,
    capture_id: str,
    *,
    expected_sha: str | None,
    expected_bytes: int | None,
    source_in_objects: bool,
) -> bool:
    if source_in_objects:
        rows = conn.execute(
            "SELECT a.path, a.mime, a.bytes, a.sha256 FROM artifacts a "
            "JOIN captures c ON c.capture_id = a.capture_id "
            "WHERE c.resource_id=? AND a.kind='audio' AND a.path LIKE 'captures/%'",
            (resource_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT path, mime, bytes, sha256 FROM artifacts "
            "WHERE capture_id=? AND kind='audio' AND path LIKE 'captures/%'",
            (capture_id,),
        ).fetchall()
    if not rows:
        return False
    res_dir = dest / "objects" / resource_id
    cap_dir = res_dir / "captures" / capture_id
    allowed_root = (res_dir if source_in_objects else cap_dir).resolve()
    manifest_matches_cid = False
    manifest_artifacts: list[dict[str, Any]] = []
    if not source_in_objects:
        manifest_path = res_dir / "manifest.json"
        if manifest_path.is_file() and not manifest_path.is_symlink():
            with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
                mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
                if (
                    isinstance(mdoc, dict)
                    and mdoc.get("capture_id") == capture_id
                    and isinstance(mdoc.get("artifacts"), list)
                ):
                    manifest_matches_cid = True
                    manifest_artifacts = [a for a in mdoc["artifacts"] if isinstance(a, dict)]
    for art in rows:
        rel_path = str(art["path"])
        if str(art["mime"] or "").lower().startswith("video/") or not is_audio_file(Path(rel_path)):
            continue
        if expected_sha is not None and art["sha256"] != expected_sha:
            continue
        reg_bytes = (
            int(art["bytes"])
            if isinstance(art["bytes"], int)
            and not isinstance(art["bytes"], bool)
            and art["bytes"] > 0
            else None
        )
        if expected_bytes is not None and reg_bytes is not None and reg_bytes != expected_bytes:
            continue
        candidate = res_dir / rel_path
        if candidate.is_symlink():
            continue
        try:
            resolved = candidate.resolve()
            if not resolved.is_relative_to(allowed_root) or not resolved.is_file():
                continue
            actual_sha, actual_bytes = sha256_and_size(candidate)
        except OSError:
            continue
        if (
            actual_bytes <= 0
            or actual_sha != art["sha256"]
            or (reg_bytes is not None and actual_bytes != reg_bytes)
            or (expected_bytes is not None and actual_bytes != expected_bytes)
        ):
            continue
        if manifest_matches_cid:
            declared = [a for a in manifest_artifacts if a.get("path") == rel_path]
            if not declared or not all(
                a.get("kind") == "audio"
                and not isinstance(a.get("bytes"), bool)
                and a.get("bytes") is not None
                and int(a["bytes"]) == actual_bytes
                and a.get("sha256") == actual_sha
                for a in declared
            ):
                continue
        return True
    return False


def _copy_pending_retained_audio(root: Path, dest: Path, files: dict[str, dict[str, Any]]) -> None:
    """Include verified pending audio retention assets in backups, or fail closed.

    When a user authorized ``keep_audio=True`` and the transcript was committed
    before audio retention completed, the unique audio can still reside in
    ``cache/media/<rid>/tmp-asr-<job_id>/`` or be referenced by a marker under
    ``cache/media/.pending-retention/``. Backing up without that audio would
    yield a seemingly successful backup that cannot finish recovery after
    restore. Verify and include every pending retention file, or fail closed
    when any required source is missing, corrupted, symlinked, or conflicted.
    """
    media_allowed = root.resolve() / "cache" / "media"
    verified_markers: list[dict[str, Any]] = []
    pending_dir = root / _PENDING_RETENTION_DIR
    if pending_dir.exists() or pending_dir.is_symlink():
        _assert_no_symlink_components(root, _PENDING_RETENTION_DIR)
        if not pending_dir.is_dir():
            raise ValueError("待归档媒体标记目录非法，备份未完成")
        pending_allowed = pending_dir.resolve()
        for entry in sorted(pending_dir.iterdir(), key=lambda p: p.name):
            if entry.name in EXCLUDED_FILE_NAMES and entry.is_file() and not entry.is_symlink():
                continue
            if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
                raise ValueError("待归档媒体标记目录存在异常文件，备份未完成")
            try:
                doc = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise ValueError("待归档媒体标记损坏，备份未完成") from exc
            if not isinstance(doc, dict):
                raise ValueError("待归档媒体标记格式无效，备份未完成")
            try:
                rid = require_safe_id(str(doc["resource_id"]), field="resource_id")
                cid = require_safe_id(str(doc["capture_id"]), field="capture_id")
                name = validate_filename(str(doc["name"]))
                rel = f"captures/{cid}/{name}"
                kind = str(doc["kind"])
                mime = str(doc["mime"])
                raw_bytes = doc["bytes"]
                expected_sha = str(doc["sha256"])
                raw_job_id = doc.get("job_id")
                marker_job_id = (
                    require_safe_id(str(raw_job_id), field="job_id")
                    if raw_job_id is not None
                    else None
                )
            except (KeyError, TypeError, ValueError, UnsafePathError) as exc:
                raise ValueError("待归档媒体标记缺少必要字段，备份未完成") from exc
            if (
                doc.get("rel") != rel
                or kind not in ("audio", "video")
                or not mime.strip()
                or isinstance(raw_bytes, bool)
                or not isinstance(raw_bytes, int)
                or raw_bytes <= 0
                or not _is_hex64(expected_sha)
            ):
                raise ValueError("待归档媒体标记内容无效，备份未完成")
            if kind == "audio" and (
                mime.strip().lower().startswith("video/") or not is_audio_file(Path(name))
            ):
                raise ValueError("待归档音频标记类型无效，备份未完成")
            dest_obj_rel = Path("objects") / rid / rel
            dest_ok = False
            if (root / dest_obj_rel).exists() or (root / dest_obj_rel).is_symlink():
                _assert_no_symlink_components(root, dest_obj_rel)
                copied_dest = dest / dest_obj_rel
                if (
                    not copied_dest.is_file()
                    or copied_dest.is_symlink()
                    or sha256_and_size(copied_dest) != (expected_sha, raw_bytes)
                ):
                    raise ValueError("待归档目标媒体文件校验失败，备份未完成")
                dest_ok = True
            src_rel = doc.get("src_rel")
            src_ok = False
            if src_rel is not None:
                if not isinstance(src_rel, str) or not src_rel.startswith("cache/media/"):
                    raise ValueError("待归档源媒体路径不受支持，备份未完成")
                src_path = root / _validate_rel_posix(src_rel)
                if src_path.exists() or src_path.is_symlink():
                    _copy_verified_cache_file(
                        root,
                        dest,
                        src_rel,
                        files,
                        allowed_root=media_allowed,
                        expected_sha=expected_sha,
                        expected_bytes=raw_bytes,
                        require_audio=(kind == "audio"),
                    )
                    src_ok = True
            if not dest_ok and not src_ok:
                raise ValueError("待归档媒体源文件与目标文件均缺失，备份未完成")
            marker_rel = (_PENDING_RETENTION_DIR / entry.name).as_posix()
            _copy_verified_cache_file(root, dest, marker_rel, files, allowed_root=pending_allowed)
            verified_markers.append(
                {
                    "path": entry.resolve(),
                    "job_id": marker_job_id,
                    "resource_id": rid,
                    "capture_id": cid,
                    "kind": kind,
                    "sha256": expected_sha,
                    "bytes": raw_bytes,
                    "src_rel": src_rel,
                    "dest_ok": dest_ok,
                    "src_ok": src_ok,
                }
            )

    conn = _read_catalog(dest / "catalog.sqlite")
    try:
        tables = {
            row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        required = {
            "jobs",
            "action_requests",
            "action_events",
            "action_grants",
            "captures",
            "artifacts",
        }
        if not required.issubset(tables):
            return
        rows = conn.execute(
            "SELECT j.job_id, j.resource_id, j.capture_id, j.state AS job_state, "
            "a.action_id, a.state AS action_state, a.error_category AS action_error "
            "FROM jobs j "
            "JOIN action_requests a ON a.execution_job_id = j.job_id "
            "JOIN captures c ON c.capture_id = j.capture_id "
            "WHERE j.kind = 'asr' AND a.state != 'cancelled' "
            "AND c.coverage_mode = 'local_transcript' "
            "AND EXISTS (SELECT 1 FROM action_events e "
            "WHERE e.action_id = a.action_id AND e.event_type = 'transcript_committed') "
            "ORDER BY j.job_id"
        ).fetchall()
        for row in rows:
            aid = str(row["action_id"])
            evt = conn.execute(
                "SELECT detail_json FROM action_events "
                "WHERE action_id=? AND event_type='transcript_committed' "
                "ORDER BY rowid DESC LIMIT 1",
                (aid,),
            ).fetchone()
            detail_json = evt["detail_json"] if evt else None
            parsed = _parse_committed_audio_detail(detail_json)
            grant_keep = conn.execute(
                "SELECT keep_audio FROM action_grants "
                "WHERE action_id=? ORDER BY created_at DESC LIMIT 1",
                (aid,),
            ).fetchone()
            need_keep_audio = bool(parsed["keep_audio"]) or (
                grant_keep is not None and bool(grant_keep["keep_audio"])
            )
            if not need_keep_audio:
                continue
            try:
                rid = require_safe_id(str(row["resource_id"]), field="resource_id")
                cid = require_safe_id(str(row["capture_id"]), field="capture_id")
                job_id = require_safe_id(str(row["job_id"]), field="job_id")
            except UnsafePathError as exc:
                raise ValueError("待归档任务标识非法，备份未完成") from exc
            expected_sha = parsed["expected_sha"]
            expected_bytes = parsed["expected_bytes"]
            source_in_objects = bool(parsed["source_in_objects"])
            expected_source_rel = parsed["expected_source_rel"]

            tmp_rel = Path("cache") / "media" / rid / f"tmp-asr-{job_id}"
            tmp_dir = root / tmp_rel
            if tmp_dir.exists() or tmp_dir.is_symlink():
                _assert_no_symlink_components(root, tmp_rel)
                if not tmp_dir.is_dir():
                    raise ValueError("待归档临时音频目录非法，备份未完成")
                for entry in tmp_dir.iterdir():
                    if entry.is_symlink():
                        raise ValueError("待归档临时音频包含符号链接，备份未完成")

            shared_wav_rel = Path("cache") / "media" / rid / f"audio-{cid}.wav"
            shared_wav = root / shared_wav_rel
            if shared_wav.exists() or shared_wav.is_symlink():
                _assert_no_symlink_components(root, shared_wav_rel)
                if not shared_wav.is_file():
                    raise ValueError("待归档共享音频文件异常，备份未完成")

            if expected_source_rel is not None:
                if not expected_source_rel.startswith("cache/media/"):
                    raise ValueError("待归档显式源路径不受支持，备份未完成")
                exp_rel_path = _validate_rel_posix(expected_source_rel)
                exp_src = root / exp_rel_path
                if exp_src.exists() or exp_src.is_symlink():
                    _assert_no_symlink_components(root, exp_rel_path)
                    if (
                        not exp_src.resolve().is_relative_to(media_allowed)
                        or not exp_src.is_file()
                        or not is_audio_file(exp_src)
                    ):
                        raise ValueError("待归档显式源文件异常，备份未完成")

            if capture_has_conflicted_cache_audio(conn, root, cid):
                raise ValueError("待归档音频存在缓存摘要冲突，备份未完成")

            # Use the exact same pure read-only resolver as media/retention recovery
            # so temp dirs, shared audio-<cid>.wav, registered cache audio, pending
            # markers, and expected_source_rel follow one unified truth (R32-B01, R32-S01).
            try:
                plan = resolve_pending_retention_plan(
                    conn,
                    root,
                    job_id=job_id,
                    resource_id=rid,
                    capture_id=cid,
                    expected_sha=expected_sha,
                    expected_bytes=expected_bytes,
                    expected_source_rel=expected_source_rel,
                )
            except (MediaRetentionError, UnsafePathError) as exc:
                raise ValueError("待归档音频校验失败或存在冲突，备份未完成") from exc

            target_sha = plan.target_sha
            target_bytes = plan.target_bytes
            if _has_verified_backup_objects_audio(
                conn,
                dest,
                rid,
                cid,
                expected_sha=target_sha,
                expected_bytes=target_bytes,
                source_in_objects=source_in_objects,
            ):
                continue
            if source_in_objects:
                raise ValueError("对象区已有保留音频缺失或校验失败，备份未完成")

            recoverable = False
            matched_marker_paths = {p.resolve() for p in plan.matched_markers}
            for marker in verified_markers:
                if (
                    marker["path"] in matched_marker_paths
                    and marker["kind"] == "audio"
                    and (marker["dest_ok"] or marker["src_ok"])
                ):
                    recoverable = True
                    break

            root_resolved = root.resolve()
            for cand in plan.candidates:
                try:
                    c_sha, c_size = sha256_and_size(cand)
                except OSError as exc:
                    raise ValueError("待归档音频候选文件不可读取，备份未完成") from exc
                if target_sha is not None and (
                    c_sha != target_sha or (target_bytes is not None and c_size != target_bytes)
                ):
                    continue
                try:
                    cand_rel = cand.resolve().relative_to(root_resolved).as_posix()
                except ValueError as exc:
                    raise ValueError("待归档音频候选路径越界，备份未完成") from exc
                if not cand_rel.startswith("cache/media/"):
                    raise ValueError("待归档音频候选路径不受支持，备份未完成")
                _copy_verified_cache_file(
                    root,
                    dest,
                    cand_rel,
                    files,
                    allowed_root=media_allowed,
                    expected_sha=target_sha,
                    expected_bytes=target_bytes,
                    require_audio=True,
                )
                recoverable = True

            if not recoverable:
                raise ValueError("存在尚未归档且源文件缺失或无法校验的保留音频任务，备份未完成")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 备份（核心快照 + 服务层封装）
# ---------------------------------------------------------------------------


def _verify_catalog_artifacts(
    conn: sqlite3.Connection,
    base_dir: Path,
    *,
    unavailable_cache_media: frozenset[str] = frozenset(),
) -> list[str]:
    """Verify SHA-256 and byte sizes of catalog-registered artifacts on disk."""
    present = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if not {"artifacts", "captures"} <= present:
        return []
    errors: list[str] = []
    rows = conn.execute(
        "SELECT a.artifact_id, a.kind, a.path, a.bytes, a.sha256, c.resource_id "
        "FROM artifacts a JOIN captures c ON c.capture_id = a.capture_id "
        "ORDER BY a.artifact_id"
    ).fetchall()
    base_resolved = base_dir.resolve()
    for row in rows:
        rel_str = row["path"]
        if not isinstance(rel_str, str) or not rel_str:
            continue
        if rel_str in unavailable_cache_media:
            continue
        try:
            rel = _validate_rel_posix(rel_str)
        except ValueError:
            errors.append(f"artifact_path_invalid:{rel_str}")
            continue
        if rel.parts[0] == "captures":
            full_rel = Path("objects") / str(row["resource_id"]) / rel
        else:
            full_rel = rel
        try:
            _assert_no_symlink_components(base_dir, full_rel)
        except ValueError:
            errors.append(f"artifact_symlink_rejected:{rel_str}")
            continue
        target = base_dir / full_rel
        if not target.resolve().is_relative_to(base_resolved):
            errors.append(f"artifact_path_escape:{rel_str}")
            continue
        if not target.is_file():
            if rel.parts[0] == "cache" and row["kind"] == "video_cache":
                continue
            errors.append(f"artifact_missing:{rel_str}")
            if len(errors) >= _MAX_CHECK_ERRORS:
                break
            continue
        expected_sha = row["sha256"]
        expected_bytes = row["bytes"]
        if expected_sha or expected_bytes is not None:
            sha, size = sha256_and_size(target)
            if (expected_sha and sha != expected_sha) or (
                expected_bytes is not None and size != expected_bytes
            ):
                errors.append(f"artifact_corrupt:{rel_str}")
                if len(errors) >= _MAX_CHECK_ERRORS:
                    break
    return errors


def snapshot_library(
    root: Path,
    dest: Path,
    *,
    on_progress: ProgressFn | None = None,
    backup_id: str | None = None,
    app_revision: str = APP_REVISION,
) -> BackupResult:
    """把静止的库根快照到 dest（**不含写入协调**——调用方保证无并发写）。

    生产入口是 :func:`create_backup`（service 备份窗内调本函数）；直接使用
    本函数的场景是「已确认无并发写」的离线库（如旧版本库的兼容测试）。
    dest 必须不存在（绝不覆盖）；任何异常 → FAILURE 标记 + ok=False 结果。
    """

    def _progress(stage: str, detail: str) -> None:
        if on_progress is not None:
            on_progress(stage, detail)

    root = Path(root)
    dest = Path(dest)
    bid = backup_id or new_ulid()
    started = _utcnow()
    catalog = _validate_backup_args(root, dest)
    try:
        dest.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise ValueError(f"备份目标已存在（不覆盖）: {dest}") from None
    try:
        files: dict[str, dict[str, Any]] = {}

        # 1) SQLite 在线 backup API（窗内库已静止，API 仍按在线语义复制）
        _progress("sqlite_backup", str(catalog))
        dest_catalog = dest / "catalog.sqlite"
        src_conn = _read_catalog(catalog)
        try:
            dst_conn = sqlite3.connect(dest_catalog)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        sha, size = sha256_and_size(dest_catalog)
        files["catalog.sqlite"] = {"sha256": sha, "bytes": size}

        # 2) 文件资产：白名单目录/文件逐项复制（排除 cache 等临时区）
        for name in INCLUDED_TOP_DIRS:
            source = root / name
            if not source.is_dir():
                continue
            allowed_tree = root.resolve() / name
            if not source.resolve().is_relative_to(allowed_tree):
                raise ValueError("备份资产目录越出许可范围，备份未完成")
            for node in source.rglob("*"):
                if node.is_symlink():
                    raise ValueError("备份资产包含符号链接，备份未完成")
                if not node.resolve().is_relative_to(allowed_tree):
                    raise ValueError("备份资产符号链接越出许可范围，备份未完成")
            _progress("copy", name)
            shutil.copytree(
                source,
                dest / name,
                symlinks=True,
                ignore=shutil.ignore_patterns(*EXCLUDED_FILE_NAMES),
            )
            _collect_copied_files(dest, name, files)
        for name in INCLUDED_TOP_FILES:
            source = root / name
            if name == subscriptions.FILENAME and (source.exists() or source.is_symlink()):
                subscriptions.read_sources(root)
            if not source.is_file():
                continue
            if source.is_symlink() or source.resolve() != root.resolve() / name:
                raise ValueError("备份目录索引越出许可范围，备份未完成")
            _progress("copy", name)
            shutil.copy2(source, dest / name)
            if name == subscriptions.FILENAME:
                subscriptions.read_sources(dest)
            sha, size = sha256_and_size(dest / name)
            files[name] = {"sha256": sha, "bytes": size}

        unavailable_cache_media = _copy_registered_cache_media(root, dest, files)
        _copy_pending_retained_audio(root, dest, files)

        # 3) 资源计数与登记 artifact 完整性取自备份副本
        counts_conn = sqlite3.connect(dest_catalog)
        counts_conn.row_factory = sqlite3.Row
        try:
            artifact_errors = _verify_catalog_artifacts(
                counts_conn,
                dest,
                unavailable_cache_media=frozenset(unavailable_cache_media),
            )
            if artifact_errors:
                raise ValueError("登记文件完整性校验失败: " + ",".join(artifact_errors[:3]))
            counts = _count_catalog(counts_conn)
        finally:
            counts_conn.close()

        # 4) manifest 原子落盘（此前任何失败都没有 manifest = 没有成功标记）
        # Do not persist the real host library_root path in new backup manifests.
        manifest = {
            "manifest_version": MANIFEST_VERSION,
            "schema_version": _user_version_of(dest_catalog),
            "app_revision": app_revision,
            "backup_id": bid,
            "created_at": _utcnow(),
            "counts": counts,
            "files": dict(sorted(files.items())),
            "unavailable_cache_media": unavailable_cache_media,
        }
        _progress("manifest", MANIFEST_NAME)
        _atomic_write_json(dest / MANIFEST_NAME, manifest)
        finished = _utcnow()
        files_n = len(files)
        bytes_n = sum(entry["bytes"] for entry in files.values())
        _progress("done", f"files={files_n} bytes={bytes_n}")
        return BackupResult(
            backup_id=bid,
            dest=dest,
            started_at=started,
            finished_at=finished,
            files_n=files_n,
            bytes_n=bytes_n,
            ok=True,
            error=None,
            manifest_path=dest / MANIFEST_NAME,
        )
    except Exception as exc:  # noqa: BLE001 — 失败统一落标记 + 如实结果
        return _mark_failed(dest, exc, bid)


@contextmanager
def browser_write_window(root: Path, timeout: float = 0) -> Iterator[None]:
    """Coordinate the short-lived native host with the desktop backup process.

    No lock file is added to the user's library. Directory locks are independent
    of SQLite's byte-range locks and released by the kernel on process exit.
    """
    if os.name != "posix":
        yield  # The browser host is shipped for macOS only.
        return
    import fcntl

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        until = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise BackupWindowTimeout("浏览器剪藏写入中，请稍后重试") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def create_backup(
    service: Any,
    dest: Path,
    *,
    on_progress: ProgressFn | None = None,
    drain_timeout: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
) -> BackupResult:
    """对 service 的库做一致性备份（R02-T19 生产入口）。

    严格按序：参数校验 → ``service.begin_backup_window``（新会话等待 +
    等在飞会话退出；超时 = BackupWindowTimeout → 失败结果，无任何成功
    标记）→ 窗内 :func:`snapshot_library`（SQLite backup API + 文件树 +
    manifest）→ finally ``service.end_backup_window``（异常也放行写）。

    webui 场景的**任务级**协调（分钟级深读等文件写入方不在 catalog 会话
    里停顿前完成）由调用方先 ``runner.pause_and_drain``——本函数只负责
    service 层会话协调，两层合起来才是「拒绝新任务 + 等已有写任务结束」。
    """
    root = Path(service.cfg.library_root)
    dest = Path(dest)
    _validate_backup_args(root, dest)  # 参数错误在开窗前 raise（零产物）
    try:
        service.begin_backup_window(drain_timeout=drain_timeout)
    except BackupWindowTimeout as exc:
        try:
            dest.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise ValueError(f"备份目标已存在（不覆盖）: {dest}") from None
        return _mark_failed(dest, exc, new_ulid())
    try:
        with browser_write_window(root, drain_timeout):
            if hasattr(service, "recover_pending_browser_x"):
                try:
                    service.recover_pending_browser_x(lock=False, strict=True)
                except Exception as exc:  # noqa: BLE001 — fail closed before snapshotting
                    try:
                        dest.mkdir(parents=True, exist_ok=False)
                    except FileExistsError:
                        raise ValueError(f"备份目标已存在（不覆盖）: {dest}") from None
                    return _mark_failed(dest, exc, new_ulid())
            return snapshot_library(root, dest, on_progress=on_progress)
    except BackupWindowTimeout as exc:
        try:
            dest.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise ValueError(f"备份目标已存在（不覆盖）: {dest}") from None
        return _mark_failed(dest, exc, new_ulid())
    finally:
        service.end_backup_window()


# ---------------------------------------------------------------------------
# 校验与恢复
# ---------------------------------------------------------------------------


def _user_version_of(catalog: Path) -> int:
    conn = _read_catalog(catalog)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _load_manifest(backup_dir: Path) -> dict[str, Any] | None:
    try:
        path = _contained_manifest_path(backup_dir, MANIFEST_NAME)
    except (ValueError, OSError, RuntimeError):
        return None
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def restore_check(backup_dir: Path) -> RestoreCheck:
    """校验一个备份目录（或已恢复目录）的一致性；绝不修改目标。

    检查项：catalog integrity_check、PRAGMA user_version（低于代码已知
    最新 → needs_migration=True，属兼容升级不是失败）、manifest 逐文件
    sha256/bytes 复核、资源计数与 manifest 一致、目录内多余文件计数。
    缺 manifest / 打不开 catalog → ok=False 如实返回（不 raise）。
    """
    backup_dir = Path(backup_dir)
    errors: list[str] = []
    failure_marker = backup_dir / FAILURE_MARKER_NAME
    if failure_marker.exists() or failure_marker.is_symlink():
        return RestoreCheck(
            ok=False,
            integrity_ok=False,
            manifest_ok=False,
            counts_match=False,
            user_version=0,
            needs_migration=False,
            errors=("backup_failed_marker_present",),
        )
    manifest = _load_manifest(backup_dir)
    if manifest is None:
        return RestoreCheck(
            ok=False,
            integrity_ok=False,
            manifest_ok=False,
            counts_match=False,
            user_version=0,
            needs_migration=False,
            errors=(f"{MANIFEST_NAME}_missing_or_unreadable",),
        )

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        return RestoreCheck(
            ok=False,
            integrity_ok=False,
            manifest_ok=False,
            counts_match=False,
            user_version=0,
            needs_migration=False,
            errors=("manifest_files_empty",),
        )
    try:
        paths = {rel: _contained_manifest_path(backup_dir, rel) for rel in files}
        if "catalog.sqlite" not in paths:
            raise ValueError("备份清单未包含资料目录")
    except (ValueError, OSError, RuntimeError):
        return RestoreCheck(
            ok=False,
            integrity_ok=False,
            manifest_ok=False,
            counts_match=False,
            user_version=0,
            needs_migration=False,
            errors=("manifest_path_invalid",),
        )
    raw_counts = manifest.get("counts")
    manifest_counts = {
        key: (value if isinstance(value, int) else None)
        for key, value in (raw_counts if isinstance(raw_counts, dict) else {}).items()
    }

    catalog = paths["catalog.sqlite"]
    integrity_ok = False
    user_version = 0
    counts: dict[str, int | None] = {}
    try:
        if not catalog.is_file():
            raise sqlite3.OperationalError("catalog missing or not a file")
        conn = _read_catalog(catalog)
    except sqlite3.Error:
        errors.append("catalog_open_failed")
    else:
        try:
            integrity_ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            if not integrity_ok:
                errors.append("catalog_integrity_failed")
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            counts = _count_catalog(conn)
            raw_unavail = manifest.get("unavailable_cache_media")
            unavail_set = frozenset(
                str(x) for x in raw_unavail if isinstance(x, str)
            ) if isinstance(raw_unavail, list) else frozenset()
            for art_err in _verify_catalog_artifacts(
                conn, backup_dir, unavailable_cache_media=unavail_set
            ):
                if len(errors) < _MAX_CHECK_ERRORS:
                    errors.append(art_err)
                else:
                    break
        except sqlite3.DatabaseError:
            errors.append("catalog_query_failed")
        finally:
            conn.close()

    # manifest 逐文件复核 + 多余文件清点
    manifest_ok = True
    listed = set()
    files_n = 0
    bytes_n = 0
    for rel, entry in sorted(files.items()):
        target = paths[rel]
        listed.add(rel)
        if not isinstance(entry, dict):
            manifest_ok = False
            errors.append(f"manifest_entry_invalid:{rel}")
            continue
        if not target.is_file():
            manifest_ok = False
            if len(errors) < _MAX_CHECK_ERRORS:
                errors.append(f"file_missing:{rel}")
            continue
        sha, size = sha256_and_size(target)
        files_n += 1
        bytes_n += size
        if sha != entry.get("sha256") or size != entry.get("bytes"):
            manifest_ok = False
            if len(errors) < _MAX_CHECK_ERRORS:
                errors.append(f"sha256_mismatch:{rel}")

    extra = 0
    if backup_dir.is_dir():
        for path in backup_dir.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(backup_dir).as_posix()
            if rel in listed or rel in (MANIFEST_NAME, FAILURE_MARKER_NAME):
                continue
            if any(part in EXCLUDED_FILE_NAMES for part in path.parts):
                continue
            extra += 1

    legacy_v1_counts = (
        manifest.get("manifest_version", 1) == 1
        and frozenset(manifest_counts.keys()) == _LEGACY_V1_TABLES
    )
    if integrity_ok:
        if legacy_v1_counts:
            counts_match = all(
                counts.get(key) == manifest_counts[key] for key in _LEGACY_V1_TABLES
            )
        else:
            counts_match = counts == manifest_counts
    else:
        counts_match = False
    if integrity_ok and not counts_match and len(errors) < _MAX_CHECK_ERRORS:
        compare_keys = (
            _LEGACY_V1_TABLES if legacy_v1_counts else (set(counts) | set(manifest_counts))
        )
        mismatched = sorted(
            key for key in compare_keys if counts.get(key) != manifest_counts.get(key)
        )
        errors.append("counts_mismatch:" + ",".join(mismatched[:5]))

    needs_migration = 0 < user_version < _KNOWN_LATEST_VERSION
    artifact_ok = not any(e.startswith("artifact_") for e in errors)
    ok = integrity_ok and manifest_ok and counts_match and artifact_ok
    return RestoreCheck(
        ok=ok,
        integrity_ok=integrity_ok,
        manifest_ok=manifest_ok,
        counts_match=counts_match,
        user_version=user_version,
        needs_migration=needs_migration,
        counts=counts,
        manifest_counts=manifest_counts,
        files_n=files_n,
        bytes_n=bytes_n,
        extra_files_n=extra,
        errors=tuple(errors),
    )


def restore_backup(backup_dir: Path, target: Path) -> RestoreCheck:
    """把备份恢复到**新的空目录**（绝不原地恢复真实库）。

    - backup_dir 必须是成功备份（有 manifest、无失败标记）；
    - target 必须不存在或为空目录，否则 :class:`ValueError`；
    - 只复制 manifest 列出的文件（外加 manifest 本身）——不在清单内的
      杂质文件不进恢复库；
    - 恢复后立即 :func:`restore_check` 并返回（校验不过 = 如实 ok=False）。
    """
    backup_dir = Path(backup_dir)
    target = Path(target)
    if not backup_dir.is_dir():
        msg = f"备份目录不存在: {backup_dir}"
        raise ValueError(msg)
    if (backup_dir / FAILURE_MARKER_NAME).is_file():
        msg = f"该备份带失败标记（不是成功备份，拒绝恢复）: {backup_dir}"
        raise ValueError(msg)
    manifest = _load_manifest(backup_dir)
    if manifest is None:
        msg = (
            f"备份缺 {MANIFEST_NAME}（可能是旧版 drill 备份，无清单可校验，拒绝恢复）: {backup_dir}"
        )
        raise ValueError(msg)
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        msg = f"备份 manifest 无文件清单，拒绝恢复: {backup_dir}"
        raise ValueError(msg)

    copies = []
    for rel in sorted(files):
        source = _contained_manifest_path(backup_dir, rel)
        _assert_no_symlink_components(backup_dir, Path(rel))
        out = _contained_manifest_path(target, rel)
        if not source.is_file() or source.is_symlink():
            raise ValueError("备份缺文件或包含符号链接，拒绝恢复")
        copies.append((source, out))
    manifest_src = backup_dir / MANIFEST_NAME
    if manifest_src.is_symlink():
        raise ValueError("备份 manifest 为符号链接，拒绝恢复")
    if "catalog.sqlite" not in files:
        raise ValueError("备份清单未包含资料目录，拒绝恢复")

    created_target = False
    if target.exists():
        if not target.is_dir():
            msg = f"恢复目标不是目录: {target}"
            raise ValueError(msg)
        if any(target.iterdir()):
            msg = f"恢复目标目录非空（绝不原地/合并恢复）: {target}"
            raise ValueError(msg)
    else:
        target.mkdir(parents=True)
        created_target = True

    def _cleanup_target() -> None:
        if created_target:
            shutil.rmtree(target, ignore_errors=True)
        else:
            for child in list(target.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    with contextlib.suppress(OSError):
                        child.unlink()

    try:
        for source, out in copies:
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, out)
        shutil.copy2(manifest_src, target / MANIFEST_NAME)
        check = restore_check(target)
    except BaseException:
        _cleanup_target()
        raise
    if not check.ok:
        _cleanup_target()
    return check


# ---------------------------------------------------------------------------
# 状态扫描（App「最近成功备份」展示）
# ---------------------------------------------------------------------------


def latest_backup_status(base: Path) -> dict[str, Any]:
    """扫备份基目录，返回最近成功备份与最近失败（供 /api/backup/status）。

    成功判据：目录内有 manifest.json 且无失败标记；files_present_ok 快查
    = 清单文件都在位（不重算 sha——全量哈希是 restore_check 的职责）。
    基目录不存在 → 两项皆 None（从没备份过，如实展示）。
    """
    base = Path(base)
    result: dict[str, Any] = {"latest": None, "last_failure": None}
    if not base.is_dir():
        return result
    latest: dict[str, Any] | None = None
    latest_key: tuple[str, str, str] = ("", "", "")
    last_failure: dict[str, Any] | None = None
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir():
            continue
        marker = entry / FAILURE_MARKER_NAME
        if marker.exists() or marker.is_symlink():
            error_text = "备份未完成，失败记录无法读取"
            try:
                checked_marker = _contained_manifest_path(entry, FAILURE_MARKER_NAME)
                if checked_marker != entry.resolve() / FAILURE_MARKER_NAME:
                    raise ValueError("失败记录不是原位文件")
                with checked_marker.open(encoding="utf-8") as handle:
                    error_text = handle.read(4096).strip() or "备份未完成，失败记录为空"
            except (ValueError, OSError, RuntimeError):
                pass
            last_failure = {"dir": str(entry), "error": error_text.splitlines()[-1][:200]}
            continue
        manifest = _load_manifest(entry)
        if manifest is None:
            continue
        created = str(manifest.get("created_at") or "")
        entry_key = (created, str(manifest.get("backup_id") or ""), entry.name)
        if latest is not None and entry_key <= latest_key:
            continue
        files = manifest.get("files")
        try:
            paths = (
                [_contained_manifest_path(entry, rel) for rel in files]
                if isinstance(files, dict)
                else []
            )
            files_present_ok = (
                bool(paths) and "catalog.sqlite" in files and all(path.is_file() for path in paths)
            )
        except (ValueError, OSError, RuntimeError):
            files_present_ok = False
        latest = {
            "backup_id": manifest.get("backup_id"),
            "dir": str(entry),
            "created_at": created or None,
            "files_n": len(files) if isinstance(files, dict) else 0,
            "bytes_n": (
                sum(
                    item["bytes"]
                    for item in files.values()
                    if isinstance(item, dict)
                    and isinstance(item.get("bytes"), int)
                    and item["bytes"] >= 0
                )
                if isinstance(files, dict)
                else 0
            ),
            "schema_version": manifest.get("schema_version"),
            "app_revision": manifest.get("app_revision"),
            "files_present_ok": files_present_ok,
        }
        latest_key = entry_key
    result["latest"] = latest
    result["last_failure"] = last_failure
    return result
