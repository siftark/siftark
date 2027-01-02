"""深读编排（P2-A3）：awaiting_deep_read 任务授权后的统一后处理。

一条命令把「授权 → 媒体定位 → 音频提取 → A2 长音频转写 → §6.3 统一格式
落库 → documents 逐段写入 → catalog/manifest 登记 → job 收口」走完，
G2-2 全链（≥10 分钟中文视频）在摘要（P2-S1）之前的最后拼图。

纪律（铁律逐条落地）：

- **授权链闭合**：``jobs.permissions`` 快照反序列化后用
  ``permission_scope`` 包住全程——provider.transcribe 上的
  ``@require_permission("asr")`` 由该快照放行；快照未批 asr 则
  PermissionDenied 且**一次转写调用都不发**（G1-2 语义，job 保持
  awaiting_deep_read 不动）；
- **状态机说话**：入口用 ``states.transition`` 纯校验
  awaiting_deep_read → processing（其他状态 IllegalTransition）；媒体缺失
  落 needs_file 走白名单内四跳（processing → content_saved → partial →
  queued → needs_file，状态机冻结不改转移表，见 ``_land_needs_file``）；
- **音频即删 → 媒体保留结算（R02-T11）**：保留优先级=任务快照
  ``jobs.permissions`` 的 ``keep_media`` 键（persist_media_choice 写入，
  本模块经 read_media_choice/strip_keep_media 拆分读取），无键回退全局
  ``policy.media_retention``。提取的临时 wav（``cache/media/<rid>/
  audio-<cid>.wav``）在未选保留音频时转写完成即删；选择保留的已取得
  媒体（视频本体/音频/提取 wav）在收口前经
  ``media.retention.settle_media_retention`` 原子迁入 capture 资料包并
  登记 artifacts(kind=audio|video)——结算失败（磁盘不足/复制失败）如实
  落 retryable_failure(internal_error)，不把失败包装成成功；
- **不覆盖旧证据**：转写产物文件名带 cache_key 前 8 位（同一转写幂等
  重写相同名，换模型/参数重跑产生新文件）；同名已存在 = 幂等重跑，按
  盘上文件重建登记，绝不覆盖字节；
- **失败如实**：全段失败 / 提取失败 → retryable_failure(``asr_failed``，
  新错误类别)；部分失败 → completed 但 missing 按区间如实列出；
  缓存命中也走完整落库（缓存的是转写结果，不是落库副作用）。
"""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from siftark.asr.cache import cache_key
from siftark.asr.longform import (
    _params_digest,
    _resolve_model_id,
    transcribe_long,
)
from siftark.asr.merge import MergeOutcome
from siftark.asr.provider import AsrProvider
from siftark.asr.segmentation import (
    SEGMENTATION_RULES_VERSION,
    SegmentationError,
    extract_segment,
    probe_duration,
)
from siftark.asr.transcript_format import (
    build_readable_markdown,
    build_transcript_raw,
    validate_transcript_raw,
)
from siftark.contracts import ContentBlock
from siftark.file_hash import sha256_and_size
from siftark.jobs import JobNotFound, JobState
from siftark.jobs.authorization import has_capture_scoped_authorization
from siftark.jobs.queue import JobQueue
from siftark.jobs.states import transition as transition_state
from siftark.jobs.ulid import new_ulid
from siftark.media.retention import (
    MediaChoice,
    MediaRetentionError,
    read_media_choice,
    settle_media_retention,
    strip_keep_media,
)
from siftark.objects.writer import ArtifactExistsError, ArtifactRecord, CaptureWriter
from siftark.policy import PermissionDenied, permission_scope
from siftark.policy.engine import PermissionSnapshot, Policy

__all__ = [
    "ASR_LANGUAGE",
    "ASR_FAILED_CATEGORY",
    "AsrAborted",
    "COVERAGE_LOCAL_TRANSCRIPT",
    "DeepReadOutcome",
    "KIND_AUDIO",
    "KIND_VIDEO",
    "KIND_VIDEO_CACHE",
    "MISSING_MEDIA_FILE",
    "MISSING_TRANSCRIPT",
    "VIDEO_SUFFIXES",
    "MediaFetchError",
    "run_deep_read",
]

#: catalog artifacts 的媒体引用 kind（同 douyin / WX-3 登记口径）
KIND_VIDEO_CACHE = "video_cache"
KIND_AUDIO = "audio"
#: 保留迁入后的媒体资产 kind（R02-T11：契约 §1.2，注释外新值沿用先例）
KIND_VIDEO = "video"

#: 需要提取音频的视频容器后缀；其余（m4a/mp3/wav/aac/flac/ogg/opus）直接送转写
VIDEO_SUFFIXES: frozenset[str] = frozenset({".mp4", ".mov", ".webm", ".mkv"})

#: 深读覆盖度（manifest schema §3.2 既有枚举值）
COVERAGE_LOCAL_TRANSCRIPT = "local_transcript"

#: missing 标记
MISSING_TRANSCRIPT = "transcript"
MISSING_MEDIA_FILE = "media_file"

#: 转写全失败的新脱敏错误类别（jobs.states.ERROR_CATEGORIES，P2-A3 扩充）
ASR_FAILED_CATEGORY = "asr_failed"


class AsrAborted(Exception):
    """Raised when a preflight check stops transcription (cancel/revoke/drift)."""

    def __init__(self, reason: str, *, terminal_state: str = "cancelled") -> None:
        self.reason = reason
        self.terminal_state = terminal_state
        super().__init__(f"asr aborted: {reason}")


