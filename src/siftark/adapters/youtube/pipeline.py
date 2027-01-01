r"""YouTube capture 编排器（任务卡 R02-S01）：yt-dlp 元信息 + 平台字幕 → 资料包。

对照 adapters/bilibili/pipeline.py 的编排模式（幂等重入 / 半成品纪律 / 单事务
catalog 登记），主线::

    queued → probing → (dump-single-json → 属性判定 → 字幕下载 → 资料包落盘
    → catalog 登记) → metadata_saved → content_saved → completed

单条限制（任务卡「限制单条」）：native_id 必须是 11 字符视频号；播放列表
token（identity 层把纯 list URL 解析为平台 native_id）→ needs_client
如实挡（next_action 提示打开具体视频页，见 PLAYLIST_NEEDS_VIDEO_ACTION）。
``watch?v=X&list=Y`` 形态 identity 层已按视频号定身份 + ``--no-playlist``
双重保证只取当前视频。

失败映射（runner 的脱敏 reason → 状态/last_error；类别全部在
jobs.states.ERROR_CATEGORIES 内）：

=====================  ==========================  ==================
reason                 落点                          last_error
=====================  ==========================  ==================
private_video          unavailable                  upstream_gone
video_removed          unavailable                  upstream_gone
geo_blocked            unavailable                  cdn_refused
age_restricted         unavailable                  policy_refused
rate_limited           retryable_failure             rate_limited
network_error          retryable_failure             network_error
ytdlp_missing          unavailable                  internal_error
ytdlp_failed           retryable_failure             internal_error
subtitle_not_found\*   retryable_failure             internal_error
=====================  ==========================  ==================

\* 下载阶段：探测到轨但产物缺失，可能是轨道列表过期——重试有修复可能。

不绕过访问权限（铁律）：私有/删除/区域 → unavailable 如实挡；年龄验证
墙 → unavailable/policy_refused（本适配器零凭证——不注入登录态、不碰
cookie，无从绕过也不尝试）。直播/首播（live 标记）→ unavailable
（直播没有稳定的可获取字幕轨）。

无字幕轨 → **awaiting_deep_read**（与 bilibili 同款 D4 语义：无字幕视频
默认停等待深读授权，禁止自动降级语音转写；本管道不含任何语音转写调用
路径，测试 grep 断言为程序化证据）。资料包只落 metadata
（coverage.mode=metadata_only，missing=["subtitle"]）。

已知边界（如实记录，不包装）：本卡不含媒体下载管道——无字幕视频停在
awaiting_deep_read 后，approve 深读会因无本地媒体如实落 needs_file
（深读媒体补取当前只接 bilibili，等后续卡扩平台）。

凭证纪律：YouTube 公开内容零凭证（任务卡拍板）——本管道不接受任何
secrets 引用，access_state 恒 public。
"""

from __future__ import annotations

import dataclasses
import sqlite3
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from siftark.adapters.capture import (
    CaptureOutcome,
    capture_timestamp,
    completed_capture,
    record_capture_failure,
)
from siftark.adapters.video_catalog import register_video_capture
from siftark.adapters.video_completeness import check as check_coverage
from siftark.adapters.video_cover import download_video_cover
from siftark.adapters.youtube.extract import (
    YtProbe,
    _is_safe_subtitle_url,
    extract_subtitle_url,
    is_video_id,
    parse_dump_json,
    select_subtitle_track,
    watch_url,
)
from siftark.adapters.youtube.runner import YtDlpCallError, YtDlpRunner
from siftark.adapters.youtube.subtitles import (
    SubtitleFormatError,
    parse_cues,
    read_payload,
    to_readable_markdown,
)
from siftark.jobs import IllegalTransition, JobNotFound, JobState
from siftark.jobs.queue import JobQueue, LeaseLostError, utc_now_iso
from siftark.jobs.ulid import new_ulid
from siftark.objects.manifest import ManifestInvalid, manifest_permissions
from siftark.objects.writer import CaptureIntegrityError, CaptureWriter
from siftark.policy.engine import Policy
from siftark.policy.network import (
    FETCH_EXTERNAL,
    NetworkForbidden,
    NetworkGuard,
    ResponseTooLarge,
    make_pinned_client,
    read_bounded_bytes,
)

