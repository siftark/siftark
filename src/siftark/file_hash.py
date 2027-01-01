"""SHA-256 and byte length of the same file stream."""

from __future__ import annotations

import hashlib
from pathlib import Path


def sha256_and_size(path: str | Path) -> tuple[str, int]:
    """Hash and count a single open stream, including large media and model weights."""
    digest = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as source:
        while chunk := source.read(64 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def sha256_file(path: str | Path) -> str:
    return sha256_and_size(path)[0]
