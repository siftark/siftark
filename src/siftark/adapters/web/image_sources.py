"""Unified lazy-loaded image attribute extraction and unrasterized chart detection."""

from __future__ import annotations

import base64
import binascii
import re
import struct
from urllib.parse import unquote_to_bytes, urljoin

from lxml.html import HtmlElement

__all__ = ["count_unrasterized_charts", "extract_image_url"]

_LAZY_ATTRS: tuple[str, ...] = (
    "data-src",
    "data-original",
    "data-actualsrc",
    "data-lazy-src",
    "data-lazyload",
)

_WIDTH_DESC_RE = re.compile(r"^(\d+(?:\.\d+)?)w$", re.IGNORECASE)
_DENSITY_DESC_RE = re.compile(r"^(\d+(?:\.\d+)?)x$", re.IGNORECASE)
_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)")
_MIN_CHART_EDGE = 64.0


def _is_tiny_data_image(uri: str) -> bool:
    """Return True for 1x1 / 2x2 tracking-pixel ``data:image/*`` URIs."""
    match = re.match(r"^data:(image/[a-z0-9.+-]+)(?:;[^,]*)?(;base64)?,(.*)$", uri, re.I | re.S)
    if match is None:
        return False
    mime = match.group(1).lower()
    is_b64 = bool(match.group(2))
    payload = match.group(3)
    if mime == "image/svg+xml":
        return True
    try:
        raw = base64.b64decode(payload, validate=False) if is_b64 else unquote_to_bytes(payload)
    except (binascii.Error, ValueError):
        return True
    if not raw:
        return True
    if mime == "image/gif" and len(raw) >= 10 and raw[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack_from("<HH", raw, 6)
        return w <= 1 or h <= 1
    if mime == "image/png" and len(raw) >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack_from(">II", raw, 16)
        return w <= 1 or h <= 1
    return mime == "image/gif" and len(raw) <= 64


def _is_placeholder(url: str) -> bool:
    stripped = url.strip()
    if not stripped:
        return True
    low = stripped.lower()
    if low.startswith(("javascript:", "about:", "blob:", "vbscript:")):
        return True
    if low.startswith("data:image/svg+xml"):
        return True
    if low.startswith("data:image/"):
        return _is_tiny_data_image(stripped)
    return False


def _parse_srcset_entries(raw: str) -> list[tuple[str, str]]:
    """Parse HTML ``srcset`` per spec without splitting commas inside URLs."""
    entries: list[tuple[str, str]] = []
    pos = 0
    length = len(raw)
    while pos < length:
        while pos < length and (raw[pos].isspace() or raw[pos] == ","):
            pos += 1
        if pos >= length:
            break
        start = pos
        while pos < length and not raw[pos].isspace():
            pos += 1
        url = raw[start:pos]
        if url.endswith(","):
            url = url.rstrip(",")
            if url:
                entries.append((url, ""))
            continue
        while pos < length and raw[pos].isspace():
            pos += 1
        desc_start = pos
        while pos < length and raw[pos] != ",":
            pos += 1
        desc = raw[desc_start:pos].strip()
        if pos < length and raw[pos] == ",":
            pos += 1
        if url:
            entries.append((url, desc))
    return entries


def _pick_srcset(raw: str | None, *, max_width: int = 2560) -> str | None:
    if not raw or not raw.strip():
        return None
    candidates: list[tuple[int, float, str]] = []
    for url, desc in _parse_srcset_entries(raw):
        url = url.strip()
        if _is_placeholder(url):
            continue
        score = 0.0
        tier = 1
        if desc:
            token = desc.split()[0]
            if m := _WIDTH_DESC_RE.match(token):
                w = float(m.group(1))
                # Prefer highest finite width within budget, falling back gracefully above budget.
                tier = 2 if w <= max_width else 0
                score = w if w <= max_width else -w
            elif m := _DENSITY_DESC_RE.match(token):
                score = float(m.group(1)) * 400.0
        candidates.append((tier, score, url))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def _absolute(url: str, base_url: str) -> str:
    return urljoin(base_url, url.strip()) if base_url else url.strip()


def extract_image_url(el: HtmlElement, base_url: str) -> str | None:
    """Extract the highest-fidelity image URL from an ``<img>`` element.

    Priority order:
    1. Lazy attributes (``data-src``, ``data-original``, ``data-actualsrc``,
       ``data-lazy-src``, ``data-lazyload``) and ``data-srcset``
    2. ``<img srcset>`` or sibling ``<source srcset / data-srcset>`` inside ``<picture>``
    3. Valid non-placeholder ``src``
    """
    for attr in _LAZY_ATTRS:
        val = (el.get(attr) or "").strip()
        if val and not _is_placeholder(val):
            return _absolute(val, base_url)

    data_srcset = _pick_srcset(el.get("data-srcset"))
    if data_srcset:
        return _absolute(data_srcset, base_url)

    srcset = _pick_srcset(el.get("srcset"))
    if srcset:
        return _absolute(srcset, base_url)

    parent = el.getparent()
    if parent is not None and isinstance(parent.tag, str) and parent.tag.lower() == "picture":
        for sibling in parent:
            if not isinstance(sibling.tag, str) or sibling.tag.lower() != "source":
                continue
            cand = _pick_srcset(sibling.get("srcset")) or _pick_srcset(sibling.get("data-srcset"))
            if cand:
                return _absolute(cand, base_url)

    src = (el.get("src") or "").strip()
    if src and not _is_placeholder(src):
        return _absolute(src, base_url)
    return None


def _parse_edge(raw: str | None) -> float | None:
    if not raw:
        return None
    if match := _NUM_RE.match(raw):
        try:
            return float(match.group(1))
        except ValueError:
            return None
    return None


def _is_chart_sized(el: HtmlElement) -> bool:
    w = _parse_edge(el.get("width"))
    h = _parse_edge(el.get("height"))
    if w is not None and h is not None:
        return w >= _MIN_CHART_EDGE and h >= _MIN_CHART_EDGE
    viewbox = el.get("viewBox") or el.get("viewbox")
    if viewbox:
        parts = re.split(r"[\s,]+", viewbox.strip())
        if len(parts) == 4:
            try:
                vw, vh = float(parts[2]), float(parts[3])
                return vw >= _MIN_CHART_EDGE and vh >= _MIN_CHART_EDGE
            except ValueError:
                return False
    style = (el.get("style") or "").lower()
    if el.tag.lower() == "canvas":
        # Treat explicit <canvas> elements without tiny dimensions as likely charts.
        return not (
            (w is not None and w < _MIN_CHART_EDGE) or (h is not None and h < _MIN_CHART_EDGE)
        )
    sw = re.search(r"width\s*:\s*(\d+(?:\.\d+)?)px", style)
    sh = re.search(r"height\s*:\s*(\d+(?:\.\d+)?)px", style)
    if sw and sh:
        return float(sw.group(1)) >= _MIN_CHART_EDGE and float(sh.group(1)) >= _MIN_CHART_EDGE
    return False


def count_unrasterized_charts(root: HtmlElement | None) -> int:
    """Count non-decorative ``<canvas>`` and inline ``<svg>`` charts in ``root``."""
    if root is None:
        return 0
    total = 0
    for el in root.iter("canvas", "svg"):
        if not isinstance(el.tag, str):
            continue
        # Skip nested SVGs inside another SVG chart.
        if el.tag.lower() == "svg":
            anc = el.getparent()
            nested = False
            while anc is not None:
                if isinstance(anc.tag, str) and anc.tag.lower() == "svg":
                    nested = True
                    break
                anc = anc.getparent()
            if nested:
                continue
        if _is_chart_sized(el):
            total += 1
    return total