__all__ = [
    "ADAPTER_NAME",
    "COVERAGE_METADATA_ONLY",
    "COVERAGE_PLATFORM_SUBTITLE",
    "METHOD_BY_SUBTITLE_KIND",
    "PLAYLIST_NEEDS_VIDEO_ACTION",
    "capture_youtube_video",
]

#: provenance.adapter / captures.adapter 取值
ADAPTER_NAME = "youtube"

#: coverage.mode 取值（manifest schema §3.2 既有枚举）
COVERAGE_PLATFORM_SUBTITLE = "platform_subtitle"
COVERAGE_METADATA_ONLY = "metadata_only"

#: 字幕属性 → provenance.method 编码（决策同 bilibili：method 编码属性，不加字段）
METHOD_BY_SUBTITLE_KIND: dict[str, str] = {
    "manual": "platform_subtitle_manual",
    "auto_generated": "platform_subtitle_auto",
    "machine_translated": "platform_subtitle_translated",
}

#: 字幕属性 → documents.origin（契约 §2.2；T16 同 bilibili）
ORIGIN_BY_SUBTITLE_KIND: dict[str, str] = {
    "manual": "manual_subtitle",
    "auto_generated": "ai_subtitle",
    "machine_translated": "ai_subtitle",
}

#: 播放列表资源 needs_client 时给用户的下一步文案（只描述动作，零凭证字样）
PLAYLIST_NEEDS_VIDEO_ACTION = (
    "YouTube 仅支持单条视频获取：请打开具体视频页"
    "（watch?v= 或 youtu.be/<id>）后提交该视频链接"
)

#: runner reason → (状态, 脱敏类别)；探测与下载阶段共用（类别集不重叠）
_LANDINGS: dict[str, tuple[JobState, str]] = {
    "private_video": (JobState.UNAVAILABLE, "upstream_gone"),
    "video_removed": (JobState.UNAVAILABLE, "upstream_gone"),
    "geo_blocked": (JobState.UNAVAILABLE, "cdn_refused"),
    "age_restricted": (JobState.UNAVAILABLE, "policy_refused"),
    "bot_check": (JobState.NEEDS_CLIENT, "needs_client"),
    "rate_limited": (JobState.RETRYABLE_FAILURE, "rate_limited"),
    "network_error": (JobState.RETRYABLE_FAILURE, "network_error"),
    "ytdlp_missing": (JobState.UNAVAILABLE, "ytdlp_missing"),
    "ytdlp_env_broken": (JobState.UNAVAILABLE, "internal_error"),
    "ytdlp_failed": (JobState.RETRYABLE_FAILURE, "internal_error"),
    "subtitle_not_found": (JobState.RETRYABLE_FAILURE, "internal_error"),
}


