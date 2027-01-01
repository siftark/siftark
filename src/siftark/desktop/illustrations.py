"""Attach page-local, validated raster images to the same anchors as the web reader."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from siftark.application.markdown import _LINK_RE, _unescaped_codespans
from siftark.application.reading import source_layout, source_markdown
from siftark.service import translation
from siftark.service.image_admission import (
    AdmittedImage,
    ImageAdmissionError,
    admit_displayable_image,
    capture_display_images,
)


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
    pictures = [
        img for img in capture_display_images(db, root, rid, cid) if img.kind != "video_cover"
    ]
    assets = {a.rel_path: a for a in pictures}
    markdown = (source_markdown(db, root, rid, cid) or "") if pictures or not docs else ""
    if not pictures and not markdown and not any("![" in b["text"] for b in docs):
        return [], []
    if not docs and first and "![" not in markdown:
        return [_asset(img) for img in pictures], []
    if "![" in markdown and originals is None:
        try:
            originals = translation.source_blocks(db, cid)
        except translation.TranslationError:
            # No partial anchor matching against a truncated document.
            markdown = ""
    by_id = {b["id"]: b for b in docs}
    originals = originals or [{**b, "doc_id": b["id"]} for b in docs]
    layout = source_layout({"source_markdown": markdown}, originals)
    seen: set[Path] = set()
    lookup: dict[str, dict] = {}

    def figure(token: str) -> dict:
        match = _LINK_RE.fullmatch(token)
        if not match:
            return {"path": None, "caption": "", "status": "图片标记不完整"}
        ref = match["url"]
        if ref not in lookup:
            img = assets.get(ref)
            if img is None and not ref.startswith(("/", "\\")) and ":" not in ref:
                # Old captures can use an exact ../ reference relative to the registered
                # source. Never join strings into a filesystem path in either client.
                try:
                    img = admit_displayable_image(db, root, rid, cid, ref)
                except ImageAdmissionError:
                    img = None
            if img:
                seen.add(img.abs_path)
                lookup[ref] = _asset(img)
            else:
                lookup[ref] = {"path": None, "status": "图片未保存在本机"}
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
    appendix.extend(_asset(img) for img in pictures if img.abs_path not in seen)
    return leading, appendix


def _asset(img: AdmittedImage) -> dict:
    path = status = None
    if img.is_svg:
        status = "SVG 原件不在阅读区内显示"
    elif img.abs_path.is_file():
        path = str(img.abs_path)
    else:
        status = "本机图片文件缺失"
    return {"path": path, "status": status, "caption": ""}
