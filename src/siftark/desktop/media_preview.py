"""Bounded, read-only offline avatar and card thumbnail resolution for the native desktop."""

from __future__ import annotations

import contextlib
import hashlib
import os
import queue
import re
import sqlite3
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path

from siftark.objects.layout import UnsafePathError, reject_symlinked_ancestors
from siftark.plugins import get_vault_provider
from siftark.service.image_admission import (
    AdmittedImage,
    capture_display_images,
    safe_registered_artifact_path,
)

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_MAX_AVATAR_BYTES = 2 * 1024 * 1024
_MAX_AVATAR_DIM = 512
_MAX_CACHE_ENTRIES = 512
_THUMB_MAX_EDGE = 720
_THUMB_QUALITY = 82
_THUMB_MAX_WORKERS = 2
_THUMB_QUEUE_MAX = 64
_MIN_CARD_EDGE = 96
_MAX_CARD_ASPECT = 3.5
_MIN_SCRAPED_BYTES = 4096
_SCRAPED_ADAPTERS = frozenset({"browser_page", "browser_clip"})
_UNSET = object()

_cache_lock = threading.Lock()
_avatar_cache: OrderedDict[tuple[str, str], tuple[int, int, str | None]] = OrderedDict()
_contain_cache: OrderedDict[tuple[str, int, int, str], bool] = OrderedDict()
_thumb_cache: OrderedDict[tuple[str, str, int, int], str | None] = OrderedDict()
_admit_dim_cache: OrderedDict[tuple[str, int, int, str, bool], bool] = OrderedDict()
_thumb_inflight: set[tuple[str, str, int, int]] = set()
_thumb_cond = threading.Condition(_cache_lock)
_thumb_queue: queue.Queue[tuple[Path, Path, Path, Path, tuple[str, str, int, int]]] = queue.Queue(
    maxsize=_THUMB_QUEUE_MAX
)
_thumb_pool_lock = threading.Lock()
_thumb_threads: list[threading.Thread] = []


def clear_avatar_cache() -> None:
    """Clear the bounded in-process avatar cache (used by tests)."""
    with _cache_lock:
        _avatar_cache.clear()


def clear_media_caches() -> None:
    """Clear bounded in-process avatar, contain, and thumbnail caches (used by tests)."""
    with _cache_lock:
        _avatar_cache.clear()
        _contain_cache.clear()
        _thumb_cache.clear()
        _admit_dim_cache.clear()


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


def _verify_capture_avatar_rel(root: Path, rid: str, cid: str, rel: str) -> str | None:
    target = safe_registered_artifact_path(
        root, rid, cid, rel, require_capture_subtree=True
    )
    if target is None:
        return None
    return _verify_avatar_file(target, root, ("capture", f"{root}:{rid}/{cid}/{rel}"))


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
    return _verify_capture_avatar_rel(root, rid, cid, row["path"])


