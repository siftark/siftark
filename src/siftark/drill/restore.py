"""备份恢复（任务卡 P1-T12）：把备份目录整树复制到全新空目录。

恢复目标（dest）必须不存在，或是**空目录**——绝不向已有内容的目录
合并复制（防止把恢复演成对既有库的污染）。恢复出的目录即一个可直接
离线打开的完整库根（catalog.sqlite 主库文件在备份时已 checkpoint，
无需 wal 即自含全部数据）。
"""

from __future__ import annotations

import shutil
from pathlib import Path

__all__ = ["restore_library"]


def restore_library(backup: Path, dest: Path) -> None:
    """把 backup 整树复制到 dest（dest 不得已存在内容）。

    - backup 必须是存在的目录；
    - dest 存在且非目录 → NotADirectoryError；存在且非空 →
      FileExistsError；不存在 → 连同父目录创建；
    - 复制完成后 dest 是可离线打开的完整库根。
    """
    backup = Path(backup)
    dest = Path(dest)
    if not backup.is_dir():
        raise FileNotFoundError(f"备份目录不存在: {backup}")
    if dest.exists():
        if not dest.is_dir():
            raise NotADirectoryError(f"恢复目标不是目录: {dest}")
        if any(dest.iterdir()):
            raise FileExistsError(f"恢复目标目录非空（拒绝合并复制）: {dest}")
    else:
        dest.mkdir(parents=True)
    shutil.copytree(backup, dest, dirs_exist_ok=True)
