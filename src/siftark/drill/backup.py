"""库根备份（任务卡 P1-T12）：整目录复制，排除 cache/。

备份语义 = **内容资产**：catalog.sqlite、policy/、objects/、articles/、
sites.md、articles.md、assets/、jobs/、exports/ 全保；cache/ 子目录
（临时媒体，按政策本就不长期保留）不备份。

前提（脚本开头即注）：Phase 1 单用户命令驱动，备份期间**无并发写**。
SQLite 备份安全靠复制前 checkpoint：catalog.sqlite-wal 存在时先跑
``PRAGMA wal_checkpoint(TRUNCATE)``，把已提交事务全部并回主库文件，
再复制——恢复侧只靠主库文件即完整。

失败语义：任何异常如实上抛（由 run_drill 记为失败步骤）；失败时目标
目录可能残留部分副本，保留现场供排查，不假装成功（铁律 6）。
"""

from __future__ import annotations

import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

__all__ = ["EXCLUDED_TOP_DIRS", "BackupReport", "backup_library"]

#: 排除的顶层子目录（仅库根第一层；cache/ = 临时媒体，不是内容资产）
EXCLUDED_TOP_DIRS = frozenset({"cache"})


@dataclass(frozen=True, slots=True)
class BackupReport:
    """一次备份的结果统计。"""

    files_copied: int
    bytes_copied: int
    duration_ms: int


def checkpoint_wal(catalog: Path) -> None:
    """catalog.sqlite-wal 存在时跑 ``PRAGMA wal_checkpoint(TRUNCATE)``。

    把 WAL 中已提交事务并回主库文件并把 wal 截断为 0 字节，保证随后
    复制的主库文件自含全部数据。wal 文件不存在（journal 非 WAL 或已
    checkpoint）则不动。
    """
    wal = catalog.with_name(catalog.name + "-wal")
    if not wal.is_file():
        return
    conn = sqlite3.connect(catalog)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()


def backup_library(root: Path, dest: Path) -> BackupReport:
    """整目录复制库根到 dest（dest 必须预先不存在，绝不覆盖）。

    - 排除顶层 ``cache/`` 子目录，其余全保（文件 + 目录树逐项复制）；
    - 复制前对 catalog.sqlite 做 WAL checkpoint（见 :func:`checkpoint_wal`）；
    - files/bytes 统计按**复制完成后**对 dest 的实测（= 实际备下的内容）。
    """
    root = Path(root)
    dest = Path(dest)
    if not root.is_dir():
        raise FileNotFoundError(f"库根不存在或不是目录: {root}")
    catalog = root / "catalog.sqlite"
    if not catalog.is_file():
        raise FileNotFoundError(f"库根缺 catalog.sqlite（不是有效库根）: {root}")
    if dest.exists():
        raise FileExistsError(f"备份目标已存在（不覆盖）: {dest}")
    root_resolved = root.resolve()
    dest_resolved = dest.resolve()
    if dest_resolved == root_resolved or dest_resolved.is_relative_to(root_resolved):
        raise ValueError(f"备份目标不能位于库根内: {dest}")

    checkpoint_wal(catalog)
    start = time.monotonic_ns()
    dest.mkdir(parents=True)
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            raise ValueError(f"备份源包含符号链接（拒绝跟随）: {entry.name}")
        if entry.name in EXCLUDED_TOP_DIRS and entry.is_dir():
            continue
        target = dest / entry.name
        if entry.is_dir():
            for node in entry.rglob("*"):
                if node.is_symlink():
                    raise ValueError(f"备份源包含符号链接（拒绝跟随）: {node.relative_to(root)}")
            shutil.copytree(entry, target, symlinks=True)
        else:
            shutil.copy2(entry, target)

    files = 0
    size = 0
    for path in dest.rglob("*"):
        if path.is_file():
            files += 1
            size += path.stat().st_size
    duration_ms = (time.monotonic_ns() - start) // 1_000_000
    return BackupReport(files_copied=files, bytes_copied=size, duration_ms=duration_ms)
