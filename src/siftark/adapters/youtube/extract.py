"""dump-single-json 解析与选轨（任务卡 R02-S01）：只探测不下载。

元信息投影（YtProbe）：标题 / 上传者 / 时长 / 直播标记 / 字幕轨清单
（subtitles=人工上传轨，automatic_captions=平台自动语音识别轨与平台翻译轨）。

字幕属性三值（证据性质标记，进 manifest.provenance.method；口径与
bilibili/meta.py 对齐）：

- dump-json ``subtitles`` 键 → ``manual``（人工上传）；
- ``automatic_captions`` 键 → ``auto_generated``；其中语言码为「跨语言
  翻译对」（≥3 段连字符，如 ``zh-Hans-en``）→ ``machine_translated``；
- **拿不准的一律标 auto_generated，不猜**：YouTube 翻译对也有两段形态
  （``de-en``），仅凭语言码无法与区域变体（``pt-BR``）区分——两段形态
  如实归 auto_generated，不猜成翻译（残差在 method 编码里偏保守）。

选轨优先序（任务卡「语言优先 zh>en>首轨」）：zh 系（zh-Hans > zh-CN >
zh > 其他 zh 变体）> en 系 > 其他语言（按 lang_key 字典序保证确定性）；
同语言内 manual > auto_generated > machine_translated。

视频号形态：YouTube 视频 ID 恒为 11 字符 ``[A-Za-z0-9_-]``（与
service/video._YT_VIDEO_RE 同口径）。播放列表 token（PL/FL/OL/RD… 前缀，
长度不一）不是视频号——pipeline 层据此拒绝播放列表资源。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

__all__ = [
    "AUTO_GENERATED",
    "MACHINE_TRANSLATED",
    "MANUAL",
    "VIDEO_ID_RE",
    "YtProbe",
    "YtTrack",
    "extract_subtitle_url",
    "is_video_id",
    "parse_dump_json",
    "select_subtitle_track",
    "watch_url",
]

#: 字幕属性三值（证据性质标记，进 manifest.provenance.method）
MANUAL = "manual"
AUTO_GENERATED = "auto_generated"
MACHINE_TRANSLATED = "machine_translated"

#: YouTube 视频 ID 形态（service/video.py 同款；fullmatch 用）
VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")

#: zh 系语言码的精确优先序（zh-Hans > zh-CN > zh > 其他 zh 变体）
_ZH_EXACT_PRIORITY: tuple[str, ...] = ("zh-hans", "zh-cn", "zh")

#: 直播/首播状态值（dump-json live_status 字段）：此刻没有稳定的可获取
#: 字幕/内容形态 → pipeline 层如实 unavailable
_LIVE_STATUSES = frozenset({"is_live", "is_upcoming", "post_live"})


@dataclass(frozen=True, slots=True)
class YtTrack:
    """一条字幕轨道（探测结果；轨道 URL 不入本投影——不入 manifest）。"""

    lang_key: str
    lang_display: str
    kind: str
    ext: str


@dataclass(frozen=True, slots=True)
class YtProbe:
    """YouTube 视频元信息（dump-single-json 的本卡投影）。"""

    video_id: str | None
    title: str
    uploader: str
    duration_s: float
    is_live: bool
    description: str
    tracks: tuple[YtTrack, ...]
    thumbnail_url: str | None = None
    thumbnail_urls: tuple[str, ...] = ()
    upload_date: str | None = None
    timestamp: int | float | None = None
    chapters: tuple[dict[str, object], ...] = ()


def _normalize_thumbnail_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url:
        return None
    if url.startswith("//"):
        url = f"https:{url}"
    if url.startswith(("https://", "http://")):
        return url
    return None


def _extract_thumbnail_urls(data: dict) -> tuple[str, ...]:
    scored: list[tuple[tuple[float, float], int, str]] = []
    seen: set[str] = set()

    primary = _normalize_thumbnail_url(data.get("thumbnail"))
    raw_thumbs = data.get("thumbnails")
    if isinstance(raw_thumbs, list):
        for idx, item in enumerate(raw_thumbs):
            if not isinstance(item, dict):
                continue
            url = _normalize_thumbnail_url(item.get("url"))
            if not url:
                continue
            pref_raw = item.get("preference")
            pref = (
                float(pref_raw)
                if isinstance(pref_raw, (int, float)) and not isinstance(pref_raw, bool)
                else 0.0
            )
            w = item.get("width")
            h = item.get("height")
            area = (
                float(w) * float(h)
                if isinstance(w, (int, float))
                and not isinstance(w, bool)
                and isinstance(h, (int, float))
                and not isinstance(h, bool)
                and w > 0
                and h > 0
                else 0.0
            )
            scored.append(((pref, area), -idx, url))

    scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    ordered: list[str] = []
    if primary:
        ordered.append(primary)
        seen.add(primary)
    for _score, _neg_idx, url in scored:
        if url not in seen:
            ordered.append(url)
            seen.add(url)
    return tuple(ordered)


def is_video_id(native_id: str) -> bool:
    """native_id 是否为 11 字符视频号（播放列表/频道 token → False）。"""
    return VIDEO_ID_RE.fullmatch(native_id) is not None


def watch_url(video_id: str) -> str:
    """11 字符视频号 → 规范 watch 页 URL（探测目标由视频号重建，不透传任意 URL）。"""
    return f"https://www.youtube.com/watch?v={video_id}"


def _is_translation_pair(lang_key: str) -> bool:
    """语言码是否为跨语言翻译对（≥3 段连字符，如 zh-Hans-en）。"""
    return len(lang_key.split("-")) >= 3


def _tracks(raw: object, default_kind: str) -> list[YtTrack]:
    """subtitles / automatic_captions 的 dict 形态 → YtTrack 列表。"""
    tracks: list[YtTrack] = []
    if not isinstance(raw, dict):
        return tracks
    for lang_key, entries in raw.items():
        kind = default_kind
        if default_kind == AUTO_GENERATED and _is_translation_pair(str(lang_key)):
            kind = MACHINE_TRANSLATED
        first: dict = {}
        if isinstance(entries, list) and entries and isinstance(entries[0], dict):
            first = entries[0]
        tracks.append(
            YtTrack(
                lang_key=str(lang_key),
                lang_display=str(first.get("name") or lang_key),
                kind=kind,
                ext=str(first.get("ext") or ""),
            )
        )
    return tracks


_ALLOWED_SUBTITLE_HOST_SUFFIXES = ("youtube.com", "googlevideo.com")


def _is_safe_subtitle_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or "\x00" in url or any(ch.isspace() for ch in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return None
    if port not in (None, 443):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return None
    if not any(
        host == suffix or host.endswith("." + suffix) for suffix in _ALLOWED_SUBTITLE_HOST_SUFFIXES
    ):
        return None
    return url


def extract_subtitle_url(raw_meta: dict, lang_key: str, *, auto: bool) -> str | None:
    """Return a validated HTTPS YouTube subtitle URL from ``dump_json`` (json3 preferred)."""
    bucket = raw_meta.get("automatic_captions" if auto else "subtitles")
    if not isinstance(bucket, dict):
        return None
    entries = bucket.get(lang_key)
    if not isinstance(entries, list):
        return None
    vtt_url: str | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ext = str(entry.get("ext") or "").lower()
        if ext not in ("json3", "vtt"):
            continue
        url = _is_safe_subtitle_url(entry.get("url"))
        if url is None:
            continue
        if ext == "json3":
            return url
        if vtt_url is None:
            vtt_url = url
    return vtt_url


def parse_dump_json(data: dict) -> YtProbe:
    """yt-dlp dump-single-json dict → YtProbe（缺失字段回空值，不虚构）。

    ``is_live``：``is_live`` 布尔真或 ``live_status`` ∈ {is_live,
    is_upcoming, post_live}——直播与首播都没有稳定字幕轨可取。
    """
    manual = _tracks(data.get("subtitles"), MANUAL)
    auto = _tracks(data.get("automatic_captions"), AUTO_GENERATED)
    live_status = data.get("live_status")
    is_live = bool(data.get("is_live")) or (
        isinstance(live_status, str) and live_status in _LIVE_STATUSES
    )
    thumbnails = _extract_thumbnail_urls(data)
    raw_upload_date = data.get("upload_date")
    upload_date = (
        raw_upload_date.strip()
        if isinstance(raw_upload_date, str) and raw_upload_date.strip()
        else None
    )
    raw_ts = data.get("timestamp")
    timestamp = (
        raw_ts
        if not isinstance(raw_ts, bool) and isinstance(raw_ts, (int, float))
        else None
    )
    raw_chapters = data.get("chapters")
    chapters = (
        tuple(dict(item) for item in raw_chapters if isinstance(item, dict))
        if isinstance(raw_chapters, list)
        else ()
    )
    return YtProbe(
        video_id=data.get("id") if isinstance(data.get("id"), str) else None,
        title=str(data.get("title") or ""),
        uploader=str(data.get("uploader") or data.get("channel") or ""),
        duration_s=float(data.get("duration") or 0),
        is_live=is_live,
        description=str(data.get("description") or ""),
        tracks=tuple(manual + auto),
        thumbnail_url=thumbnails[0] if thumbnails else None,
        thumbnail_urls=thumbnails,
        upload_date=upload_date,
        timestamp=timestamp,
        chapters=chapters,
    )


def _lang_rank(lang_key: str) -> tuple[int, int, str]:
    """语言码 → 排序键：zh 系(0，精确优先序内再分) > en 系(1) > 其他(2)。"""
    lowered = lang_key.lower()
    if lowered.startswith("zh"):
        for rank, pref in enumerate(_ZH_EXACT_PRIORITY):
            if lowered == pref:
                return (0, rank, lowered)
        return (0, len(_ZH_EXACT_PRIORITY), lowered)
    if lowered.startswith("en"):
        return (1, 0, lowered)
    return (2, 0, lowered)


_KIND_RANK: dict[str, int] = {MANUAL: 0, AUTO_GENERATED: 1, MACHINE_TRANSLATED: 2}


def select_subtitle_track(tracks: tuple[YtTrack, ...]) -> YtTrack | None:
    """Select track: original/auto before machine-translated, then zh > en > first."""
    if not tracks:
        return None
    return min(
        tracks,
        key=lambda t: (
            1 if t.kind == MACHINE_TRANSLATED else 0,
            _lang_rank(t.lang_key),
            _KIND_RANK[t.kind],
            t.lang_key,
        ),
    )
