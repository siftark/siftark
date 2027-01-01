"""Reusable crash-recovery journal for staged immutable capture publications.

Writes a small JSON record under ``cache/<pending_subdir>/<capture_id>.json``
before swapping a staged capture directory and publishing resource-level
``manifest.json``. On rollback, startup, or backup drain, any capture not yet
committed to ``catalog.sqlite`` is rolled back cleanly (restoring the previous
resource manifest bytes or removing the newly created capture dir).
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from siftark.objects.layout import reject_symlinked_ancestors, require_safe_id
from siftark.objects.writer import CaptureWriter, atomic_write_bytes

__all__ = [
    "ALL_PENDING_DIRS",
    "ARTICLE_PUBLISH_PENDING_DIR",
    "BROWSER_PAGE_PENDING_DIR",
    "BROWSER_X_PENDING_DIR",
    "IMAGE_REPAIR_PENDING_DIR",
    "capture_publish_lock",
    "iter_all_pending_dirs",
    "recover_all_pending_journals",
    "recover_pending_journal",
    "write_pending_journal",
]

BROWSER_X_PENDING_DIR = Path("cache") / "browser-x-pending"
BROWSER_PAGE_PENDING_DIR = Path("cache") / "browser-page-pending"
IMAGE_REPAIR_PENDING_DIR = Path("cache") / "article-repair-pending"
ARTICLE_PUBLISH_PENDING_DIR = Path("cache") / "article-publish-pending"
ALL_PENDING_DIRS: tuple[Path, ...] = (
    BROWSER_X_PENDING_DIR,
    BROWSER_PAGE_PENDING_DIR,
    IMAGE_REPAIR_PENDING_DIR,
    ARTICLE_PUBLISH_PENDING_DIR,
)

_PUBLISH_LOCK_REL = Path("cache") / ".capture-publish.lock"
_LOCK_STATE = threading.local()


@contextmanager
def capture_publish_lock(root: Path, *, timeout: float = 10.0) -> Iterator[None]:
    """Cross-process exclusive lock coordinating capture publish and crash recovery.

    Hold across pending-journal creation, manifest/capture publish, DB commit,
    and journal cleanup so concurrent recovery never rolls back an in-flight
    capture. Re-entrant within the same thread for the same resolved root.
    """
    if os.name != "posix":
        yield
        return
    import fcntl

    root_path = Path(root)
    lock_path = root_path / _PUBLISH_LOCK_REL
    reject_symlinked_ancestors(root_path, lock_path)
    if lock_path.is_symlink():
        raise ValueError("unsafe_journal")
    key = lock_path.resolve()
    held: dict[Path, tuple[int, int]] = getattr(_LOCK_STATE, "held", None)
    if held is None:
        held = {}
        _LOCK_STATE.held = held
    if key in held:
        fd, depth = held[key]
        held[key] = (fd, depth + 1)
        try:
            yield
        finally:
            cur_fd, cur_depth = held[key]
            held[key] = (cur_fd, cur_depth - 1)
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    acquired = False
    try:
        until = time.monotonic() + max(0.0, float(timeout))
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    from siftark.service.backup import BackupWindowTimeout

                    raise BackupWindowTimeout("资料发布锁被占用，请稍后重试") from None
                time.sleep(0.05)
        held[key] = (fd, 1)
        yield
    finally:
        held.pop(key, None)
        if acquired:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


def iter_all_pending_dirs() -> tuple[Path, ...]:
    """Return core pending journal dirs plus validated plugin ``pending_dirs``."""
    dirs: list[Path] = list(ALL_PENDING_DIRS)
    seen: set[Path] = set(dirs)
    from siftark.plugins import get_plugins

    for plugin in get_plugins():
        for raw_dir in plugin.pending_dirs:
            if not isinstance(raw_dir, str) or not raw_dir or "\x00" in raw_dir or "\\" in raw_dir:
                continue
            rel = Path(raw_dir)
            if rel.is_absolute() or ".." in rel.parts or rel == Path("."):
                continue
            if rel not in seen:
                seen.add(rel)
                dirs.append(rel)
    return tuple(dirs)


def write_pending_journal(
    root: Path,
    pending_rel_dir: Path,
    *,
    resource_id: str,
    capture_id: str,
    previous_capture_id: str | None,
    created_resource: bool,
    old_manifest_bytes: bytes | None,
) -> Path:
    """Persist a journal entry atomically prior to swapping the staged capture dir."""
    pending_dir = root / pending_rel_dir
    reject_symlinked_ancestors(root, pending_dir)
    pending_dir.mkdir(parents=True, exist_ok=True)
    pending_file = pending_dir / f"{capture_id}.json"
    payload = json.dumps(
        {
            "resource_id": resource_id,
            "capture_id": capture_id,
            "previous": previous_capture_id,
            "created_resource": created_resource,
            "manifest": old_manifest_bytes.hex() if old_manifest_bytes is not None else None,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    atomic_write_bytes(pending_file, payload)
    return pending_file


def recover_pending_journal(
    db: sqlite3.Connection,
    root: Path,
    pending_rel_dir: Path,
    *,
    capture_id: str | None = None,
) -> None:
    """Reconcile uncommitted capture publications recorded in ``pending_rel_dir``.

    When ``capture_id`` is provided, only that capture's journal file is processed.
    """
    pending_dir = root / pending_rel_dir
    if not pending_dir.exists():
        return
    reject_symlinked_ancestors(root, pending_dir)
    if not pending_dir.is_dir():
        raise ValueError("unsafe_journal")
    target_name = (
        f"{require_safe_id(capture_id, field='capture_id')}.json"
        if capture_id is not None
        else None
    )
    entries = (
        [pending_dir / target_name]
        if target_name is not None
        else sorted(p for p in pending_dir.iterdir() if p.suffix == ".json")
    )
    for entry in entries:
        if not entry.exists() and not entry.is_symlink():
            continue
        if entry.is_symlink():
            raise ValueError("unsafe_journal")
        record = json.loads(entry.read_bytes())
        rid = require_safe_id(record["resource_id"], field="resource_id")
        cid = require_safe_id(record["capture_id"], field="capture_id")
        if db.execute("SELECT 1 FROM captures WHERE capture_id=?", (cid,)).fetchone():
            entry.unlink(missing_ok=True)
            continue
        writer = CaptureWriter(root, rid, cid)
        reject_symlinked_ancestors(root, writer.manifest_path)
        if writer.manifest_path.exists():
            disk = json.loads(writer.manifest_path.read_bytes())
            if disk.get("capture_id") == cid:
                if record["manifest"] is not None:
                    old = bytes.fromhex(record["manifest"])
                    if json.loads(old).get("capture_id") != record["previous"]:
                        raise ValueError("invalid_journal")
                    atomic_write_bytes(writer.manifest_path, old)
                else:
                    writer.manifest_path.unlink(missing_ok=True)
        if writer.capture_dir.exists():
            reject_symlinked_ancestors(root, writer.capture_dir)
            if writer.capture_dir.is_dir():
                shutil.rmtree(writer.capture_dir)
        if record.get("created_resource") and not db.execute(
            "SELECT 1 FROM resources WHERE resource_id=?", (rid,)
        ).fetchone():
            with suppress(OSError):
                writer.capture_dir.parent.rmdir()
            with suppress(OSError):
                writer.resource_dir.rmdir()
        entry.unlink(missing_ok=True)


def recover_all_pending_journals(db: sqlite3.Connection, root: Path) -> None:
    """Reconcile all staged capture journals before any snapshot, backup, or write."""
    with capture_publish_lock(root):
        for rel_dir in iter_all_pending_dirs():
            recover_pending_journal(db, root, rel_dir)