class MediaFetchError(Exception):
    """深读前置媒体获取失败（B站音频下载等，2026-10-05 缺口闭合）。

    消息只含脱敏类别；由编排层把平台适配器的下载异常翻译成该类，
    深读层据此映射任务旁路态（见 ``_MEDIA_FETCH_LANDINGS``）。
    """

    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(f"media fetch error: {category}")


#: MediaFetchError 类别 → (state 值, 脱敏错误类别)。深读执行期（processing）
#: 的合法出口只有 completed/partial/retryable_failure/unavailable/cancelled
#: （状态机冻结）——need_login 不在出口表，落 retryable_failure 并用类别串
#: 如实携带「待补凭证」信息（next_action 按 last_error_category 生成文案）。
_MEDIA_FETCH_LANDINGS: dict[str, tuple[str, str]] = {
    "need_login": ("retryable_failure", "needs_login"),
    "rate_limited": ("retryable_failure", "rate_limited"),
    "network_error": ("retryable_failure", "network_error"),
    "geo_blocked": ("unavailable", "cdn_refused"),
    "upstream_gone": ("unavailable", "upstream_gone"),
    "schema_mismatch": ("unavailable", "schema_mismatch"),
}

#: 转写语言（中文视频主线；G2-2 验收口径）
ASR_LANGUAGE = "zh"

# transcribe_long 的分段参数。**与 _asr_cache_key 的键成分计算锁步**：
# 此处改值必须同步改键计算（否则产物文件名的前缀与缓存键脱钩）。
_MAX_SEG_S = 900.0
_OVERLAP_S = 2.0
_NOISE_DB = -35.0
_MIN_PAUSE_S = 0.6


@dataclass(frozen=True)
class DeepReadOutcome:
    """一次深读编排的结果（全部如实，无字段虚构）。"""

    #: job 最终状态（completed / needs_file / retryable_failure / unavailable）
    state: str
    #: 失败旁路态的脱敏错误类别；成功为 None
    error_category: str | None
    #: 覆盖度（成功恒 'local_transcript'；失败 None）
    coverage_mode: str | None
    #: missing 标记（区间摘要 / media_file / transcript）
    missing: tuple[str, ...]
    #: 落库的转写产物路径（相对 resource 目录，captures/<cid>/ 前缀）
    transcript_artifacts: tuple[str, ...]
    #: documents 表写入行数（Phase 3 检索的视频检索单元）
    documents_n: int
    #: 媒体保留结算迁入的资产路径（相对 resource 目录；未迁入为空，R02-T11）
    kept_media: tuple[str, ...] = ()


def _asr_cache_key(
    provider: AsrProvider, audio_sha256: str, *, language: str = ASR_LANGUAGE
) -> str:
    """按 transcribe_long 同款成分算缓存键（产物文件名前缀用）。

    成分 = 音频 sha256 + 模型 ID + 语言 + 参数摘要 + 分段规则版本
    （cache.cache_key，不含视频 ID）。**锁步纪律**：调用 transcribe_long
    时显式传本模块的分段常量，改任何一处两处同改，否则文件名前缀与
    实际缓存键脱钩（后果只是命名不准，不影响正确性——键由 longform 自算）。
    """
    params = {
        "language": language,
        "max_seg_s": _MAX_SEG_S,
        "overlap_s": _OVERLAP_S,
        "noise_db": _NOISE_DB,
        "min_pause_s": _MIN_PAUSE_S,
    }
    return cache_key(
        audio_sha256,
        _resolve_model_id(provider, None),
        language,
        _params_digest(params),
        SEGMENTATION_RULES_VERSION,
    )


#: _locate_media 的媒体 kind 查找序：cache 临时域先、保留资产后、音频垫底
_MEDIA_LOCATE_KINDS: tuple[str, ...] = (KIND_VIDEO_CACHE, KIND_VIDEO, KIND_AUDIO)


def _locate_media(
    conn: sqlite3.Connection,
    resource_id: str,
    library_root: Path,
    *,
    capture_id: str | None = None,
    strict_zero_sha: bool = False,
) -> Path | None:
    """找该资源最新的可用媒体：video_cache/video 优先，其次 audio。

    ``capture_id`` 非空时严格限定在该 capture 上，防止跨版本误用媒体。

    path 双语义（契约 §1.4，同 drill/verify 解析规则）：``captures/`` 开头
    → 相对 ``objects/<rid>/``（R02-T11 保留迁入的资产）；否则相对库根
    （cache 路径，douyin/WX-3 登记口径）。返回绝对路径；无登记行返回
    None（调用方落 needs_file）。已登记且盘上存在的媒体在首次转写前校验
    路径安全、大小与 SHA-256，防缓存被替换后归入错误原件（R25-B03）。
    """
    from siftark.media.retention import verify_registered_media_file

    root = Path(library_root)
    missing_fallback: Path | None = None
    for kind in _MEDIA_LOCATE_KINDS:
        if capture_id is not None:
            row = conn.execute(
                "SELECT a.path, a.bytes, a.sha256 FROM artifacts a "
                "WHERE a.capture_id = ? AND a.kind = ? "
                "ORDER BY a.created_at DESC "
                "LIMIT 1",
                (capture_id, kind),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT a.path, a.bytes, a.sha256 FROM artifacts a "
                "JOIN captures c ON c.capture_id = a.capture_id "
                "WHERE c.resource_id = ? AND a.kind = ? "
                "ORDER BY c.captured_at DESC, c.capture_id, a.created_at DESC "
                "LIMIT 1",
                (resource_id, kind),
            ).fetchone()
        if row is not None and isinstance(row["path"], str) and row["path"]:
            rel = row["path"]
            verified = verify_registered_media_file(
                root,
                resource_id,
                rel,
                expected_bytes=row["bytes"],
                expected_sha=row["sha256"],
                strict_zero_sha=strict_zero_sha,
            )
            if verified is not None:
                return verified
            if missing_fallback is None:
                missing_fallback = (
                    root / "objects" / resource_id / rel
                    if rel.startswith("captures/")
                    else root / rel
                )
    return missing_fallback