def _publish_video_capture(
    conn: sqlite3.Connection,
    library_root: str | Path,
    writer: CaptureWriter,
    manifest: dict[str, Any],
    *,
    job_id: str,
    title: str | None,
    author: str | None,
    subtitle_spans: tuple[tuple[int, int, str], ...] = (),
    origin: str | None = None,
    published_at: str | None = None,
    expected_owner: str | None = None,
) -> None:
    """Write resource manifest with journal rollback so DB failures restore the old manifest."""
    import json
    from contextlib import suppress

    from siftark.objects.layout import reject_symlinked_ancestors
    from siftark.objects.writer import atomic_write_bytes
    from siftark.service.backup import browser_write_window
    from siftark.service.capture_journal import (
        ARTICLE_PUBLISH_PENDING_DIR,
        capture_publish_lock,
        write_pending_journal,
    )

    lib_root = Path(library_root)
    capture_id = manifest["capture_id"]
    resource_id = manifest["resource_id"]
    with browser_write_window(lib_root, timeout=5.0), capture_publish_lock(lib_root):
        reject_symlinked_ancestors(lib_root, writer.manifest_path)
        old_manifest_bytes = (
            writer.manifest_path.read_bytes() if writer.manifest_path.exists() else None
        )
        prev_cid: str | None = None
        if old_manifest_bytes:
            with suppress(ValueError, json.JSONDecodeError):
                loaded = json.loads(old_manifest_bytes)
                if isinstance(loaded, dict) and isinstance(loaded.get("capture_id"), str):
                    prev_cid = loaded["capture_id"]
        pending_file = write_pending_journal(
            lib_root,
            ARTICLE_PUBLISH_PENDING_DIR,
            resource_id=resource_id,
            capture_id=capture_id,
            previous_capture_id=prev_cid,
            created_resource=False,
            old_manifest_bytes=old_manifest_bytes,
        )
        try:
            writer.write_manifest(manifest)
            writer.finish()
            register_video_capture(
                conn,
                job_id=job_id,
                manifest=manifest,
                title=title,
                author=author,
                subtitle_spans=subtitle_spans,
                origin=origin,
                published_at=published_at,
                expected_owner=expected_owner,
            )
        except BaseException:
            import logging

            try:
                committed = conn.execute(
                    "SELECT 1 FROM captures WHERE capture_id=?", (capture_id,)
                ).fetchone()
                if committed is None and writer.manifest_path.exists():
                    disk = json.loads(writer.manifest_path.read_bytes())
                    if disk.get("capture_id") == capture_id:
                        if old_manifest_bytes is not None:
                            atomic_write_bytes(writer.manifest_path, old_manifest_bytes)
                        else:
                            writer.manifest_path.unlink(missing_ok=True)
            except Exception as rec_exc:
                # Leave pending_file on disk so startup/backup recovery completes rollback.
                logging.getLogger(__name__).warning(
                    "manifest rollback incomplete for %s (%s); keeping pending journal",
                    capture_id,
                    type(rec_exc).__name__,
                )
            else:
                try:
                    pending_file.unlink(missing_ok=True)
                except OSError as unlink_exc:
                    logging.getLogger(__name__).warning(
                        "failed to remove pending journal for %s after rollback (%s)",
                        capture_id,
                        type(unlink_exc).__name__,
                    )
            raise
        try:
            pending_file.unlink(missing_ok=True)
        except OSError as unlink_exc:
            import logging

            logging.getLogger(__name__).warning(
                "failed to remove pending journal for %s after commit (%s)",
                capture_id,
                type(unlink_exc).__name__,
            )


def _lease_lost_outcome(
    job_id: str, resource_id: str, current_state: JobState
) -> CaptureOutcome:
    """Return a non-destructive outcome when another worker took over or released the lease."""
    return CaptureOutcome(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=None,
        state=current_state,
        coverage_mode=None,
        capture_dir=None,
        error_category=None,
        next_action="lease_lost",
    )


def _adapter_revision(runner: YtDlpRunner) -> str:
    """runner 报告的 yt-dlp 实际版本 → provenance.adapter_revision。"""
    try:
        return f"yt-dlp {runner.version()}"
    except YtDlpCallError:
        return "yt-dlp (version_probe_failed)"


# ---------------------------------------------------------------------------
# manifest 组装与 catalog 登记（单事务：captures + artifacts + 回填 + jobs）
# ---------------------------------------------------------------------------


def _build_manifest(
    *,
    resource_id: str,
    capture_id: str,
    submitted_url: str,
    resolved_page_url: str,
    native_id: str,
    captured_at: str,
    adapter_revision: str,
    method: str,
    coverage_mode: str,
    coverage_complete: bool,
    missing: list[str],
    permissions_json: str,
    writer: CaptureWriter,
    published_at: str | None = None,
) -> dict[str, Any]:
    """§3.2 manifest. Only timezone-aware timestamps enter manifest.published_at."""
    manifest_pub = published_at if (published_at and "T" in published_at) else None
    return {
        "schema_version": 1,
        "resource_id": resource_id,
        "capture_id": capture_id,
        "submitted_url": submitted_url,
        "resolved_page_url": resolved_page_url,
        "canonical_identity": {
            "platform": ADAPTER_NAME,
            "native_id": native_id,
            "part_id": None,
        },
        "content_type": "video",
        "access_state": "public",
        "captured_at": captured_at,
        "published_at": manifest_pub,
        "provenance": {
            "adapter": ADAPTER_NAME,
            "adapter_revision": adapter_revision,
            "method": method,
        },
        "coverage": {
            "mode": coverage_mode,
            "complete": coverage_complete,
            "missing": missing,
        },
        "permissions": manifest_permissions(permissions_json),
        "artifacts": [dataclasses.asdict(record) for record in writer.artifacts],
        "relations": [],
    }


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


