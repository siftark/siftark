"""Attach page-local, validated raster images to the same anchors as the web reader."""

from __future__ import annotations

import sqlite3
import threading
import weakref
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from siftark.application.markdown import _LINK_RE, _unescaped_codespans
from siftark.application.reading import source_layout, source_markdown
from siftark.i18n import tr
from siftark.objects.layout import UnsafePathError, reject_symlinked_ancestors
from siftark.service import translation
from siftark.service.image_admission import (
    AdmittedImage,
    ImageAdmissionError,
    admit_displayable_image,
    capture_display_images,
)

_MAX_ILLUS_CACHE = 64
_ILLUS_LOCK = threading.Lock()


@dataclass
class _CaptureIllustrationCache:
    pictures: tuple[AdmittedImage, ...]
    markdown: str
    markdown_loaded: bool
    source_blocks: list[dict] | None
    source_blocks_loaded: bool = False
    ref_cache: dict[str, AdmittedImage | None] = field(default_factory=dict)


_ILLUS_CACHE: weakref.WeakKeyDictionary[
    sqlite3.Connection, OrderedDict[tuple, _CaptureIllustrationCache]
] = weakref.WeakKeyDictionary()


def clear_illustrations_cache() -> None:
    """Clear the bounded in-process illustrations cache (used by tests)."""
    with _ILLUS_LOCK:
        _ILLUS_CACHE.clear()


def _cache_key(db: sqlite3.Connection, root: Path, rid: str, cid: str) -> tuple | None:
    is_persistent_ro = bool(getattr(db, "_siftark_persistent_ro", False))
    if not is_persistent_ro and getattr(db, "in_transaction", False):
        return None
    try:
        weakref.ref(db)
    except TypeError:
        return None
    try:
        dv = int(db.execute("PRAGMA data_version").fetchone()[0])
        total_changes = int(getattr(db, "total_changes", 0))
    except (sqlite3.Error, TypeError, ValueError):
        return None
    return (str(root), rid, cid, dv, total_changes)


def _image_spans(text: str):
    if "![" not in text:
        return
    code = [(m.start(), m.end()) for m in _unescaped_codespans(text)]
    for link in _LINK_RE.finditer(text):
        if link["bang"] and not any(link.start() < b and a < link.end() for a, b in code):
            yield link