def _resolve_capture(
    conn: sqlite3.Connection, resource_id: str, capture_id: str | None
) -> sqlite3.Row | None:
    if capture_id is not None:
        return conn.execute(
            "SELECT capture_id, dir FROM captures WHERE resource_id = ? AND capture_id = ?",
            (resource_id, capture_id),
        ).fetchone()
    return _latest_capture(conn, resource_id)


def _enter_processing(queue: JobQueue, job_id: str, current_state: JobState) -> None:
    if current_state is JobState.QUEUED:
        queue.transition(job_id, JobState.PROBING)
        queue.transition(job_id, JobState.METADATA_SAVED)
        queue.transition(job_id, JobState.CONTENT_SAVED)
    queue.transition(job_id, JobState.PROCESSING)


def _latest_capture(conn: sqlite3.Connection, resource_id: str) -> sqlite3.Row | None:
    """该资源最新 capture 行（落库目标目录；capture 由 WX-3/D2 等先建好）。"""
    return conn.execute(
        "SELECT capture_id, dir FROM captures WHERE resource_id = ? "
        "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
        (resource_id,),
    ).fetchone()


def _versioned_transcript_name(filename: str, content_sha: str) -> str:
    tag = content_sha[:8]
    for compound_suffix in (".raw.json", ".readable.md"):
        if filename.endswith(compound_suffix):
            stem = filename[: -len(compound_suffix)]
            return f"{stem}-{tag}{compound_suffix}"
    path = Path(filename)
    return f"{path.stem}-{tag}{path.suffix}"


def _write_or_reuse(
    writer: CaptureWriter,
    kind: str,
    filename: str,
    data: str,
    *,
    mime: str,
    model_revision: str | None,
) -> tuple[ArtifactRecord, Path | None]:
    """写 artifact；同名同字节幂等复用，同名异内容则追加内容哈希版本（不覆盖旧原件，铁律 4）。"""
    import hashlib

    raw_bytes = data.encode("utf-8")
    want_sha = hashlib.sha256(raw_bytes).hexdigest()
    want_size = len(raw_bytes)
    try:
        record = writer.write_artifact(kind, filename, data, mime=mime)
        return replace(record, model_revision=model_revision), writer.capture_dir / filename
    except ArtifactExistsError:
        target = writer.capture_dir / filename
        digest, size = sha256_and_size(target)
        if digest == want_sha and size == want_size:
            return (
                ArtifactRecord(
                    kind=kind,
                    path=f"captures/{writer.capture_dir.name}/{filename}",
                    mime=mime,
                    bytes=size,
                    sha256=digest,
                    model_revision=model_revision,
                    prompt_version=None,
                ),
                None,
            )
    versioned = _versioned_transcript_name(filename, want_sha)
    try:
        record = writer.write_artifact(kind, versioned, data, mime=mime)
        return replace(record, model_revision=model_revision), writer.capture_dir / versioned
    except ArtifactExistsError:
        target = writer.capture_dir / versioned
        digest, size = sha256_and_size(target)
        if digest != want_sha or size != want_size:
            raise ValueError("transcript artifact content hash collision") from None
        return (
            ArtifactRecord(
                kind=kind,
                path=f"captures/{writer.capture_dir.name}/{versioned}",
                mime=mime,
                bytes=size,
                sha256=digest,
                model_revision=model_revision,
                prompt_version=None,
            ),
            None,
        )


def _missing_marks(merge: MergeOutcome, skipped_segments: int) -> list[str]:
    """missing 列表：失败段时间区间摘要 + 跳过的无时间戳段计数。"""
    marks = [f"asr_missing_span:{start:.1f}-{end:.1f}s" for start, end in merge.missing_spans]
    if skipped_segments:
        marks.append(f"untimestamped_segments:{skipped_segments}")
    return marks


#: 无时间戳大坨按句切分的粒度上限（字符）
_BLOB_SPLIT_MAX_CHARS = 280


def _expand_blob_segments(segments: list[dict]) -> list[dict]:
    """无时间戳超长段（oMLX 偶发把整条音频返回为单段大坨）按句切分。

    切分只改善检索/引用粒度——时间戳继承父段原值（缺失不编造）；
    有正常时间戳或长度健康的段原样返回。
    """
    out: list[dict] = []
    for seg in segments:
        text = (seg.get("text") or "").strip()
        untimed = seg.get("start_ms") is None or seg.get("end_ms") is None
        if not untimed or len(text) <= _BLOB_SPLIT_MAX_CHARS:
            out.append(seg)
            continue
        buf = ""
        for ch_index in range(len(text)):
            buf += text[ch_index]
            if (text[ch_index] in "。！？!?；" and len(buf) >= _BLOB_SPLIT_MAX_CHARS) or len(
                buf
            ) >= _BLOB_SPLIT_MAX_CHARS * 2:
                out.append({**seg, "text": buf})
                buf = ""
        if buf.strip():
            out.append({**seg, "text": buf})
    return out


def _note_text(missing: list[str]) -> str:
    """readable md 头部注记（缺失区间不在 §6.3 JSON 里，由调用方如实注明）。"""
    if not missing:
        return "本地转写（授权深读）；无缺失区间"
    return "本地转写（授权深读）；缺失区间：\u3000" + "、".join(missing)