def resolve_x_avatar(
    handle: str | None,
    *,
    sample: bool,
    db: sqlite3.Connection | None = None,
    root: Path | None = None,
    rid: str | None = None,
    cid: str | None = None,
    avatar_rel_path: object = _UNSET,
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
    if avatar_rel_path is not _UNSET:
        if (
            isinstance(avatar_rel_path, str)
            and root is not None
            and rid is not None
            and cid is not None
        ):
            local = _verify_capture_avatar_rel(root, rid, cid, avatar_rel_path)
            if local is not None:
                return local
    elif db is not None and root is not None and rid is not None and cid is not None:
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
        st = path.stat()
    except OSError:
        return True
    cache_key = (str(path), st.st_mtime_ns, st.st_size, kind)
    with _cache_lock:
        cached = _contain_cache.get(cache_key)
        if cached is not None:
            _contain_cache.move_to_end(cache_key)
            return cached
    try:
        from PIL import Image

        with Image.open(path) as img:
            w, h = img.size
            if w <= 0 or h <= 0:
                prefers = True
            else:
                ratio = w / h
                prefers = ratio > 2.1 or ratio < 0.85
    except Exception:  # noqa: BLE001 — fall back safely to uncropped Contain
        prefers = True
    with _cache_lock:
        _contain_cache[cache_key] = prefers
        _contain_cache.move_to_end(cache_key)
        while len(_contain_cache) > _MAX_CACHE_ENTRIES:
            _contain_cache.popitem(last=False)
    return prefers


def wait_for_thumbnails(timeout: float = 5.0) -> bool:
    """Wait until queued background thumbnail generations drain (used by tests)."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _thumb_cond:
        while _thumb_inflight:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _thumb_cond.wait(remaining)
        return True


def _build_card_thumbnail_sync(
    src: Path,
    root_resolved: Path,
    thumb_path: Path,
    thumbs_dir: Path,
    cache_key: tuple[str, str, int, int],
) -> None:
    tmp_name: str | None = None
    try:
        cache_dir = thumbs_dir.parent
        if cache_dir.is_symlink() or thumbs_dir.is_symlink() or thumb_path.is_symlink():
            return
        if cache_dir.exists() or thumbs_dir.exists() or thumb_path.exists():
            reject_symlinked_ancestors(root_resolved, thumb_path)
        if thumb_path.is_file():
            thumb_st = thumb_path.stat()
            if thumb_st.st_size > 0 and thumb_path.is_relative_to(root_resolved):
                with _cache_lock:
                    _thumb_cache[cache_key] = str(thumb_path)
                    _thumb_cache.move_to_end(cache_key)
                    while len(_thumb_cache) > _MAX_CACHE_ENTRIES:
                        _thumb_cache.popitem(last=False)
                return

        from PIL import Image, ImageOps

        with Image.open(src) as img:
            w, h = img.size
            if w <= 0 or h <= 0:
                return
            if max(w, h) <= _THUMB_MAX_EDGE:
                with _cache_lock:
                    _thumb_cache[cache_key] = None
                    _thumb_cache.move_to_end(cache_key)
                    while len(_thumb_cache) > _MAX_CACHE_ENTRIES:
                        _thumb_cache.popitem(last=False)
                return
            if getattr(img, "is_animated", False):
                img.seek(0)
            work = img.copy()
        with contextlib.suppress(Exception):
            work = ImageOps.exif_transpose(work)
        has_alpha = "A" in work.mode or "transparency" in work.info
        if work.mode not in (("RGBA",) if has_alpha else ("RGB",)):
            work = work.convert("RGBA" if has_alpha else "RGB")
        work.thumbnail((_THUMB_MAX_EDGE, _THUMB_MAX_EDGE), Image.Resampling.LANCZOS)

        thumbs_dir.mkdir(parents=True, exist_ok=True)
        reject_symlinked_ancestors(root_resolved, thumbs_dir)
        if thumbs_dir.is_symlink() or not thumbs_dir.is_relative_to(root_resolved):
            return
        if thumb_path.is_symlink():
            return
        fd, tmp_name = tempfile.mkstemp(dir=thumbs_dir, prefix=".tmp-", suffix=".webp")
        with os.fdopen(fd, "wb") as fh:
            work.save(fh, format="WEBP", quality=_THUMB_QUALITY, method=4)
            fh.flush()
        os.replace(tmp_name, thumb_path)
        tmp_name = None
        result = str(thumb_path)
        with _cache_lock:
            _thumb_cache[cache_key] = result
            _thumb_cache.move_to_end(cache_key)
            while len(_thumb_cache) > _MAX_CACHE_ENTRIES:
                _thumb_cache.popitem(last=False)
    except Exception:  # noqa: BLE001 — read-only FS, decode error, or bomb falls back to original
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _thumb_worker() -> None:
    while True:
        src, root_resolved, thumb_path, thumbs_dir, cache_key = _thumb_queue.get()
        try:
            _build_card_thumbnail_sync(src, root_resolved, thumb_path, thumbs_dir, cache_key)
        finally:
            with _thumb_cond:
                _thumb_inflight.discard(cache_key)
                _thumb_cond.notify_all()
            _thumb_queue.task_done()


def _schedule_card_thumbnail(
    src: Path,
    root_resolved: Path,
    thumb_path: Path,
    thumbs_dir: Path,
    cache_key: tuple[str, str, int, int],
) -> None:
    with _thumb_cond:
        if cache_key in _thumb_inflight:
            return
        _thumb_inflight.add(cache_key)
    try:
        _thumb_queue.put_nowait((src, root_resolved, thumb_path, thumbs_dir, cache_key))
    except queue.Full:
        with _thumb_cond:
            _thumb_inflight.discard(cache_key)
            _thumb_cond.notify_all()
        return
    with _thumb_pool_lock:
        alive = [t for t in _thumb_threads if t.is_alive()]
        _thumb_threads[:] = alive
        while len(_thumb_threads) < _THUMB_MAX_WORKERS:
            worker = threading.Thread(
                target=_thumb_worker,
                name=f"card-thumb-{len(_thumb_threads)}",
                daemon=True,
            )
            worker.start()
            _thumb_threads.append(worker)


def _ensure_card_thumbnail(src: Path, root: Path) -> str:
    """Serve cached <=720px WEBP thumb immediately, or build in background & return original."""
    try:
        root_resolved = root.resolve()
        st = src.stat()
    except OSError:
        return str(src)
    digest = hashlib.sha256(
        f"{src}:{st.st_mtime_ns}:{st.st_size}:{_THUMB_MAX_EDGE}".encode()
    ).hexdigest()[:24]
    cache_dir = root_resolved / "cache"
    thumbs_dir = cache_dir / "thumbs"
    thumb_path = thumbs_dir / f"{digest}_{_THUMB_MAX_EDGE}.webp"
    try:
        if cache_dir.is_symlink() or thumbs_dir.is_symlink() or thumb_path.is_symlink():
            return str(src)
        if cache_dir.exists() or thumbs_dir.exists() or thumb_path.exists():
            reject_symlinked_ancestors(root_resolved, thumb_path)
        if thumb_path.is_file():
            thumb_st = thumb_path.stat()
            if thumb_st.st_size > 0 and thumb_path.is_relative_to(root_resolved):
                return str(thumb_path)
    except (OSError, UnsafePathError, ValueError):
        return str(src)

    cache_key = (str(root_resolved), str(src), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if cache_key in _thumb_cache:
            _thumb_cache.move_to_end(cache_key)
            cached = _thumb_cache[cache_key]
            if cached is None:
                return str(src)

    _schedule_card_thumbnail(src, root_resolved, thumb_path, thumbs_dir, cache_key)
    return str(src)


def _passes_card_filter(path: Path, kind: str, *, is_scraped: bool) -> bool:
    """Reject tiny/extreme-aspect sticker strips on non-cover images while keeping covers."""
    if kind == "video_cover":
        return True
    try:
        st = path.stat()
    except OSError:
        return False
    if is_scraped and st.st_size < _MIN_SCRAPED_BYTES:
        return False
    cache_key = (str(path), st.st_mtime_ns, st.st_size, kind, is_scraped)
    with _cache_lock:
        cached = _admit_dim_cache.get(cache_key)
        if cached is not None:
            _admit_dim_cache.move_to_end(cache_key)
            return cached
    ok = False
    try:
        from PIL import Image

        with Image.open(path) as img:
            w, h = img.size
            if w >= _MIN_CARD_EDGE and h >= _MIN_CARD_EDGE:
                ratio = max(w / h, h / w)
                ok = ratio <= _MAX_CARD_ASPECT
    except Exception:  # noqa: BLE001 — unreadable or malformed image excluded from card media
        ok = False
    with _cache_lock:
        _admit_dim_cache[cache_key] = ok
        _admit_dim_cache.move_to_end(cache_key)
        while len(_admit_dim_cache) > _MAX_CACHE_ENTRIES:
            _admit_dim_cache.popitem(last=False)
    return ok


def resolve_card_media(
    db: sqlite3.Connection,
    root: Path,
    rid: str,
    cid: str | None,
    *,
    sample: bool = False,
    use_thumb: bool = True,
    is_video: bool = False,
    adapter: str | None = None,
    pictures: Sequence[AdmittedImage] | None = None,
) -> tuple[str | None, bool, int]:
    """Return (thumbnail_path, use_contain, image_count) from admitted capture images only."""
    if not cid:
        return None, False, 0
    if adapter is None:
        row = db.execute(
            "SELECT c.adapter, r.content_type FROM captures c "
            "JOIN resources r ON r.resource_id=c.resource_id WHERE c.capture_id=?",
            (cid,),
        ).fetchone()
        if row is not None:
            adapter = row["adapter"] or ""
            if not is_video and row["content_type"] == "video":
                is_video = True
    is_scraped = (adapter or "") in _SCRAPED_ADAPTERS
    raw_pictures = (
        capture_display_images(db, root, rid, cid) if pictures is None else pictures
    )
    ordered = sorted(
        raw_pictures,
        key=lambda img: 0 if img.kind == "video_cover" else 1,
    )
    valid = [
        img
        for img in ordered
        if not img.is_svg
        and img.abs_path.is_file()
        and _passes_card_filter(img.abs_path, img.kind, is_scraped=is_scraped)
    ]
    if not valid:
        return None, False, 0
    first = valid[0]
    try:
        reject_symlinked_ancestors(root.resolve(), first.abs_path)
    except UnsafePathError:
        return None, False, 0
    use_contain = _prefers_contain(first.abs_path, first.kind)
    if use_thumb and not sample:
        thumb = _ensure_card_thumbnail(first.abs_path, root)
    else:
        thumb = str(first.abs_path)
    return thumb, use_contain, len(valid)
