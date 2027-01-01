"""Appearance storage for both clients. Only the web route accepts a new banner."""

from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path
from typing import Literal, get_args

from siftark.objects import atomic_write_bytes

Theme = Literal["system", "light", "dark"]
CHOICES = get_args(Theme)
_MAX_APPEARANCE_BYTES = 2048


def _acquire_appearance_lock(root: Path, timeout: float) -> int:
    """获取库根外观写锁（flock LOCK_EX，跨实例/跨进程；T02r1/T02-01）。

    锁文件 ``appearance.lock`` 内容无意义、仅作协调点；symlink 一律拒
    （O_NOFOLLOW）。等待超时抛 OSError（调用方如实 409），不无限阻塞。
    """
    lock_path = root / "appearance.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise
            time.sleep(0.02)


def _read_appearance(root: Path) -> dict:
    path = root / "appearance.json"
    try:
        if path.is_symlink() or path.stat().st_size > _MAX_APPEARANCE_BYTES:
            return {}
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def saved_theme(root: Path) -> str:
    value = _read_appearance(root).get("theme")
    return value if isinstance(value, str) and value in CHOICES else "system"


def _clean_banner(value: object) -> dict | None:
    """已存 banner 值 → 规范化 dict；形态不符（含历史垃圾）按无 banner。"""
    if not isinstance(value, dict):
        return None
    kind = value.get("kind")
    if kind == "none":
        return {"kind": "none"}
    if kind != "asset":
        return None
    rid, cid, path = value.get("rid"), value.get("cid"), value.get("path")
    if not (isinstance(rid, str) and isinstance(cid, str) and isinstance(path, str)):
        return None
    return {"kind": "asset", "rid": rid, "cid": cid, "path": path}


def saved_banner(root: Path) -> dict | None:
    """读回已存 banner（无/损坏 → None；SSR 预检另行做归属/在盘复查）。"""
    return _clean_banner(_read_appearance(root).get("banner"))


def update_appearance(
    root: Path, *, theme: Theme | None, banner: dict | None = None, timeout: float = 10.0
) -> dict:
    """Merge a validated theme or an admitted image while holding the shared file lock."""
    fd = _acquire_appearance_lock(root, timeout)
    try:
        current = _read_appearance(root)
        merged: dict = {}
        selected = theme if theme is not None else current.get("theme")
        if isinstance(selected, str) and selected in CHOICES:
            merged["theme"] = selected
        picture = _clean_banner(banner if banner is not None else current.get("banner"))
        if picture is not None:
            merged["banner"] = picture
        path = root / "appearance.json"
        if path.is_symlink():
            raise OSError("unsafe appearance path")
        atomic_write_bytes(path, (json.dumps(merged, ensure_ascii=False) + "\n").encode())
        return {"theme": "system", **merged}
    finally:
        os.close(fd)