def _land(queue: JobQueue, job_id: str, target: JobState, category: str) -> str:
    """转入失败旁路态，返回落点状态串（attempts 语义由 queue 管）。"""
    return queue.transition(job_id, target, error_category=category).state.value


def _land_needs_file(queue: JobQueue, job_id: str) -> str:
    """媒体缺失 → needs_file（状态机冻结不改表，走白名单内四跳）。

    needs_file 的入口只有 queued/probing/metadata_saved（§3.5 逐字冻结），
    从深读的 processing 出发唯一合法路径：

    processing → content_saved（恢复回退边；对该类资源语义为真——capture
    与视频缓存此前已保存）→ partial(needs_file)（内容部分取得旁路）→
    queued（旁路可修复重入边）→ needs_file（等待用户提供文件）。

    任一跳中断（进程被杀），盘上状态仍诚实：partial/queued +
    last_error='needs_file'，用户经 status 可读出同一事实。
    """
    queue.transition(job_id, JobState.CONTENT_SAVED)
    queue.transition(job_id, JobState.PARTIAL, error_category="needs_file")
    queue.transition(job_id, JobState.QUEUED)
    return queue.transition(job_id, JobState.NEEDS_FILE, error_category="needs_file").state.value


def run_deep_read(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    library_root: str | Path,
    policy: Policy,
    provider: AsrProvider,
    resource_id: str,
    capture_id: str | None = None,
    media_fetcher: Callable[[sqlite3.Connection, str], Path | None] | None = None,
    temp_media_fetcher: Callable[[sqlite3.Connection, str, Path], Path | None] | None = None,
    preflight_check: Callable[[], None] | None = None,
    commit_guard: Callable[[sqlite3.Connection], None] | None = None,
    finalize_in_tx: Callable[..., None] | None = None,
    progress_cb: Callable[[str, dict[str, object]], None] | None = None,
    temporary_audio: bool = False,
    max_duration_s: float | None = None,
    duration_check: Callable[[float], None] | None = None,
    language: str | None = None,
) -> DeepReadOutcome:
    """对 awaiting_deep_read（或绑定 capture 的 queued asr）job 执行深读编排。

    :param capture_id: 显式绑定目标 capture；指定时绝不跨版本定位媒体或落库。
    :param media_fetcher: 旧式媒体缺口补取钩子（登记永久 artifacts）。
    :param temp_media_fetcher: 隔离临时音频补取钩子（不入库，``finally`` 清理）。
    :param preflight_check: 在下载音频前与每段转写前重新校验授权/取消/端点。
    :param progress_cb: 阶段进度回调 ``(stage, detail_dict)``。
    :param temporary_audio: True 时将本次拉取的音频视作临时目录并在结束时删除。
    """
    job = queue.get(job_id)
    if job is None:
        raise JobNotFound(job_id)
    if job.resource_id != resource_id:
        raise ValueError("job 与 resource_id 不匹配（深读拒绝串资源执行）")
    bound_capture_id = capture_id or job.capture_id
    if capture_id is not None and job.capture_id is not None and job.capture_id != capture_id:
        raise ValueError("job 与 capture_id 不匹配（深读拒绝串版本执行）")
    # 允许 kind='asr' 的 queued 任务经合法路径推进；其余严格校验 PROCESSING 出口
    if not (job.kind == "asr" and job.state is JobState.QUEUED):
        transition_state(job.state, JobState.PROCESSING)

    # 快照拆分（R02-T11）：keep_media 是媒体保留选择，不是 permission scope
    # ——PermissionSnapshot.from_json 严格拒未知键，必须先剥掉再反序列化。
    try:
        media_choice = read_media_choice(job.permissions)
        snapshot = PermissionSnapshot.from_json(strip_keep_media(json.loads(job.permissions)))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("jobs.permissions 快照损坏，无法反序列化（深读拒绝执行）") from exc
    if not snapshot.asr:
        # G1-2 语义：未授权 = 一次转写调用都不发，job 原地等待授权
        raise PermissionDenied("asr", "scope not granted in current permission snapshot")
    if not has_capture_scoped_authorization(
        conn, resource_id, "asr", bound_capture_id, job_id=job_id
    ):
        raise PermissionDenied(
            "asr", "capture-scoped authorization required for multi-capture resource"
        )
    # 保留优先级：任务快照 keep_media > 全局 policy.media_retention（R01-12）
    retention = (
        media_choice
        if media_choice is not None
        else MediaChoice(
            keep_audio=policy.media_retention.keep_audio,
            keep_video=policy.media_retention.keep_video,
        )
    )

    with permission_scope(snapshot):
        return _run_authorized(
            conn,
            queue,
            job_id,
            library_root=Path(library_root),
            policy=policy,
            provider=provider,
            resource_id=resource_id,
            capture_id=bound_capture_id,
            initial_state=job.state,
            media_fetcher=media_fetcher,
            temp_media_fetcher=temp_media_fetcher,
            preflight_check=preflight_check,
            commit_guard=commit_guard,
            finalize_in_tx=finalize_in_tx,
            progress_cb=progress_cb,
            temporary_audio=temporary_audio,
            max_duration_s=max_duration_s,
            duration_check=duration_check,
            retention=retention,
            language=language,
        )


def _safe_cancel_job(queue: JobQueue, job_id: str) -> str:
    current = queue.get(job_id)
    if current is not None and current.state is JobState.CANCELLED:
        return current.state.value
    return queue.transition(job_id, JobState.CANCELLED).state.value