_MAX_SUBTITLE_BYTES = 8 * 1024 * 1024
_SUBTITLE_REDIRECTS = 3


def _download_subtitle_direct(
    url: str,
    *,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None = None,
) -> tuple[str, str] | None:
    """Safely fetch a ``dump_json`` subtitle URL via pinned HTTPS without spawning yt-dlp."""
    headers = {"Accept-Encoding": "identity"}

    def _guard_hook(request: httpx.Request) -> None:
        guard.check_url(str(request.url), FETCH_EXTERNAL)

    client = (
        make_pinned_client(guard, timeout=30.0, headers=headers, follow_redirects=False)
        if transport is None
        else httpx.Client(
            transport=transport,
            trust_env=False,
            timeout=30.0,
            headers=headers,
            follow_redirects=False,
            event_hooks={"request": [_guard_hook]},
        )
    )
    current = url
    try:
        with client:
            for hop in range(_SUBTITLE_REDIRECTS + 1):
                guard.check_url(current, FETCH_EXTERNAL)
                if _is_safe_subtitle_url(current) is None:
                    return None
                with client.stream("GET", current, follow_redirects=False) as resp:
                    if resp.is_redirect:
                        loc = resp.headers.get("location")
                        if not loc or hop >= _SUBTITLE_REDIRECTS:
                            return None
                        current = urljoin(str(resp.url), loc)
                        continue
                    if not 200 <= resp.status_code < 300:
                        return None
                    enc = resp.headers.get("content-encoding", "").strip().lower()
                    if enc not in ("", "identity"):
                        return None
                    raw = read_bounded_bytes(resp, _MAX_SUBTITLE_BYTES, label="subtitle")
                text = raw.decode("utf-8-sig")
                if text.lstrip()[:6].upper() == "WEBVTT":
                    return text, "vtt"
                stripped = text.lstrip()
                if stripped.startswith("{"):
                    import json

                    parsed = json.loads(text)
                    if isinstance(parsed, dict) and isinstance(parsed.get("events"), list):
                        return text, "json3"
                return None
    except NetworkForbidden:
        raise
    except (httpx.HTTPError, ResponseTooLarge, UnicodeDecodeError, ValueError):
        return None
    return None


