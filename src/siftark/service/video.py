"""视频来源链接与续看进度（R02-T16，对应 R01-13）。

两条职责（全部字面 SQL + 参数绑定；读函数零事务；写函数单事务）：

1. **来源链接** ``source_link``：用**已登记的公开 URL** 组装「打开原视频」
   入口——优先由 ``resources.native_id``（+part_id）重建平台 canonical
   （无分享参数、无追踪串），不可靠重建时回退登记的
   ``captures.resolved_page_url`` → ``captures.submitted_url``。
   **绝不返回临时签名媒体 URL 或凭证**（本模块根本不读媒体域 URL，
   只碰 resources/captures 的公开页面字段；出厂 URL 一律校验 http(s)）。
   时间定位（「从此处观看」）：仅已验证支持可靠时间参数的来源置
   ``supports_time=True``（当前=B站 BV 视频页 ``?t=<秒>``，任务卡给定）；
   其余平台如实返回 False+说明，绝不伪装已定位播放。
2. **续看进度** ``save_watch_position`` / ``watch_position`` /
   ``duration_ms``：读写 ``capture_progress`` 的 media track
   （契约 §1.1：position JSON=``{"artifact_id","ms"}``，绑定 capture 与
   媒体资产）。恢复校验口径=该 capture documents 的 ``max(end_ms)``
   （契约 v1.1 ④）：无 span 即无时长（needs_reposition=True，提示重新
   选择）、超出时长或绑定资产已消失 → needs_reposition=True，其余可恢复。
   重抓产生新 capture 后不自动套用旧进度（表按 capture_id 主键隔离）。
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from urllib.parse import urlsplit

from siftark.media.retention import KIND_AUDIO, KIND_VIDEO
from siftark.service.capture_select import UnknownCapture

__all__ = [
    "PLAYABLE_KINDS",
    "SourceLink",
    "UnknownArtifact",
    "UnknownResource",
    "WatchPosition",
    "duration_ms",
    "format_timecode",
    "playback_descriptor",
    "save_watch_position",
    "source_link",
    "watch_position",
]

#: 可绑定播放进度的 artifacts kind（与 webui/mediaapi 服务口径一致）
PLAYABLE_KINDS = frozenset({KIND_AUDIO, KIND_VIDEO})

#: 与 DDL 默认一致的 UTC 时间戳表达式
_TIMESTAMP_SQL = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


class UnknownResource(Exception):
    """资源不存在（source_link 的 resource_id 无行）。"""


class UnknownArtifact(Exception):
    """artifacts 无此 artifact_id 行。"""


# ------------------------------------------------------------------ 数据形态


@dataclass(frozen=True, slots=True)
class SourceLink:
    """「打开原视频」入口（仅公开页面 URL，零临时媒体 URL、零凭证）。

    - ``url``/``origin``：最终采用的公开 URL 及其来源
      （``canonical``=由 native_id 重建；``resolved_page_url``/
      ``submitted_url``=登记值原样）。
    - ``supports_time``：来源是否**已验证**支持可靠时间参数定位。
    - ``time_url``：t_ms 给出且 supports_time 时的定位 URL；否则 None。
    - ``t_ms``/``t_label``：请求的时间（毫秒/人读形态，供不支持时展示与复制）。
    - ``note``：不支持时间定位时的如实说明（支持时为 None）。
    """

    url: str
    origin: str
    supports_time: bool
    time_url: str | None
    t_ms: int | None
    t_label: str | None
    note: str | None


@dataclass(frozen=True, slots=True)
class WatchPosition:
    """一个 capture 的媒体播放进度（capture_progress media track）。"""

    capture_id: str
    artifact_id: str
    ms: int
    updated_at: str
    duration_ms: int | None
    needs_reposition: bool
    note: str | None


def format_timecode(ms: int) -> str:
    """毫秒 → 人读时间码（``1:30``、``1:49:03``，与详情页时间轴同风格）。"""
    if not isinstance(ms, int) or isinstance(ms, bool) or ms < 0:
        raise ValueError("ms must be a non-negative int")
    total_seconds = ms // 1000
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


# ------------------------------------------------------------------ 来源链接

#: YouTube 11-character video ID (playlists PL*/OL* are longer).
_YT_VIDEO_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_YOUTUBE_WATCH = "https://www.youtube.com/watch?v="

#: Honest note when source does not support verified timestamp URLs.
_NO_TIME_NOTE = "该来源未验证支持时间参数定位：请打开原视频后按展示时间手动定位（时间文本可复制）"


def _youtube_canonical(native_id: str, part_id: str | None) -> str | None:
    if _YT_VIDEO_RE.fullmatch(native_id):
        return f"{_YOUTUBE_WATCH}{native_id}"
    return None


def _web_canonical(native_id: str, part_id: str | None) -> str | None:
    return native_id


def _plugin_playback(
    platform: str, native_id: str, part_id: str | None, content_type: str = ""
) -> dict | None:
    from siftark.plugins import get_platform_plugin

    plugin = get_platform_plugin(platform)
    if plugin is None or plugin.build_playback is None:
        return None
    result = plugin.build_playback(native_id, part_id, content_type=content_type)
    return result if isinstance(result, dict) else None


def _supports_time(platform: str, native_id: str, plugin_pb: dict | None = None) -> bool:
    if platform == "youtube":
        return _YT_VIDEO_RE.fullmatch(native_id) is not None
    if plugin_pb is not None:
        return bool(plugin_pb.get("supports_time"))
    return False


def _public_http(url: str) -> str:
    """出厂校验：只允许 http(s) 公开页面 URL（防历史脏行外泄非页面协议）。"""
    split = urlsplit(url)
    if split.scheme.lower() not in ("http", "https") or not split.hostname:
        raise ValueError(f"登记 URL 非法（须为 http(s) 页面地址）: {split.scheme!r}")
    return url


def _append_time_param(url: str, seconds: int) -> str:
    """追加时间参数（已有查询串用 ``&``，否则用 ``?``；值=整数秒）。"""
    if seconds < 0:
        raise ValueError("seconds must be non-negative")
    sep = "&" if urlsplit(url).query else "?"
    return f"{url}{sep}t={seconds}"


def source_link(
    conn: sqlite3.Connection, resource_id: str, *, t_ms: int | None = None
) -> SourceLink:
    """组装该资源的「打开原视频」公开链接（零临时媒体 URL、零凭证）。

    优先级：native_id 重建 canonical → 登记的 resolved_page_url →
    submitted_url。B站 BV 视频页支持 ``?t=<秒>`` 时间定位（supports_time
    =True）；其余平台/形态如实 supports_time=False（t_ms 仍带出
    t_label 供展示复制，note 说明不支持，绝不伪装已定位播放）。

    :raises UnknownResource: 资源无行。
    :raises ValueError: 无任何可用的已登记公开 URL（如无 capture 的合集
        资源），或登记 URL 非法（非 http(s)），或 t_ms 非非负整数。
    """
    if t_ms is not None and (not isinstance(t_ms, int) or isinstance(t_ms, bool) or t_ms < 0):
        raise ValueError("t_ms must be a non-negative int (milliseconds)")

    row = conn.execute(
        "SELECT platform, native_id, part_id, content_type FROM resources WHERE resource_id = ?",
        (resource_id,),
    ).fetchone()
    if row is None:
        raise UnknownResource(resource_id)
    platform, native_id, part_id, content_type = (
        row["platform"],
        row["native_id"],
        row["part_id"],
        row["content_type"],
    )

    url: str | None = None
    origin = ""
    plugin_pb = _plugin_playback(platform, native_id, part_id, content_type=content_type or "")
    if platform == "youtube":
        candidate = _youtube_canonical(native_id, part_id)
        if candidate is not None:
            url, origin = _public_http(candidate), "canonical"
    elif platform == "web":
        candidate = _web_canonical(native_id, part_id)
        if candidate is not None:
            url, origin = _public_http(candidate), "canonical"
    elif plugin_pb is not None and isinstance(plugin_pb.get("watch_url"), str):
        url, origin = _public_http(plugin_pb["watch_url"]), "canonical"
    if url is None:
        capture_row = conn.execute(
            "SELECT resolved_page_url, submitted_url FROM captures "
            "WHERE resource_id = ? ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
            (resource_id,),
        ).fetchone()
        if capture_row is not None:
            for value, name in (
                (capture_row["resolved_page_url"], "resolved_page_url"),
                (capture_row["submitted_url"], "submitted_url"),
            ):
                if value:
                    url, origin = _public_http(value), name
                    break
    if url is None:
        raise ValueError(
            f"资源 {resource_id} 无可用的已登记公开 URL"
            f"（平台 {platform} 不可重建 canonical 且无 capture）"
        )

    supports_time = _supports_time(platform, native_id, plugin_pb)

    time_url: str | None = None
    t_label: str | None = None
    note: str | None = None
    if t_ms is not None:
        t_label = format_timecode(t_ms)
        if supports_time:
            time_url = _append_time_param(url, t_ms // 1000)
        else:
            note = _NO_TIME_NOTE
    return SourceLink(
        url=url,
        origin=origin,
        supports_time=supports_time,
        time_url=time_url,
        t_ms=t_ms,
        t_label=t_label,
        note=note,
    )


def playback_descriptor(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str | None = None,
    *,
    library_root: object | None = None,
) -> dict | None:
    """Return structured online playback descriptor for supported video resources.

    Never returns local video files or temporary signed media URLs; ``poster``
    is only a verified static ``video_cover`` artifact bound to ``capture_id``.
    """
    row = conn.execute(
        "SELECT platform, native_id, part_id, content_type FROM resources WHERE resource_id = ?",
        (resource_id,),
    ).fetchone()
    if row is None:
        return None
    platform = row["platform"]
    native_id = row["native_id"]
    part_id = row["part_id"]
    content_type = row["content_type"] or ""
    if not isinstance(native_id, str):
        return None

    part: int | None = None
    embed_url: str | None = None
    time_param: str | None = None
    provider = platform
    video_id = native_id
    if platform == "youtube":
        if not _supports_time(platform, native_id):
            return None
        watch_url = _youtube_canonical(native_id, part_id)
    else:
        plugin_pb = _plugin_playback(platform, native_id, part_id, content_type=content_type)
        if not plugin_pb or not plugin_pb.get("supports_time"):
            return None
        watch_url = plugin_pb.get("watch_url")
        provider = str(plugin_pb.get("provider") or platform)
        video_id = str(plugin_pb.get("video_id") or native_id)
        if isinstance(plugin_pb.get("part"), int):
            part = plugin_pb["part"]
        if isinstance(plugin_pb.get("embed_url"), str) and plugin_pb["embed_url"]:
            embed_url = plugin_pb["embed_url"]
        if isinstance(plugin_pb.get("time_param"), str) and plugin_pb["time_param"]:
            time_param = plugin_pb["time_param"]
    if not watch_url:
        return None

    poster: dict | None = None
    if capture_id and library_root is not None:
        from pathlib import Path

        from siftark.service.image_admission import safe_registered_artifact_path

        cover_row = conn.execute(
            "SELECT path FROM artifacts "
            "WHERE capture_id = ? AND kind = 'video_cover' "
            "ORDER BY created_at DESC, artifact_id DESC LIMIT 1",
            (capture_id,),
        ).fetchone()
        if cover_row is not None and isinstance(cover_row["path"], str):
            target = safe_registered_artifact_path(
                Path(library_root).resolve(),
                resource_id,
                capture_id,
                cover_row["path"],
                require_capture_subtree=True,
            )
            if target is not None:
                poster = {"path": str(target), "status": None, "caption": ""}

    descriptor: dict = {
        "provider": provider,
        "video_id": video_id,
        "part": part,
        "watch_url": watch_url,
        "supports_time": True,
        "poster": poster,
    }
    if embed_url is not None:
        descriptor["embed_url"] = embed_url
    if time_param is not None:
        descriptor["time_param"] = time_param
    return descriptor


# ------------------------------------------------------------------ 续看进度

#: 单行读取 media track（track 为字面量，capture_id 绑定）
_PROGRESS_SQL = (
    "SELECT position, updated_at FROM capture_progress WHERE capture_id = ? AND track = 'media'"
)

#: 写入（UPSERT 同 capture 同轨道覆盖位置；契约 §1.1 主键=(capture_id, track)）
_UPSERT_PROGRESS_SQL = (
    "INSERT INTO capture_progress (capture_id, track, position, updated_at) "
    f"VALUES (?, 'media', ?, {_TIMESTAMP_SQL}) "
    "ON CONFLICT(capture_id, track) DO UPDATE SET "
    "position = excluded.position, updated_at = excluded.updated_at"
)

#: 该 capture 的有效时长（契约口径=documents 的 max(end_ms)；MAX 忽略 NULL）
_DURATION_SQL = "SELECT MAX(end_ms) AS m FROM documents WHERE capture_id = ?"

#: 绑定校验：capture 必须存在
_CAPTURE_EXISTS_SQL = "SELECT 1 FROM captures WHERE capture_id = ?"

#: 绑定校验：进度绑定的资产行（必须仍在、且属于本 capture、kind 可播放）
_ARTIFACT_SQL = "SELECT capture_id, kind FROM artifacts WHERE artifact_id = ?"


def duration_ms(conn: sqlite3.Connection, capture_id: str) -> int | None:
    """该 capture 的有效媒体时长 = documents 的 ``max(end_ms)``。

    无 span 或全部 end_ms 为 NULL → None（无时长：契约 §1.1「无 span 即
    无时长，提示重新选择」）。documents 是 span 唯一真相（契约 §1.3），
    不回读媒体文件探测时长。

    :raises UnknownCapture: capture 无行。
    """
    if conn.execute(_CAPTURE_EXISTS_SQL, (capture_id,)).fetchone() is None:
        raise UnknownCapture(capture_id)
    value = conn.execute(_DURATION_SQL, (capture_id,)).fetchone()["m"]
    return int(value) if value is not None else None


def save_watch_position(
    conn: sqlite3.Connection, capture_id: str, artifact_id: str, ms: int
) -> WatchPosition:
    """保存媒体播放进度（绑定 capture 与媒体资产；PK 隔离，错 capture 不串）。

    - ``artifact_id`` 必须是**本 capture** 登记的 kind∈{audio, video} 资产
      （绑定错 capture / 资产不存在 → :class:`UnknownArtifact`）；
    - ``ms`` 为可观察本地播放器上报的真实位置（非负；0 合法=从头看）；
      如实落库不做钳制——恢复有效性由 :func:`watch_position` 判定；
    - 单事务 UPSERT（入口有未决事务 → RuntimeError，同 retention 纪律）；
    - 返回保存后的完整进度（含按当前时长计算的 needs_reposition）。
    """
    if not isinstance(ms, int) or isinstance(ms, bool) or ms < 0:
        raise ValueError("ms must be a non-negative int")
    if conn.in_transaction:
        raise RuntimeError("连接已有未决事务；先 COMMIT/ROLLBACK 再保存播放进度")
    if conn.execute(_CAPTURE_EXISTS_SQL, (capture_id,)).fetchone() is None:
        raise UnknownCapture(capture_id)
    artifact = conn.execute(_ARTIFACT_SQL, (artifact_id,)).fetchone()
    if artifact is None or artifact["capture_id"] != capture_id:
        raise UnknownArtifact(f"artifact {artifact_id} 不属于 capture {capture_id} 或不存在")
    if artifact["kind"] not in PLAYABLE_KINDS:
        raise UnknownArtifact(
            f"artifact {artifact_id} kind={artifact['kind']!r} 不是可播放媒体（audio|video）"
        )

    position = json.dumps({"artifact_id": artifact_id, "ms": ms}, ensure_ascii=False)
    conn.execute("BEGIN")
    try:
        conn.execute(_UPSERT_PROGRESS_SQL, (capture_id, position))
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return _load_position(conn, capture_id, artifact_id, ms, position)


def watch_position(conn: sqlite3.Connection, capture_id: str) -> WatchPosition | None:
    """读取该 capture 的媒体播放进度（无保存过 → None）。

    恢复校验（契约 §1.1 / v1.1 ④，口径=documents ``max(end_ms)``）：

    - 绑定资产行已消失，或该 capture 无 span（无时长），或 ms 超出时长
      → ``needs_reposition=True``（note 说明原因，提示重新选择）；
    - 其余 → False（可恢复续看）。position JSON 损坏 → ValueError（fail
      -closed，绝不猜）。

    :raises UnknownCapture: capture 无行。
    """
    if conn.execute(_CAPTURE_EXISTS_SQL, (capture_id,)).fetchone() is None:
        raise UnknownCapture(capture_id)
    row = conn.execute(_PROGRESS_SQL, (capture_id,)).fetchone()
    if row is None:
        return None
    return _load_position(
        conn, capture_id, None, None, row["position"], updated_at=row["updated_at"]
    )


def _load_position(
    conn: sqlite3.Connection,
    capture_id: str,
    artifact_id: str | None,
    ms: int | None,
    position_json: str,
    *,
    updated_at: str | None = None,
) -> WatchPosition:
    """按 position JSON（与保存时可能给定的字段）组装带恢复判定的进度。"""
    try:
        doc = json.loads(position_json)
    except json.JSONDecodeError as exc:
        raise ValueError("capture_progress.media position 损坏（非合法 JSON）") from exc
    if (
        not isinstance(doc, dict)
        or set(doc) != {"artifact_id", "ms"}
        or not isinstance(doc["artifact_id"], str)
        or not isinstance(doc["ms"], int)
        or isinstance(doc["ms"], bool)
    ):
        raise ValueError("capture_progress.media position 损坏（形状非 {artifact_id, ms}）")

    bound_artifact = doc["artifact_id"]
    bound_ms = doc["ms"]
    if updated_at is None:
        updated_at = conn.execute(_PROGRESS_SQL, (capture_id,)).fetchone()["updated_at"]

    needs_reposition = False
    note: str | None = None
    bound = conn.execute(_ARTIFACT_SQL, (bound_artifact,)).fetchone()
    span = duration_ms(conn, capture_id)  # 时长是 capture 级事实，与资产行无关
    if bound is None or bound["capture_id"] != capture_id:
        needs_reposition = True
        note = "进度绑定的媒体资产已不存在，请重新选择播放位置"
    elif span is None:
        needs_reposition = True
        note = "本 capture 无字幕/转写时间码（无有效时长），无法校验进度，请重新选择播放位置"
    elif bound_ms > span:
        needs_reposition = True
        note = (
            f"保存位置 {format_timecode(bound_ms)} 超出本 capture 有效时长"
            f" {format_timecode(span)}，请重新选择"
        )

    # 保存路径的即时回执：调用方给定的值必须与落库值一致（防御性核对）
    assert artifact_id is None or artifact_id == bound_artifact
    assert ms is None or ms == bound_ms
    return WatchPosition(
        capture_id=capture_id,
        artifact_id=bound_artifact,
        ms=bound_ms,
        updated_at=updated_at or "",
        duration_ms=span,
        needs_reposition=needs_reposition,
        note=note,
    )
