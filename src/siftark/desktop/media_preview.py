"""Bounded, read-only offline avatar and card thumbnail resolution for the native desktop."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path

from siftark.objects.layout import UnsafePathError, reject_symlinked_ancestors
from siftark.plugins import get_vault_provider
from siftark.service.image_admission import (
    capture_display_images,
    safe_registered_artifact_path,
)

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_MAX_AVATAR_BYTES = 2 * 1024 * 1024
_MAX_AVATAR_DIM = 512
_MAX_CACHE_ENTRIES = 512

_cache_lock = threading.Lock()
_avatar_cache: OrderedDict[tuple[str, str], tuple[int, int, str | None]] = OrderedDict()


def clear_avatar_cache() -> None:
    """Clear the bounded in-process avatar cache (used by tests)."""
    with _cache_lock:
        _avatar_cache.clear()


def _verify_avatar_file(
    target: Path, boundary_root: Path, cache_key: tuple[str, str]
) -> str | None:
    if os.path.normpath(str(target)) != str(target):
        return None
    if os.path.normpath(str(boundary_root)) != str(boundary_root):
        return None
    if target.is_symlink() or not target.is_file():
        return None
    try:
        if not target.is_relative_to(boundary_root):
            return None
        reject_symlinked_ancestors(boundary_root, target)
        st = target.stat()
    except (OSError, UnsafePathError, ValueError):
        return None
    if st.st_size <= 0 or st.st_size > _MAX_AVATAR_BYTES:
        return None

    with _cache_lock:
        cached = _avatar_cache.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            _avatar_cache.move_to_end(cache_key)
            return cached[2]

    resolved: str | None = None
    suffix = target.suffix.lower()
    if suffix in (".webp", ".jpg", ".jpeg", ".png"):
        from siftark.media.image_verify import verify_image

        try:
            with target.open("rb") as fh:
                data = fh.read(_MAX_AVATAR_BYTES + 1)
            if 0 < len(data) <= _MAX_AVATAR_BYTES:
                import io

                from PIL import Image

                with Image.open(io.BytesIO(data)) as header:
                    if (
                        header.width <= _MAX_AVATAR_DIM
                        and header.height <= _MAX_AVATAR_DIM
                        and getattr(header, "n_frames", 1) == 1
                    ):
                        verified = verify_image(data, suffix)
                        if (
                            verified.frames == 1
                            and verified.width <= _MAX_AVATAR_DIM
                            and verified.height <= _MAX_AVATAR_DIM
                        ):
                            resolved = str(target)
        except Exception:  # noqa: BLE001 — reject corrupted, animated, or bomb headers
            resolved = None

    with _cache_lock:
        _avatar_cache[cache_key] = (st.st_mtime_ns, st.st_size, resolved)
        _avatar_cache.move_to_end(cache_key)
        while len(_avatar_cache) > _MAX_CACHE_ENTRIES:
            _avatar_cache.popitem(last=False)
    return resolved


def resolve_capture_avatar(
    db: sqlite3.Connection, root: Path, rid: str, cid: str | None
) -> str | None:
    """Resolve a verified capture-local ``x_avatar`` artifact saved with a browser_x clip."""
    if not cid:
        return None
    row = db.execute(
        "SELECT path FROM artifacts WHERE capture_id=? AND kind='x_avatar' LIMIT 1", (cid,)
    ).fetchone()
    if not row:
        return None
    rel = row["path"]
    target = safe_registered_artifact_path(
        root, rid, cid, rel, require_capture_subtree=True
    )
    if target is None:
        return None
    return _verify_avatar_file(target, root, ("capture", f"{root}:{rid}/{cid}/{rel}"))


def resolve_x_avatar(
    handle: str | None,
    *,
    sample: bool,
    db: sqlite3.Connection | None = None,
    root: Path | None = None,
    rid: str | None = None,
    cid: str | None = None,
) -> str | None:
    """Resolve an offline X creator avatar: capture-local first, then local vault fallback.

    Strict read-only allowlist:
    - Always returns None in sample mode.
    - Accepts only validated single-segment ASCII handles (1..15 chars).
    - Rejects symlinks anywhere between boundary root and target file.
    - Requires a static JPEG/PNG/WEBP image <= 2 MiB and <= 512x512 px.
    - Never polls, scans directories, touches the network, or executes vault JS.
    """
    if sample:
        return None
    if db is not None and root is not None and rid is not None and cid is not None:
        local = resolve_capture_avatar(db, root, rid, cid)
        if local is not None:
            return local
    if not handle:
        return None
    candidate = handle.strip().lstrip("@")
    if not _HANDLE_RE.fullmatch(candidate):
        return None
    slug = candidate.lower()
    provider = get_vault_provider()
    if provider is None or provider.resolve_avatar is None:
        return None
    try:
        target = provider.resolve_avatar(slug)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(target, Path) or target.is_symlink() or not target.is_file():
        return None
    boundary = target.parent
    if boundary.is_symlink() or not boundary.is_dir():
        return None
    return _verify_avatar_file(target, boundary, (str(boundary), slug))


def _prefers_contain(path: Path, kind: str) -> bool:
    """Use Contain for screenshots, diagrams, or extreme aspect ratios to avoid clipping."""
    if kind == "screenshot":
        return True
    try:
        from PIL import Image

        with Image.open(path) as img:
            w, h = img.size
            if w <= 0 or h <= 0:
                return True
            ratio = w / h
            return ratio >= 1.5 or ratio < 0.85
    except Exception:  # noqa: BLE001 — fall back safely to uncropped Contain
        return True


def resolve_card_media(
    db: sqlite3.Connection,
    root: Path,
    rid: str,
    cid: str | None,
) -> tuple[str | None, bool, int]:
    """Return (thumbnail_path, use_contain, image_count) from admitted capture images only."""
    if not cid:
        return None, False, 0
    pictures = capture_display_images(db, root, rid, cid)
    valid = [img for img in pictures if not img.is_svg and img.abs_path.is_file()]
    if not valid:
        return None, False, 0
    first = valid[0]
    try:
        reject_symlinked_ancestors(root.resolve(), first.abs_path)
    except UnsafePathError:
        return None, False, 0
    return str(first.abs_path), _prefers_contain(first.abs_path, first.kind), len(valid)