def capture_youtube_video(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    library_root: str | Path,
    runner: YtDlpRunner | None = None,
    submitted_url: str | None = None,
    policy: Policy | None = None,
    cover_guard: NetworkGuard | None = None,
    cover_transport: httpx.BaseTransport | None = None,
    subtitle_transport: httpx.BaseTransport | None = None,
    expected_owner: str | None = None,
) -> CaptureOutcome:
    """对处于 queued 的 youtube 平台 capture job 执行元信息探测与字幕获取。

    只探测与平台字幕获取，**不含任何授权敏感调用点与媒体下载**（无字幕
    默认停 awaiting_deep_read；深读属独立管道且需明示授权）。零凭证：
    不读 policy secrets（公开内容探测不需要；年龄墙如实 unavailable）。

    :param conn: catalog 连接（siftark.catalog.connect/init_db 产出）
    :param queue: 同一连接上的 JobQueue
    :param library_root: 库根（资料包写 ``objects/<rid>/``，manifest 落 resource 级）
    :param runner: yt-dlp 包装（None → 自建 YtDlpRunner；测试注入 fake）
    :param submitted_url: 用户提交的原始 URL 串（原样存档，不清洗）
    :raises JobNotFound: job_id 不存在
    :raises IllegalTransition: job 不在 queued（completed 的幂等重入除外）
    :raises ValueError: 资源不是 youtube 平台（误路由是编程错误）
    """
    job = queue.get(job_id)
    if job is None:
        raise JobNotFound(job_id)
    if expected_owner is not None and (
        job.owner != expected_owner
        or (job.lease_expires_at is not None and job.lease_expires_at < utc_now_iso())
    ):
        return _lease_lost_outcome(job_id, job.resource_id, job.state)
    if job.state is JobState.COMPLETED:
        return completed_capture(conn, job, library_root)
    if job.state is not JobState.QUEUED:
        raise IllegalTransition(
            f"capture_youtube_video 要求 job 处于 queued（当前 {job.state.value}；"
            "completed 之外的中间态请先 recover/retry 回 queued）"
        )

    resource_row = conn.execute(
        "SELECT platform, native_id, content_type FROM resources WHERE resource_id=?",
        (job.resource_id,),
    ).fetchone()
    if resource_row is None:
        raise RuntimeError("job 指向的 resource 行不存在（catalog 状态不一致）")
    if resource_row["platform"] != "youtube":
        raise ValueError(
            f"youtube adapter 只处理 platform=youtube 的资源"
            f"（收到 {resource_row['platform']!r}）"
        )
    resource_id = job.resource_id
    native_id: str = resource_row["native_id"]

    # 单条限制：播放列表 token 不是视频号（identity 层把纯 list URL 解析为
    # 平台 native_id）→ 如实 needs_client，零探测零 capture
    if not is_video_id(native_id):
        try:
            return record_capture_failure(
                queue,
                job_id,
                JobState.NEEDS_CLIENT,
                "needs_client",
                resource_id=resource_id,
                capture_dir=None,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else job.state
            )

    video_url = watch_url(native_id)
    archive_submitted_url = submitted_url if submitted_url is not None else video_url
    try:
        queue.transition(job_id, JobState.PROBING, expected_owner=expected_owner)
    except LeaseLostError:
        cur = queue.get(job_id)
        return _lease_lost_outcome(job_id, resource_id, cur.state if cur is not None else job.state)

    # ------------------------------------------------------- 元信息探测
    using_default_runner = runner is None
    try:
        if runner is None:
            runner = YtDlpRunner()
        raw_meta = runner.dump_single_json(video_url)
    except YtDlpCallError as exc:
        state, category = _LANDINGS.get(
            exc.reason, (JobState.RETRYABLE_FAILURE, "internal_error")
        )
        try:
            return record_capture_failure(
                queue,
                job_id,
                state,
                category,
                resource_id=resource_id,
                capture_dir=None,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.PROBING
            )

    meta = parse_dump_json(raw_meta)
    if meta.is_live:
        # 直播/首播没有稳定的可获取字幕轨 → 如实 unavailable（不等待不猜）
        try:
            return record_capture_failure(
                queue,
                job_id,
                JobState.UNAVAILABLE,
                "upstream_gone",
                resource_id=resource_id,
                capture_dir=None,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.PROBING
            )

    track = select_subtitle_track(meta.tracks)
    captured_at = capture_timestamp()
    adapter_revision = _adapter_revision(runner)

    if track is None:
        return _capture_metadata_only(
            conn,
            queue,
            job_id,
            resource_id=resource_id,
            native_id=native_id,
            library_root=library_root,
            submitted_url=archive_submitted_url,
            video_url=video_url,
            captured_at=captured_at,
            adapter_revision=adapter_revision,
            permissions_json=job.permissions,
            meta=meta,
            policy=policy,
            cover_guard=cover_guard,
            cover_transport=cover_transport,
            expected_owner=expected_owner,
        )

    direct_subtitle_url = (
        extract_subtitle_url(raw_meta, track.lang_key, auto=(track.kind != "manual"))
        if policy is not None and (using_default_runner or subtitle_transport is not None)
        else None
    )
    return _capture_with_subtitle(
        conn,
        queue,
        job_id,
        resource_id=resource_id,
        native_id=native_id,
        library_root=library_root,
        runner=runner,
        video_url=video_url,
        submitted_url=archive_submitted_url,
        track_lang=track.lang_key,
        track_auto=(track.kind != "manual"),
        track_kind=track.kind,
        captured_at=captured_at,
        adapter_revision=adapter_revision,
        permissions_json=job.permissions,
        meta=meta,
        policy=policy,
        cover_guard=cover_guard,
        cover_transport=cover_transport,
        direct_subtitle_url=direct_subtitle_url,
        subtitle_transport=subtitle_transport,
        expected_owner=expected_owner,
    )


