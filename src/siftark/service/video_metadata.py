"""Schema v9 video metadata artifact, catalog supplement fallback, and title cleanup.

Stores bounded, redacted structured video metadata (duration, publish date or
timestamp, description, chapters) without raw yt-dlp JSON, signed URLs, cookies,
headers, or local host paths.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from siftark.export.public_text import safe_text, sanitize_urls_in_text
from siftark.identity import CanonicalIdentity, strip_tracking_params
from siftark.objects.writer import ArtifactRecord, CaptureWriter
from siftark.plugins import get_platform_plugin, iter_platform_plugins
from siftark.service.capture_select import resolve_artifact_path

__all__ = [
    "MAX_CHAPTERS",
    "MAX_CHAPTER_TITLE_CHARS",
    "MAX_DESCRIPTION_CHARS",
    "VIDEO_METADATA_ARTIFACT_KIND",
    "VIDEO_METADATA_FILENAME",
    "VIDEO_METADATA_SCHEMA",
    "VIDEO_META_SUPPLEMENT_PREFIX",
    "canonical_source_url",
    "clean_video_title",
    "is_dirty_video_title",
    "normalize_video_metadata",
    "read_video_metadata",
    "write_video_metadata_artifact",
    "write_video_metadata_supplement",
]

VIDEO_METADATA_ARTIFACT_KIND = "video_metadata"
VIDEO_METADATA_FILENAME = "video-metadata.json"
VIDEO_METADATA_SCHEMA = "siftark.video_metadata/v1"
VIDEO_META_SUPPLEMENT_PREFIX = "video_meta_supplement:"

MAX_DESCRIPTION_CHARS = 16_000
MAX_CHAPTERS = 200
MAX_CHAPTER_TITLE_CHARS = 300
_MAX_METADATA_ARTIFACT_BYTES = 512 * 1024

_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_UPLOAD_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_YOUTUBE_SUFFIX_RE = re.compile(r"\s*[-|–—]\s*YouTube\s*$", re.IGNORECASE)
_MIN_EPOCH_S = 631_152_000.0  # 1990-01-01T00:00:00Z
_MAX_EPOCH_S = 4_102_444_800.0  # 2100-01-01T00:00:00Z


def _redact_bounded(
    raw: object,
    *,
    limit: int,
    library_root: str | Path | None = None,
    strip_newlines: bool = False,
) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.replace("\x00", "")
    if strip_newlines:
        text = " ".join(text.split())
    else:
        text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    # Bound before expensive regex redaction, then bound again after substitution.
    head = text[: limit * 2] if len(text) > limit * 2 else text
    redacted = sanitize_urls_in_text(safe_text(head, library_root), library_root)
    return redacted[:limit].strip()


def _normalize_duration(raw: object) -> int | float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        return None
    if isinstance(raw, int):
        return raw
    rounded = round(val, 3)
    return int(rounded) if rounded.is_integer() else rounded


def _normalize_published_at(
    *,
    published_at: object = None,
    upload_date: object = None,
    timestamp: object = None,
) -> str | None:
    if isinstance(published_at, str):
        text = published_at.strip()
        if m := _DATE_ONLY_RE.fullmatch(text):
            try:
                date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                return text
            except ValueError:
                pass
        if m := _UPLOAD_DATE_RE.fullmatch(text):
            try:
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                date(y, mo, d)
                return f"{y:04d}-{mo:02d}-{d:02d}"
            except ValueError:
                pass
        if "T" in text:
            try:
                iso = text[:-1] + "+00:00" if text.endswith("Z") else text
                dt = datetime.fromisoformat(iso)
                if dt.tzinfo is not None:
                    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                return dt.date().isoformat()
            except ValueError:
                pass
    if not isinstance(timestamp, bool) and isinstance(timestamp, (int, float)):
        ts = float(timestamp)
        if math.isfinite(ts) and _MIN_EPOCH_S <= ts <= _MAX_EPOCH_S:
            return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(upload_date, str):
        raw_date = upload_date.strip()
        if m := _UPLOAD_DATE_RE.fullmatch(raw_date):
            try:
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                date(y, mo, d)
                return f"{y:04d}-{mo:02d}-{d:02d}"
            except ValueError:
                pass
        if m := _DATE_ONLY_RE.fullmatch(raw_date):
            try:
                date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                return raw_date
            except ValueError:
                pass
    return None


_MAX_CHAPTER_MS = 1_000_000_000_000  # safely within u64 (~31.7 years)


def _to_ms(ms_val: object, sec_val: object) -> int | None:
    if not isinstance(ms_val, bool) and isinstance(ms_val, (int, float)):
        val = float(ms_val)
        if math.isfinite(val) and 0 <= val <= _MAX_CHAPTER_MS:
            return int(round(val))
    if not isinstance(sec_val, bool) and isinstance(sec_val, (int, float)):
        val = float(sec_val)
        if math.isfinite(val) and 0 <= val <= (_MAX_CHAPTER_MS / 1000.0):
            return int(round(val * 1000.0))
    return None


def _normalize_chapters(
    raw_chapters: object,
    *,
    library_root: str | Path | None = None,
) -> list[dict[str, int | str | None]]:
    if not isinstance(raw_chapters, Sequence) or isinstance(raw_chapters, (str, bytes)):
        return []
    out: list[dict[str, int | str | None]] = []
    for item in raw_chapters:
        if not isinstance(item, Mapping):
            continue
        start_ms = _to_ms(item.get("start_ms"), item.get("start_time"))
        if start_ms is None:
            continue
        end_ms = _to_ms(item.get("end_ms"), item.get("end_time"))
        if end_ms is not None and end_ms < start_ms:
            end_ms = None
        title = _redact_bounded(
            item.get("title"),
            limit=MAX_CHAPTER_TITLE_CHARS,
            library_root=library_root,
            strip_newlines=True,
        )
        if not title:
            continue
        out.append({"start_ms": start_ms, "end_ms": end_ms, "title": title})
    out.sort(key=lambda ch: (int(ch["start_ms"] or 0), str(ch["title"])))
    return out[:MAX_CHAPTERS]


def normalize_video_metadata(
    *,
    duration_s: object = None,
    duration_estimated: bool = False,
    published_at: object = None,
    upload_date: object = None,
    timestamp: object = None,
    description: object = None,
    chapters: object = None,
    library_root: str | Path | None = None,
) -> dict[str, Any]:
    """Build a bounded, redacted ``siftark.video_metadata/v1`` payload dict."""
    return {
        "schema": VIDEO_METADATA_SCHEMA,
        "duration_s": _normalize_duration(duration_s),
        "duration_estimated": bool(duration_estimated),
        "published_at": _normalize_published_at(
            published_at=published_at,
            upload_date=upload_date,
            timestamp=timestamp,
        ),
        "description": _redact_bounded(
            description,
            limit=MAX_DESCRIPTION_CHARS,
            library_root=library_root,
            strip_newlines=False,
        ),
        "chapters": _normalize_chapters(chapters, library_root=library_root),
    }


def _coerce_metadata_mapping(
    data: Mapping[str, Any],
    *,
    library_root: str | Path | None = None,
) -> dict[str, Any]:
    return normalize_video_metadata(
        duration_s=data.get("duration_s", data.get("duration")),
        duration_estimated=bool(data.get("duration_estimated", False)),
        published_at=data.get("published_at"),
        upload_date=data.get("upload_date"),
        timestamp=data.get("timestamp"),
        description=data.get("description"),
        chapters=data.get("chapters"),
        library_root=library_root,
    )


def write_video_metadata_artifact(
    writer: CaptureWriter,
    data: Mapping[str, Any],
    *,
    library_root: str | Path | None = None,
) -> ArtifactRecord:
    """Persist normalized ``video-metadata.json`` via ``CaptureWriter``."""
    payload = _coerce_metadata_mapping(data, library_root=library_root)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return writer.write_artifact(
        kind=VIDEO_METADATA_ARTIFACT_KIND,
        filename=VIDEO_METADATA_FILENAME,
        data=encoded,
        mime="application/json",
    )


def write_video_metadata_supplement(
    conn: sqlite3.Connection,
    capture_id: str,
    data: Mapping[str, Any],
    *,
    library_root: str | Path | None = None,
) -> dict[str, Any]:
    """Store normalized fallback metadata under ``catalog_meta`` for a capture."""
    payload = _coerce_metadata_mapping(data, library_root=library_root)
    key = f"{VIDEO_META_SUPPLEMENT_PREFIX}{capture_id}"
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    owns_tx = not conn.in_transaction
    if owns_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO catalog_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, encoded),
        )
        if owns_tx:
            conn.commit()
    except BaseException:
        if owns_tx and conn.in_transaction:
            conn.rollback()
        raise
    return payload


def read_video_metadata(
    conn: sqlite3.Connection,
    library_root: str | Path,
    capture_id: str,
) -> dict[str, Any] | None:
    """Read ``video_metadata`` artifact first, falling back to ``catalog_meta`` supplement."""
    row = conn.execute(
        "SELECT c.resource_id, a.path FROM artifacts a "
        "JOIN captures c ON c.capture_id = a.capture_id "
        "WHERE a.capture_id = ? AND a.kind = ? "
        "ORDER BY a.created_at DESC, a.artifact_id DESC LIMIT 1",
        (capture_id, VIDEO_METADATA_ARTIFACT_KIND),
    ).fetchone()
    if row is not None:
        try:
            path = resolve_artifact_path(Path(library_root), row["resource_id"], row["path"])
            if path.is_file() and path.stat().st_size <= _MAX_METADATA_ARTIFACT_BYTES:
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, Mapping) and parsed.get("schema") == VIDEO_METADATA_SCHEMA:
                    return _coerce_metadata_mapping(parsed, library_root=library_root)
        except (OSError, ValueError, TypeError, UnicodeDecodeError):
            pass

    key = f"{VIDEO_META_SUPPLEMENT_PREFIX}{capture_id}"
    sup_row = conn.execute("SELECT value FROM catalog_meta WHERE key = ?", (key,)).fetchone()
    if sup_row is None or not sup_row[0]:
        return None
    raw_sup = str(sup_row[0])
    if len(raw_sup.encode("utf-8")) > _MAX_METADATA_ARTIFACT_BYTES:
        return None
    try:
        parsed = json.loads(raw_sup)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, Mapping) or parsed.get("schema") != VIDEO_METADATA_SCHEMA:
        return None
    return _coerce_metadata_mapping(parsed, library_root=library_root)


def _match_plugin_for_url(url: str | None):
    if not url:
        return None
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not host:
        return None
    for plugin in iter_platform_plugins():
        if host in plugin.hosts or any(host.endswith(suf) for suf in plugin.host_suffixes):
            return plugin
    return None


def clean_video_title(
    title: str | None,
    *,
    platform: str | None = None,
    url: str | None = None,
) -> str | None:
    """Normalize whitespace and strip trailing platform suffixes via built-in/plugin hooks."""
    if not isinstance(title, str):
        return None
    cleaned = " ".join(title.replace("\x00", "").split())
    if not cleaned:
        return None
    if platform == "youtube" or (platform is None and url and "youtu" in url.lower()):
        stripped = _YOUTUBE_SUFFIX_RE.sub("", cleaned).strip()
        if stripped:
            cleaned = stripped
    plugin = get_platform_plugin(platform) if platform else _match_plugin_for_url(url)
    if plugin is not None and plugin.clean_title is not None:
        try:
            candidate = plugin.clean_title(cleaned)
        except Exception:
            candidate = cleaned
        if isinstance(candidate, str) and candidate.strip():
            cleaned = " ".join(candidate.replace("\x00", "").split())
    elif platform is None and url is None:
        # Without explicit platform/URL context, still allow built-in YouTube suffix cleanup.
        stripped = _YOUTUBE_SUFFIX_RE.sub("", cleaned).strip()
        if stripped:
            cleaned = stripped
    return cleaned or None


_GENERIC_VIDEO_TITLES: frozenset[str] = frozenset(
    {
        "youtube",
        "youtu.be",
        "www.youtube.com",
        "m.youtube.com",
        "youtube.com",
        "video",
        "untitled",
    }
)


def canonical_source_url(raw_url: str, key: CanonicalIdentity) -> str:
    """Resolve canonical watch/source URL from a ``CanonicalIdentity`` (never bare IDs)."""
    if key.platform == "web":
        return key.native_id
    if key.platform == "youtube":
        from siftark.adapters.youtube.extract import is_video_id, watch_url

        if is_video_id(key.native_id):
            return watch_url(key.native_id)
    plugin = get_platform_plugin(key.platform)
    if plugin is not None and plugin.build_playback is not None:
        pb = plugin.build_playback(key.native_id, key.part_id, extra=key.extra)
        if isinstance(pb, dict) and isinstance(pb.get("watch_url"), str) and pb["watch_url"]:
            return pb["watch_url"]
    return strip_tracking_params(raw_url)


def _looks_like_raw_url_title(text: str, url: str | None = None) -> bool:
    lower = text.casefold()
    if lower.startswith(("http://", "https://")):
        return True
    if url:
        clean_url = url.strip().casefold()
        if lower == clean_url:
            return True
        stripped_scheme = re.sub(r"^https?://", "", clean_url).rstrip("/")
        if stripped_scheme and lower.rstrip("/") == stripped_scheme:
            return True
        try:
            host = (urlsplit(url).hostname or "").casefold()
        except ValueError:
            host = ""
        if host and lower in (host, host.removeprefix("www.")):
            return True
    return False


def is_dirty_video_title(
    existing_title: str | None,
    incoming_clean_title: str | None,
    *,
    platform: str | None = None,
    url: str | None = None,
) -> bool:
    """Return True when a standard video adapter should replace ``resources.title``."""
    if not incoming_clean_title or not incoming_clean_title.strip():
        return False
    incoming = " ".join(incoming_clean_title.split())
    if existing_title is None or not existing_title.strip():
        return True
    existing = existing_title.strip()
    normalized_existing = " ".join(existing_title.split())
    if normalized_existing == incoming:
        return existing_title != incoming
    cleaned_existing = clean_video_title(existing, platform=platform, url=url)
    if cleaned_existing is not None and cleaned_existing != existing:
        return True
    lower = existing.casefold()
    if lower in _GENERIC_VIDEO_TITLES:
        return incoming.casefold() != lower
    if _looks_like_raw_url_title(existing, url=url):
        return not _looks_like_raw_url_title(incoming, url=url)
    if platform:
        plat_lower = platform.strip().casefold()
        placeholders = {plat_lower, f"{plat_lower}书签", f"{plat_lower} 书签"}
        plugin = get_platform_plugin(platform)
        if plugin is not None and plugin.label:
            label_lower = plugin.label.strip().casefold()
            placeholders.update({label_lower, f"{label_lower}书签", f"{label_lower} 书签"})
        if lower in placeholders:
            return incoming.casefold() not in placeholders
    return False
