"""Reusable crash-recovery journal for staged immutable capture publications.

Writes a small JSON record under ``cache/<pending_subdir>/<capture_id>.json``
before swapping a staged capture directory and publishing resource-level
``manifest.json``. On rollback, startup, or backup drain, any capture not yet
committed to ``catalog.sqlite`` is rolled back cleanly (restoring the previous
resource manifest bytes or removing the newly created capture dir).
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import suppress
from pathlib import Path

from siftark.objects.layout import reject_symlinked_ancestors, require_safe_id
from siftark.objects.writer import CaptureWriter, atomic_write_bytes

__all__ = [
    "ALL_PENDING_DIRS",
    "ARTICLE_PUBLISH_PENDING_DIR",
    "BROWSER_PAGE_PENDING_DIR",
    "BROWSER_X_PENDING_DIR",
    "IMAGE_REPAIR_PENDING_DIR",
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
    for rel_dir in ALL_PENDING_DIRS:
        recover_pending_journal(db, root, rel_dir)