# ---------------------------------------------------------------------------
# 无字幕轨：停深读授权门（metadata_only 资料包 → awaiting_deep_read）
# ---------------------------------------------------------------------------


def _capture_metadata_only(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    resource_id: str,
    native_id: str,
    library_root: str | Path,
    submitted_url: str,
    video_url: str,
    captured_at: str,
    adapter_revision: str,
    permissions_json: str,
    meta: YtProbe,
    policy: Policy | None = None,
    cover_guard: NetworkGuard | None = None,
    cover_transport: httpx.BaseTransport | None = None,
    expected_owner: str | None = None,
) -> CaptureOutcome:
    """无可用字幕轨：metadata_only 资料包（零字幕 artifact，可选封面 + resource 级
    manifest）→ metadata_saved → awaiting_deep_read。

    本路径**不含任何语音转写调用**（无字幕视频默认停等待深读授权，禁止
    自动降级）；后续深读经 approve_deep_read 授权后由深读管道执行。
    """
    capture_id = new_ulid()
    writer = CaptureWriter(library_root, resource_id, capture_id)
    try:
        from siftark.service.video_metadata import (
            clean_video_title,
            normalize_video_metadata,
            write_video_metadata_artifact,
        )

        meta_payload = normalize_video_metadata(
            duration_s=meta.duration_s if meta.duration_s > 0 else None,
            duration_estimated=False,
            upload_date=meta.upload_date,
            timestamp=meta.timestamp,
            description=meta.description,
            chapters=meta.chapters,
            library_root=library_root,
        )
        write_video_metadata_artifact(writer, meta_payload, library_root=library_root)
        missing = ["subtitle"]
        if policy is not None:
            _cover, cover_err = download_video_cover(
                "youtube",
                meta.thumbnail_urls,
                writer,
                policy=policy,
                guard=cover_guard,
                transport=cover_transport,
            )
            if cover_err:
                missing.append(f"video_cover:{cover_err}")
        manifest = _build_manifest(
            resource_id=resource_id,
            capture_id=capture_id,
            submitted_url=submitted_url,
            resolved_page_url=video_url,
            native_id=native_id,
            captured_at=captured_at,
            adapter_revision=adapter_revision,
            method="metadata_probe",
            coverage_mode=COVERAGE_METADATA_ONLY,
            coverage_complete=False,
            missing=missing,
            permissions_json=permissions_json,
            writer=writer,
            published_at=meta_payload["published_at"],
        )
        _publish_video_capture(
            conn,
            library_root,
            writer,
            manifest,
            job_id=job_id,
            title=clean_video_title(meta.title, platform=ADAPTER_NAME),
            author=meta.uploader,
            published_at=meta_payload["published_at"],
            expected_owner=expected_owner,
        )
    except LeaseLostError:
        cur = queue.get(job_id)
        return _lease_lost_outcome(
            job_id, resource_id, cur.state if cur is not None else JobState.PROBING
        )
    except ManifestInvalid:
        try:
            return record_capture_failure(
                queue, job_id, JobState.UNAVAILABLE, "schema_mismatch",
                resource_id=resource_id, capture_dir=writer.capture_dir,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.PROBING
            )
    except Exception:  # CaptureIntegrityError / catalog 写失败等：半成品保留不登记
        try:
            return record_capture_failure(
                queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error",
                resource_id=resource_id, capture_dir=writer.capture_dir,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.PROBING
            )

    try:
        queue.transition(job_id, JobState.METADATA_SAVED, expected_owner=expected_owner)
        final = queue.transition(
            job_id, JobState.AWAITING_DEEP_READ, expected_owner=expected_owner
        )
    except LeaseLostError:
        cur = queue.get(job_id)
        return _lease_lost_outcome(
            job_id, resource_id, cur.state if cur is not None else JobState.METADATA_SAVED
        )
    return CaptureOutcome(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=capture_id,
        state=final.state,
        coverage_mode=COVERAGE_METADATA_ONLY,
        capture_dir=writer.capture_dir,
        error_category=None,
    )