def illustrations(
    db: sqlite3.Connection,
    root: Path,
    rid: str,
    cid: str,
    docs: list[dict],
    *,
    first: bool,
    originals: list[dict] | None,
) -> tuple[list[dict], list[dict]]:
    """Supply standalone pictures, inline segments and an explicitly separate appendix."""
    root_resolved = root.resolve()
    cache_key = _cache_key(db, root, rid, cid)
    cached: _CaptureIllustrationCache | None = None
    if cache_key is not None:
        with _ILLUS_LOCK:
            conn_cache = _ILLUS_CACHE.get(db)
            if conn_cache is not None:
                cached = conn_cache.get(cache_key)
                if cached is not None:
                    conn_cache.move_to_end(cache_key)
    if cached is None:
        pictures = tuple(
            img for img in capture_display_images(db, root, rid, cid) if img.kind != "video_cover"
        )
        should_load_md = bool(pictures or not docs)
        markdown = (source_markdown(db, root, rid, cid) or "") if should_load_md else ""
        if cache_key is not None:
            cached = _CaptureIllustrationCache(
                pictures=pictures,
                markdown=markdown,
                markdown_loaded=should_load_md,
                source_blocks=None,
            )
            with _ILLUS_LOCK:
                conn_cache = _ILLUS_CACHE.get(db)
                if conn_cache is None:
                    conn_cache = OrderedDict()
                    _ILLUS_CACHE[db] = conn_cache
                conn_cache[cache_key] = cached
                conn_cache.move_to_end(cache_key)
                while len(conn_cache) > _MAX_ILLUS_CACHE:
                    conn_cache.popitem(last=False)
    else:
        pictures = cached.pictures
        if not cached.markdown_loaded and not docs:
            markdown = source_markdown(db, root, rid, cid) or ""
            with _ILLUS_LOCK:
                cached.markdown = markdown
                cached.markdown_loaded = True
        else:
            markdown = cached.markdown
    assets = {a.rel_path: a for a in pictures}
    if not pictures and not markdown and not any("![" in b["text"] for b in docs):
        return [], []
    if not docs and first and "![" not in markdown:
        return [_asset(img, root_resolved) for img in pictures], []
    if "![" in markdown and originals is None:
        if cached is not None and cached.source_blocks_loaded:
            if cached.source_blocks is None:
                markdown = ""
            else:
                originals = list(cached.source_blocks)
        else:
            try:
                loaded_blocks = translation.source_blocks(db, cid)
                originals = list(loaded_blocks)
                if cached is not None:
                    with _ILLUS_LOCK:
                        cached.source_blocks = loaded_blocks
                        cached.source_blocks_loaded = True
            except translation.TranslationError:
                # No partial anchor matching against a truncated document.
                markdown = ""
                if cached is not None:
                    with _ILLUS_LOCK:
                        cached.source_blocks = None
                        cached.source_blocks_loaded = True
    by_id = {b["id"]: b for b in docs}
    originals = originals or [{**b, "doc_id": b["id"]} for b in docs]
    layout = source_layout({"source_markdown": markdown}, originals)
    seen: set[Path] = set()
    lookup: dict[str, dict] = {}

    def figure(token: str) -> dict:
        match = _LINK_RE.fullmatch(token)
        if not match:
            return {
                "path": None,
                "caption": "",
                "status": tr("图片标记不完整", "Incomplete image reference"),
            }
        ref = match["url"]
        if ref not in lookup:
            img = assets.get(ref)
            if img is None and not ref.startswith(("/", "\\")) and ":" not in ref:
                # Old captures can use an exact ../ reference relative to the registered
                # source. Never join strings into a filesystem path in either client.
                found_in_cache = False
                if cached is not None:
                    with _ILLUS_LOCK:
                        if ref in cached.ref_cache:
                            img = cached.ref_cache[ref]
                            found_in_cache = True
                if not found_in_cache:
                    try:
                        img = admit_displayable_image(db, root, rid, cid, ref)
                    except ImageAdmissionError:
                        img = None
                    if cached is not None:
                        with _ILLUS_LOCK:
                            cached.ref_cache[ref] = img
            if img:
                seen.add(img.abs_path)
                lookup[ref] = _asset(img, root_resolved)
            else:
                lookup[ref] = {
                    "path": None,
                    "status": tr("图片未保存在本机", "Image not saved locally"),
                }
        caption = " · ".join(dict.fromkeys(filter(None, (match["text"], match["title"]))))
        return {**lookup[ref], "caption": caption[:500]}

    def pieces(text: str) -> list:
        output = []
        pos = 0
        for link in _image_spans(text):
            if link.start() > pos:
                output.append(text[pos : link.start()])
            output.append(figure(link.group()))
            pos = link.end()
        if output and pos < len(text):
            output.append(text[pos:])
        return output

    leading = [figure(md) for md in layout.leading] if first else []
    for side, placements in (("before", layout.before), ("after", layout.after)):
        for doc_id, links in placements.items():
            figures = [figure(md) for _, md in links]
            if doc_id in by_id:
                by_id[doc_id][side] = figures
    for block in originals:
        if block["kind"] in ("code", "code_block"):
            continue
        doc = by_id.get(block["doc_id"])
        if doc is None:
            # Count assets on other pages as placed, without sending their content.
            for link in _image_spans(block["text"]):
                figure(link.group())
            continue
        if parts := pieces(doc["text"]):
            doc["parts"] = parts
            if doc.get("translated"):
                doc["translated_parts"] = pieces(doc["translated"])
    if not first:
        return [], []
    appendix = [figure(md) for _, md in sorted(layout.unlocated)]
    appendix.extend(_asset(img, root_resolved) for img in pictures if img.abs_path not in seen)
    return leading, appendix


def _asset(img: AdmittedImage, root_resolved: Path) -> dict:
    path = status = None
    if img.is_svg:
        status = tr("SVG 原件不在阅读区内显示", "SVG files are not rendered inline in the reader")
    else:
        target = img.abs_path
        try:
            reject_symlinked_ancestors(root_resolved, target)
            if (
                not target.is_symlink()
                and target.resolve().is_relative_to(root_resolved)
                and target.is_file()
            ):
                path = str(target)
            elif not target.exists() and not target.is_symlink():
                status = tr("本机图片文件缺失", "Local image file is missing")
            else:
                status = tr("本机图片路径不可用", "Local image path is unavailable")
        except (OSError, UnsafePathError, ValueError):
            status = tr("本机图片路径不可用", "Local image path is unavailable")
    return {"path": path, "status": status, "caption": ""}
