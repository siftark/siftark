"""Bounded reads shared by text imports, source files and media verification."""

from pathlib import Path


def read_limited(path: Path, limit_bytes: int) -> bytes:
    """有限读取（R14-T01r1 REV04）：至多读 ``limit_bytes + 1`` 字节即返回。

    +1 使调用方能区分"恰好等于上限"与"超上限"（配合 stat 预检共同防
    "检查后增长"）。读取前不做 stat——上限语义完全由本次读取长度决定。
    文件不存在/不可读按 OSError 原样抛给调用方。
    """
    with path.open("rb") as fh:
        return fh.read(limit_bytes + 1)