# ---------------------------------------------------------------------------
# 有字幕轨：下载 → 双存（原文 + 可读版）→ cue 落 documents → completed
# ---------------------------------------------------------------------------


def _capture_with_subtitle(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    resource_id: str,
    native_id: str,
    library_root: str | Path,
    runner: YtDlpRunner,
    video_url: str,
    submitted_url: str,
    track_lang: str,
    track_auto: bool,
    track_kind: str,
    captured_at: str,
    adapter_revision: str,
    permissions_json: str,
    meta: YtProbe,
    policy: Policy | None = None,
    cover_guard: NetworkGuard | None = None,
    cover_transport: httpx.BaseTransport | None = None,
    direct_subtitle_url: str | None = None,
    subtitle_transport: httpx.BaseTransport | None = None,
    expected_owner: str | None = None,
) -> CaptureOutcome:
    try:
        queue.transition(job_id, JobState.METADATA_SAVED, expected_owner=expected_owner)
    except LeaseLostError:
        cur = queue.get(job_id)
        return _lease_lost_outcome(
            job_id, resource_id, cur.state if cur is not None else JobState.PROBING
        )
    capture_id = new_ulid()
    writer = CaptureWriter(library_root, resource_id, capture_id)
    try:
        direct_result: tuple[str, str] | None = None
        if direct_subtitle_url is not None and policy is not None:
            guard = cover_guard if cover_guard is not None else NetworkGuard(policy)
            direct_result = _download_subtitle_direct(
                direct_subtitle_url, guard=guard, transport=subtitle_transport
            )
        if direct_result is not None:
            raw_text, fmt = direct_result
        else:
            # 临时目录承接下载产物；库内文件一律经 CaptureWriter（绕道即违规）
            with tempfile.TemporaryDirectory(prefix="clip-yt-subtitle-") as tmpdir:
                dest = Path(tmpdir) / "subtitle"
                downloaded = runner.download_subtitle(
                    video_url, track_lang, auto=track_auto, dest=dest
                )
                raw_text, fmt = read_payload(downloaded)
        mime = "application/json" if fmt == "json3" else "text/vtt"
        writer.write_artifact(
            kind="subtitle_raw",
            filename=f"subtitle.raw.{fmt}",
            data=raw_text,
            mime=mime,
        )
        cues = parse_cues(raw_text, fmt)
        if not cues:
            # 判型通过但零 cue（空字幕/解析不出的形态）：如实按内部错误
            # 处理重试，不落空壳 completed
            raise SubtitleFormatError("no parsable cues in subtitle payload")
        readable = to_readable_markdown(cues, subtitle_kind=track_kind)
        writer.write_artifact(
            kind="transcript_readable",
            filename="transcript.readable.md",
            data=readable,
            mime="text/markdown",
        )
        # 完整性核验（同 bilibili P2-B2 语义）：时长 vs 字幕覆盖。dump-json
        # 缺 duration（直播结束初期等）→ meta.duration_s=0.0 按「时长未知」
        # 如实标注，不猜。missing 非空不阻塞 completed（内容已取得）。
        from siftark.service.video_metadata import (
            clean_video_title,
            normalize_video_metadata,
            write_video_metadata_artifact,
        )

        meta_payload = normalize_video_metadata(
            duration_s=meta.duration_s if meta.duration_s > 0 else None,
            duration_estimated=False,
            upload_date=meta.upload_date,
            timestamp=meta.timestamp,
            description=meta.description,
            chapters=meta.chapters,
            library_root=library_root,
        )
        write_video_metadata_artifact(writer, meta_payload, library_root=library_root)
        coverage = check_coverage(
            meta.duration_s if meta.duration_s > 0 else None,
            [(cue.start_ms / 1000, cue.end_ms / 1000) for cue in cues],
        )
        # 封面失败独立记录，不降级已有字幕完整性判定。
        coverage_complete = not coverage.missing
        missing = list(coverage.missing)
        if policy is not None:
            _cover, cover_err = download_video_cover(
                "youtube",
                meta.thumbnail_urls,
                writer,
                policy=policy,
                guard=cover_guard,
                transport=cover_transport,
            )
            if cover_err:
                missing.append(f"video_cover:{cover_err}")
        manifest = _build_manifest(
            resource_id=resource_id,
            capture_id=capture_id,
            submitted_url=submitted_url,
            resolved_page_url=video_url,
            native_id=native_id,
            captured_at=captured_at,
            adapter_revision=adapter_revision,
            method=METHOD_BY_SUBTITLE_KIND[track_kind],
            coverage_mode=COVERAGE_PLATFORM_SUBTITLE,
            coverage_complete=coverage_complete,
            missing=missing,
            permissions_json=permissions_json,
            writer=writer,
            published_at=meta_payload["published_at"],
        )
        _publish_video_capture(
            conn,
            library_root,
            writer,
            manifest,
            job_id=job_id,
            title=clean_video_title(meta.title, platform=ADAPTER_NAME),
            author=meta.uploader,
            subtitle_spans=tuple((cue.start_ms, cue.end_ms, cue.text) for cue in cues),
            origin=ORIGIN_BY_SUBTITLE_KIND[track_kind],
            published_at=meta_payload["published_at"],
            expected_owner=expected_owner,
        )
    except LeaseLostError:
        cur = queue.get(job_id)
        return _lease_lost_outcome(
            job_id, resource_id, cur.state if cur is not None else JobState.METADATA_SAVED
        )
    except NetworkForbidden:
        try:
            return record_capture_failure(
                queue, job_id, JobState.UNAVAILABLE, "policy_refused",
                resource_id=resource_id, capture_dir=writer.capture_dir,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.METADATA_SAVED
            )
    except YtDlpCallError as exc:
        state, category = _LANDINGS.get(
            exc.reason, (JobState.RETRYABLE_FAILURE, "internal_error")
        )
        try:
            return record_capture_failure(
                queue, job_id, state, category,
                resource_id=resource_id, capture_dir=writer.capture_dir,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.METADATA_SAVED
            )
    except (SubtitleFormatError, CaptureIntegrityError):
        try:
            return record_capture_failure(
                queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error",
                resource_id=resource_id, capture_dir=writer.capture_dir,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.METADATA_SAVED
            )
    except ManifestInvalid:
        try:
            return record_capture_failure(
                queue, job_id, JobState.UNAVAILABLE, "schema_mismatch",
                resource_id=resource_id, capture_dir=writer.capture_dir,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.METADATA_SAVED
            )
    except Exception:
        # 未预期异常（磁盘写失败等）：旁路态如实上报；半成品保留不登记
        try:
            return record_capture_failure(
                queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error",
                resource_id=resource_id, capture_dir=writer.capture_dir,
                expected_owner=expected_owner,
            )
        except LeaseLostError:
            cur = queue.get(job_id)
            return _lease_lost_outcome(
                job_id, resource_id, cur.state if cur is not None else JobState.METADATA_SAVED
            )

    try:
        queue.transition(job_id, JobState.CONTENT_SAVED, expected_owner=expected_owner)
        final = queue.transition(job_id, JobState.COMPLETED, expected_owner=expected_owner)
    except LeaseLostError:
        cur = queue.get(job_id)
        return _lease_lost_outcome(
            job_id, resource_id, cur.state if cur is not None else JobState.CONTENT_SAVED
        )
    return CaptureOutcome(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=capture_id,
        state=final.state,
        coverage_mode=COVERAGE_PLATFORM_SUBTITLE,
        capture_dir=writer.capture_dir,
        error_category=None,
    )