def _run_authorized(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    library_root: Path,
    policy: Policy,
    provider: AsrProvider,
    resource_id: str,
    capture_id: str | None = None,
    initial_state: JobState = JobState.AWAITING_DEEP_READ,
    media_fetcher: Callable[[sqlite3.Connection, str], Path | None] | None = None,
    temp_media_fetcher: Callable[[sqlite3.Connection, str, Path], Path | None] | None = None,
    preflight_check: Callable[[], None] | None = None,
    commit_guard: Callable[[sqlite3.Connection], None] | None = None,
    finalize_in_tx: Callable[..., None] | None = None,
    progress_cb: Callable[[str, dict[str, object]], None] | None = None,
    temporary_audio: bool = False,
    max_duration_s: float | None = None,
    duration_check: Callable[[float], None] | None = None,
    retention: MediaChoice | None = None,
    language: str | None = None,
) -> DeepReadOutcome:
    """授权链已闭合后的执行体（调用方保证 permission_scope 已包住）。"""
    if retention is None:
        retention = MediaChoice(
            keep_audio=policy.media_retention.keep_audio,
            keep_video=policy.media_retention.keep_video,
        )
    if preflight_check is not None:
        try:
            preflight_check()
        except AsrAborted as exc:
            target = (
                JobState.CANCELLED if exc.terminal_state == "cancelled" else JobState.UNAVAILABLE
            )
            return DeepReadOutcome(
                state=_land(queue, job_id, target, "internal_error")
                if target is JobState.UNAVAILABLE
                else _safe_cancel_job(queue, job_id),
                error_category=exc.reason,
                coverage_mode=None,
                missing=(MISSING_TRANSCRIPT,),
                transcript_artifacts=(),
                documents_n=0,
            )

    def _emit(stage: str, **detail: object) -> None:
        if progress_cb is not None:
            progress_cb(stage, detail)

    _enter_processing(queue, job_id, initial_state)
    _emit("checking_service")

    # ------------------------------------------------------------ 媒体定位
    capture = _resolve_capture(conn, resource_id, capture_id)
    if capture is None:
        return DeepReadOutcome(
            state=_land_needs_file(queue, job_id),
            error_category="needs_file",
            coverage_mode=None,
            missing=(MISSING_MEDIA_FILE,),
            transcript_artifacts=(),
            documents_n=0,
        )
    resolved_capture_id: str = capture["capture_id"]
    try:
        media = _locate_media(
            conn,
            resource_id,
            library_root,
            capture_id=resolved_capture_id,
            strict_zero_sha=commit_guard is not None,
        )
    except MediaRetentionError as exc:
        target_state = (
            JobState.UNAVAILABLE
            if exc.category == "schema_mismatch"
            else JobState.RETRYABLE_FAILURE
        )
        return DeepReadOutcome(
            state=_land(queue, job_id, target_state, exc.category),
            error_category=exc.category,
            coverage_mode=None,
            missing=(MISSING_MEDIA_FILE,),
            transcript_artifacts=(),
            documents_n=0,
        )
    temp_dir: Path | None = None
    wav_created = False
    retention_settled = False
    transcript_committed_tx = False
    asr_input: Path | None = None
    try:
        if (media is None or not media.is_file()) and (
            temp_media_fetcher is not None or media_fetcher is not None
        ):
            try:
                if preflight_check is not None:
                    preflight_check()
                _emit("fetching_audio")
                if temp_media_fetcher is not None and (
                    temporary_audio or preflight_check is not None
                ):
                    temp_dir = library_root / "cache" / "media" / resource_id / f"tmp-asr-{job_id}"
                    fetched = temp_media_fetcher(conn, resource_id, temp_dir)
                    if preflight_check is not None:
                        preflight_check()
                elif media_fetcher is not None:
                    fetched = media_fetcher(conn, resource_id)
                else:
                    fetched = None
            except AsrAborted as exc:
                return DeepReadOutcome(
                    state=_safe_cancel_job(queue, job_id),
                    error_category=exc.reason,
                    coverage_mode=None,
                    missing=(MISSING_TRANSCRIPT,),
                    transcript_artifacts=(),
                    documents_n=0,
                )
            except MediaFetchError as exc:
                state_value, category = _MEDIA_FETCH_LANDINGS.get(
                    exc.category, ("retryable_failure", "internal_error")
                )
                return DeepReadOutcome(
                    state=_land(queue, job_id, JobState(state_value), category),
                    error_category=category,
                    coverage_mode=None,
                    missing=(MISSING_MEDIA_FILE,),
                    transcript_artifacts=(),
                    documents_n=0,
                )
            if fetched is not None and fetched.is_file():
                media = fetched
        if media is None or not media.is_file():
            # 无登记行或 cache 已被清理：都需要用户重新提供文件（如实）
            return DeepReadOutcome(
                state=_land_needs_file(queue, job_id),
                error_category="needs_file",
                coverage_mode=None,
                missing=(MISSING_MEDIA_FILE,),
                transcript_artifacts=(),
                documents_n=0,
            )

        # ------------------------------------------------------------ 音频提取
        probed_duration_s: float | None = None
        if temp_dir is None and (temporary_audio or commit_guard is not None):
            temp_dir = library_root / "cache" / "media" / resource_id / f"tmp-asr-{job_id}"
        if media.suffix.lower() in VIDEO_SUFFIXES:
            if temporary_audio or commit_guard is not None:
                assert temp_dir is not None
                asr_input = temp_dir / f"audio-{resolved_capture_id}.wav"
            else:
                asr_input = (
                    library_root
                    / "cache"
                    / "media"
                    / resource_id
                    / f"audio-{resolved_capture_id}.wav"
                )
            asr_input.parent.mkdir(parents=True, exist_ok=True)
            try:
                probed_duration_s = probe_duration(media)
                extract_segment(media, 0.0, probed_duration_s, asr_input)
            except SegmentationError:
                return DeepReadOutcome(
                    state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, ASR_FAILED_CATEGORY),
                    error_category=ASR_FAILED_CATEGORY,
                    coverage_mode=None,
                    missing=(MISSING_TRANSCRIPT,),
                    transcript_artifacts=(),
                    documents_n=0,
                )
            wav_created = True
        else:
            asr_input = media  # 音频文件直接用（不复制不提取）

        try:
            if max_duration_s is not None or duration_check is not None:
                if probed_duration_s is None:
                    probed_duration_s = probe_duration(asr_input)
                if max_duration_s is not None and probed_duration_s > max_duration_s:
                    raise AsrAborted("duration_exceeded", terminal_state="cancelled")
                if duration_check is not None:
                    duration_check(probed_duration_s)
            audio_sha, audio_bytes = sha256_and_size(asr_input)
            # 模型 ID 提前解析（缓存键成分）：OmlxAsrProvider 的懒解析在此
            # 触发，避免 'unknown-model' 占位键与真实模型键分裂成两份缓存。
            if getattr(provider, "model_id", None) is None and hasattr(provider, "resolve_model"):
                # 解析失败退占位键，transcribe 时如实报；授权/策略撤销必须立即中止。
                try:
                    provider.resolve_model()
                except AsrAborted:
                    raise
                except Exception:
                    pass
            configured_lang = getattr(getattr(policy, "asr", None), "language", None)
            effective_language = (
                language
                if language is not None
                else (
                    configured_lang
                    if isinstance(configured_lang, str) and configured_lang.strip()
                    else ASR_LANGUAGE
                )
            )
            key = _asr_cache_key(provider, audio_sha, language=effective_language)
            long_outcome = transcribe_long(
                provider,
                asr_input,
                cache_root=library_root,
                language=effective_language,
                max_seg_s=_MAX_SEG_S,
                overlap_s=_OVERLAP_S,
                noise_db=_NOISE_DB,
                min_pause_s=_MIN_PAUSE_S,
                progress_cb=(
                    (
                        lambda idx, total, span: _emit(
                            "transcribing",
                            segment=idx + 1,
                            total_segments=total,
                            start_s=round(span[0], 1),
                            end_s=round(span[1], 1),
                        )
                    )
                    if progress_cb is not None
                    else None
                ),
                preflight_check=preflight_check,
                work_dir=temp_dir,
                audio_sha256=audio_sha,
                duration_s=probed_duration_s,
            )
            if preflight_check is not None:
                preflight_check()
        except AsrAborted as exc:
            return DeepReadOutcome(
                state=_safe_cancel_job(queue, job_id),
                error_category=exc.reason,
                coverage_mode=None,
                missing=(MISSING_TRANSCRIPT,),
                transcript_artifacts=(),
                documents_n=0,
            )
        except SegmentationError:
            # probe_duration 连时长都拿不到：工具链故障而非段失败 → asr_failed
            return DeepReadOutcome(
                state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, ASR_FAILED_CATEGORY),
                error_category=ASR_FAILED_CATEGORY,
                coverage_mode=None,
                missing=(MISSING_TRANSCRIPT,),
                transcript_artifacts=(),
                documents_n=0,
            )

        _emit("saving_transcript")
        # Use the explicitly resolved capture_id in downstream manifest/catalog writes.
        capture_id = resolved_capture_id
        merge = long_outcome.result

        # -------------------------------------------------------- 全失败收口
        any_text = bool(merge.result.segments) or merge.result.raw_text is not None
        if not any_text and long_outcome.failed_segments:
            return DeepReadOutcome(
                state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, ASR_FAILED_CATEGORY),
                error_category=ASR_FAILED_CATEGORY,
                coverage_mode=None,
                missing=(MISSING_TRANSCRIPT,),
                transcript_artifacts=(),
                documents_n=0,
            )

        # ------------------------------------------------------------ 落库
        if preflight_check is not None:
            try:
                preflight_check()
            except AsrAborted as exc:
                return DeepReadOutcome(
                    state=_safe_cancel_job(queue, job_id),
                    error_category=exc.reason,
                    coverage_mode=None,
                    missing=(MISSING_TRANSCRIPT,),
                    transcript_artifacts=(),
                    documents_n=0,
                )
        engine = getattr(provider, "provider_name", None) or "unknown"
        transcript = build_transcript_raw(
            merge,
            audio_sha256=audio_sha,
            engine=engine,
            model_revision=merge.result.model_revision,
            language=effective_language,
        )
        validate_transcript_raw(transcript)  # 落库前自检（防御：坏对象绝不入库）
        expanded_segments = [
            seg
            for seg in _expand_blob_segments(transcript["segments"])
            if (seg.get("text") or "").strip()
        ]
        if not expanded_segments:
            # 零有效可检索正文（如纯无时间戳文本被防御性跳过）：绝不清空旧检索集合，
            # 保留既有覆盖度并走现有 asr_failed 失败路径以便安全重试（R28-B02）。
            return DeepReadOutcome(
                state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, ASR_FAILED_CATEGORY),
                error_category=ASR_FAILED_CATEGORY,
                coverage_mode=None,
                missing=(MISSING_TRANSCRIPT,),
                transcript_artifacts=(),
                documents_n=0,
            )
        skipped = len(merge.result.segments) - len(transcript["segments"])
        missing = _missing_marks(merge, skipped)
        complete = transcript["coverage_status"] == "complete" and not missing

        key8 = key[:8]
        writer = CaptureWriter(library_root, resource_id, capture_id)
        raw_json = json.dumps(transcript, ensure_ascii=False, indent=2) + "\n"
        readable = build_readable_markdown(transcript, subtitle_kind_note=_note_text(missing))
        manifest_path = writer.manifest_path
        if not manifest_path.is_file():
            return DeepReadOutcome(
                state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error"),
                error_category="internal_error",
                coverage_mode=None,
                missing=(MISSING_TRANSCRIPT,),
                transcript_artifacts=(),
                documents_n=0,
            )

        # Atomic publish gate: acquire write lock BEFORE writing transcript files/manifest
        # when commit_guard is supplied, so cancel/revoke cannot leave orphan files on disk.
        orig_manifest_bytes: bytes | None = None
        created_files: list[Path] = []
        manifest_modified = False
        atomic_finalized = False

        def _rollback_published_files() -> None:
            from siftark.objects.writer import atomic_write_bytes

            manifest_ok = True
            if manifest_modified and orig_manifest_bytes is not None:
                try:
                    atomic_write_bytes(manifest_path, orig_manifest_bytes)
                except OSError:
                    manifest_ok = False
            if manifest_ok:
                for path in created_files:
                    with contextlib.suppress(OSError):
                        path.unlink(missing_ok=True)

        try:
            conn.execute("BEGIN IMMEDIATE")
            if commit_guard is not None:
                commit_guard(conn)
            orig_manifest_bytes = manifest_path.read_bytes()
            raw_record, raw_created = _write_or_reuse(
                writer,
                "transcript_raw",
                f"transcript-{key8}.raw.json",
                raw_json,
                mime="application/json",
                model_revision=transcript["model_revision"],
            )
            if raw_created is not None:
                created_files.append(raw_created)
            readable_record, readable_created = _write_or_reuse(
                writer,
                "transcript_readable",
                f"transcript-{key8}.readable.md",
                readable,
                mime="text/markdown",
                model_revision=transcript["model_revision"],
            )
            if readable_created is not None:
                created_files.append(readable_created)
            records = [raw_record, readable_record]
            manifest = json.loads(orig_manifest_bytes.decode("utf-8"))
            if manifest.get("capture_id") == capture_id:
                existing_paths = {item["path"] for item in manifest["artifacts"]}
                manifest["artifacts"].extend(
                    asdict(r) for r in records if r.path not in existing_paths
                )
                manifest["coverage"] = {
                    "mode": COVERAGE_LOCAL_TRANSCRIPT,
                    "complete": complete,
                    "missing": missing,
                }
                writer.write_manifest(manifest)
                manifest_modified = True
            for record in records:
                dup = conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id = ? AND path = ?",
                    (capture_id, record.path),
                ).fetchone()
                if dup is None:
                    conn.execute(
                        "INSERT INTO artifacts (artifact_id, capture_id, kind, path, "
                        "mime, bytes, sha256, model_revision) VALUES (?,?,?,?,?,?,?,?)",
                        (
                            new_ulid(),
                            capture_id,
                            record.kind,
                            record.path,
                            record.mime,
                            record.bytes,
                            record.sha256,
                            record.model_revision,
                        ),
                    )
            conn.execute(
                "UPDATE captures SET coverage_mode = ?, coverage_complete = ?, missing = ? "
                "WHERE capture_id = ?",
                (
                    COVERAGE_LOCAL_TRANSCRIPT,
                    1 if complete else 0,
                    json.dumps(missing, ensure_ascii=False),
                    capture_id,
                ),
            )
            blocks = [
                ContentBlock(
                    text=seg["text"],
                    kind="paragraph",
                    origin="asr",
                    ord=order,
                    start_ms=seg["start_ms"],
                    end_ms=seg["end_ms"],
                    meta={"timecode_precision": "approximate"},
                )
                for order, seg in enumerate(expanded_segments)
            ]
            from siftark.service.indexing import write_blocks

            write_blocks(conn, capture_id, blocks, basis=key, origins={"asr"})
            keep_media_pending = bool(retention.keep_audio or retention.keep_video)
            expected_audio: dict[str, object] | None = None
            if retention.keep_audio:
                try:
                    src_rel = asr_input.resolve().relative_to(library_root.resolve()).as_posix()
                except ValueError:
                    src_rel = None
                expected_audio = {
                    "sha256": audio_sha,
                    "bytes": audio_bytes,
                    "name": asr_input.name,
                    "source_in_objects": bool(
                        src_rel is not None and src_rel.startswith("objects/")
                    ),
                    **(
                        {"source_rel": src_rel}
                        if src_rel is not None and src_rel.startswith("cache/")
                        else {}
                    ),
                }
            if finalize_in_tx is not None:
                finalize_in_tx(
                    conn,
                    tuple(missing),
                    len(transcript["segments"]),
                    keep_media_pending,
                    expected_audio,
                )
                if not keep_media_pending:
                    atomic_finalized = True
            conn.commit()
            transcript_committed_tx = True
        except AsrAborted as exc:
            conn.rollback()
            _rollback_published_files()
            return DeepReadOutcome(
                state=_safe_cancel_job(queue, job_id),
                error_category=exc.reason,
                coverage_mode=None,
                missing=(MISSING_TRANSCRIPT,),
                transcript_artifacts=(),
                documents_n=0,
            )
        except (OSError, ValueError, KeyError):
            conn.rollback()
            _rollback_published_files()
            return DeepReadOutcome(
                state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error"),
                error_category="internal_error",
                coverage_mode=None,
                missing=(MISSING_TRANSCRIPT,),
                transcript_artifacts=(),
                documents_n=0,
            )
        except BaseException:
            conn.rollback()
            _rollback_published_files()
            raise

        # ------------------------------------------------ 媒体保留结算（R02-T11）
        # 转写正文已安全落库后才结算：选择保留的已取得媒体原子迁入 capture
        # 资料包并登记 artifacts(kind=audio|video)；未选保留 = 无迁入无删除
        # （本次临时 wav 已按策略清理，cache 原媒体/历史 cache/用户源文件不动）。
        # 结算失败（磁盘不足/复制失败）如实落 retryable_failure——转写成果保留
        # 在库，重试幂等收敛（同 cache_key 零转写调用，只补结算）。
        kept_paths: tuple[str, ...] = ()
        if retention.keep_audio or retention.keep_video:
            media_kind = KIND_VIDEO if media.suffix.lower() in VIDEO_SUFFIXES else KIND_AUDIO
            try:
                kept = settle_media_retention(
                    conn,
                    library_root=library_root,
                    resource_id=resource_id,
                    capture_id=capture_id,
                    media_path=media,
                    media_kind=media_kind,
                    extracted_wav=asr_input if wav_created else None,
                    choice=retention,
                    job_id=job_id,
                    expected_audio_sha=audio_sha if retention.keep_audio else None,
                    expected_audio_bytes=audio_bytes if retention.keep_audio else None,
                )
                if retention.keep_audio and not any(record.kind == KIND_AUDIO for record in kept):
                    # Source must already exist as a verified retained asset under objects/<rid>/
                    # matching the committed transcript's audio digest & size.
                    from siftark.media.retention import is_audio_file
                    from siftark.objects.layout import resource_dir as obj_resource_dir

                    res_dir = obj_resource_dir(library_root, resource_id)
                    res_resolved = res_dir.resolve()
                    existing_rows = conn.execute(
                        "SELECT a.path, a.mime, a.bytes, a.sha256 FROM artifacts a "
                        "JOIN captures c ON c.capture_id = a.capture_id "
                        "WHERE c.resource_id=? AND a.kind=? AND a.path LIKE 'captures/%'",
                        (resource_id, KIND_AUDIO),
                    ).fetchall()
                    verified_retained = False
                    for row in existing_rows:
                        rel_path = str(row["path"])
                        if str(row["mime"] or "").lower().startswith("video/") or not is_audio_file(
                            Path(rel_path)
                        ):
                            continue
                        reg_bytes = (
                            int(row["bytes"])
                            if isinstance(row["bytes"], int)
                            and not isinstance(row["bytes"], bool)
                            and row["bytes"] > 0
                            else None
                        )
                        if row["sha256"] != audio_sha or (
                            reg_bytes is not None and reg_bytes != audio_bytes
                        ):
                            continue
                        cand = res_dir / rel_path
                        if cand.is_symlink():
                            continue
                        try:
                            resolved_cand = cand.resolve()
                            if (
                                not resolved_cand.is_relative_to(res_resolved)
                                or not resolved_cand.is_file()
                            ):
                                continue
                            cand_sha, cand_bytes = sha256_and_size(cand)
                        except OSError:
                            continue
                        if cand_sha == audio_sha and cand_bytes == audio_bytes:
                            verified_retained = True
                            break
                    if not verified_retained:
                        raise MediaRetentionError("internal_error")
                kept_paths = tuple(record.path for record in kept)
                retention_settled = True
            except (MediaRetentionError, sqlite3.Error, OSError) as exc:
                err_cat = exc.category if isinstance(exc, MediaRetentionError) else "internal_error"
                return DeepReadOutcome(
                    state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, err_cat),
                    error_category=err_cat,
                    coverage_mode=COVERAGE_LOCAL_TRANSCRIPT,
                    missing=tuple(missing),
                    transcript_artifacts=tuple(record.path for record in records),
                    documents_n=len(transcript["segments"]),
                    kept_media=(),
                )

        if atomic_finalized:
            return DeepReadOutcome(
                state=JobState.COMPLETED.value,
                error_category=None,
                coverage_mode=COVERAGE_LOCAL_TRANSCRIPT,
                missing=tuple(missing),
                transcript_artifacts=tuple(record.path for record in records),
                documents_n=len(transcript["segments"]),
                kept_media=kept_paths,
            )
        final = queue.transition(job_id, JobState.COMPLETED)
        return DeepReadOutcome(
            state=final.state.value,
            error_category=None,
            coverage_mode=COVERAGE_LOCAL_TRANSCRIPT,
            missing=tuple(missing),
            transcript_artifacts=tuple(record.path for record in records),
            documents_n=len(transcript["segments"]),
            kept_media=kept_paths,
        )
    finally:
        # ASR 临时 WAV 与隔离临时下载/分段目录独立清理：绝不触碰用户原文件或历史已登记资产。
        # 转写已提交但保留媒体尚未成功结算时，必须保留临时源与待处理目录供重启恢复补办。
        keep_pending_unsettled = (
            transcript_committed_tx
            and (retention.keep_audio or retention.keep_video)
            and not retention_settled
        )
        if (
            wav_created
            and asr_input is not None
            and not keep_pending_unsettled
            and (not retention.keep_audio or not retention_settled)
        ):
            asr_input.unlink(missing_ok=True)
        if temp_dir is not None and not keep_pending_unsettled:
            shutil.rmtree(temp_dir, ignore_errors=True)
