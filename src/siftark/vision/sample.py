"""授权视觉抽帧入库（R02-S02）：抽样抽帧 → OCR → artifacts/documents 落库。

把 P13 手工验证过的链路（ffmpeg 抽帧 + DeepSeekVisionProvider OCR）程序化
为可重跑管道，并挂上双授权闸门。**全程只做抽样，绝不称为逐帧完整理解**
（docstring/CLI/能力表统一「抽样 N 帧」口径）。

纪律（铁律落地）：

- **双闸门、未授权零调用**（铁律 1）：入口先查任务快照 ``vision`` scope——
  未授权 raise :class:`~siftark.policy.PermissionDenied` 且 provider
  **一次都不被调用**（job 停留 queued = waiting_auth，T10 stages 同款语义，
  不算失败不伪装成功）；云端 provider（DeepSeekVisionProvider，图片会出
  机器）再查 ``cloud_processing``——两个闸都过才进 ``permission_scope``
  执行，provider 上的 ``@require_permission("vision")`` 装饰器是最后一道
  防线。
- **图像—时间—证据关联**：每帧一个 artifact(kind='frame'，DDL 注释列名)，
  文件名 ``frame-<t_ms:012d>.jpg`` 携带帧时刻，sha256 为帧字节哈希；OCR
  文本落 documents 行（``start_ms=end_ms=帧时刻``，text=OCR 结果）——
  帧时刻把图像（artifact）、时间（documents 时间码）与证据（盘上字节）
  三方钉在同一坐标上，检索/引用（read/ask 的 span 定位）天然可用。
- **documents ord 不与转写撞号**（P11 教训：撞号会打乱引文全文拼接顺序）：
  视觉行固定 ``ord >= VISION_ORD_BASE``（100 万，远离现实转写段数），
  重跑只替换 ``origin='ocr'`` 的当前块，转写和来源字幕不动；未变块
  复用 doc_id，变更前的块保留在历史集合供旧引用解析。
- **抽样范围明确**：``UniformStrategy``（n 帧均匀 / 每 X 秒一帧二选一），
  帧数硬上限 ``HARD_MAX_FRAMES=60``（保护性上限，防超长视频全量抽帧）；
  部分帧 OCR 失败 → completed + missing 标记（同 ASR 部分失败语义）；
  全部失败 → retryable_failure(``vision_failed``，新脱敏类别，asr_failed
  先例）；抽帧工具链失败 → retryable_failure(internal_error)。
- ffmpeg 子进程：list argv、无 shell、超时（同 asr.segmentation 纪律）；
  输出 JPEG（provider 契约 image_jpeg）到系统临时目录，最终字节一律经
  CaptureWriter 原子入库（临时帧用完即删）。
- SQL 全部字面 + 参数绑定；失败如实落任务状态，绝不包装成成功（铁律 6）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from siftark.asr.deep_read import _land_needs_file, _latest_capture
from siftark.asr.segmentation import SegmentationError, probe_duration
from siftark.contracts import ContentBlock
from siftark.jobs import JobNotFound, JobState
from siftark.jobs.authorization import has_capture_scoped_authorization
from siftark.jobs.queue import JobQueue
from siftark.jobs.states import is_duplicate_marker
from siftark.jobs.ulid import new_ulid
from siftark.media.retention import (
    MediaRetentionError,
    strip_keep_media,
    verify_registered_media_file,
)
from siftark.objects.manifest import ManifestInvalid
from siftark.objects.writer import (
    ArtifactExistsError,
    ArtifactRecord,
    CaptureIntegrityError,
    CaptureWriter,
)
from siftark.policy import PermissionDenied, permission_scope
from siftark.policy.engine import PermissionSnapshot, Policy
from siftark.vision.provider import DeepSeekVisionProvider, VisionError

__all__ = [
    "DEFAULT_MAX_FRAMES",
    "DEFAULT_STRATEGY",
    "FRAME_TIMEOUT_S",
    "HARD_MAX_FRAMES",
    "KIND_FRAME",
    "OCR_PROMPT",
    "OCR_PROMPT_VERSION",
    "VISION_ORD_BASE",
    "FrameSample",
    "FrameSampleError",
    "UniformStrategy",
    "VisionSampleResult",
    "ensure_vision_job",
    "ocr_frame",
    "plan_frame_times_ms",
    "run_vision_sampling",
    "sample_frames",
]

#: artifacts kind：DDL v1 注释列名（source_html|…|audio|frame|screenshot|note）
KIND_FRAME = "frame"

#: 视觉 documents 行的 ord 基点：远离现实转写段数（P11 ord 撞号教训），
#: 同 capture 内「转写在低段、视觉在高段」的拼接顺序稳定可预期
VISION_ORD_BASE = 1_000_000

#: 单资源抽帧硬上限（策略 max_frames 只能 ≤ 此值；防超长视频全量抽帧）
HARD_MAX_FRAMES = 60

#: 策略缺省帧数上限（与 HARD_MAX_FRAMES 同值；独立常量便于读写处引用）
DEFAULT_MAX_FRAMES = 60

#: 单帧抽取的 ffmpeg 子进程超时（-ss 前置输入定位，秒级完成）
FRAME_TIMEOUT_S = 120.0

#: OCR 提示词（只要文字层，不要画面描述）。版本号进 artifacts.prompt_version
#: ——提示词变了旧帧的 OCR 语义可追溯。
OCR_PROMPT = (
    "逐字转写这张视频帧画面中全部可见文字（字幕、标题、屏幕文字、水印）。"
    "只输出文字本身，一行一条；没有可见文字就输出空。不要描述画面，不要解释。"
)
OCR_PROMPT_VERSION = "vision-ocr-v1"

#: ffmpeg runner 协议：执行 argv，失败 raise FrameSampleError（测试注入点）
FfmpegRunner = Callable[[list[str]], None]


class FrameSampleError(Exception):
    """抽帧失败的脱敏异常（category ∈ 封闭集：ffmpeg_failed / empty_frame）。"""

    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(f"frame sampling error (category={category})")


@dataclass(frozen=True)
class UniformStrategy:
    """抽样策略：n 帧均匀 或 每 interval 秒一帧（二选一）。

    - ``n_frames`` 模式：t_i = round(i * duration / n)，i ∈ [0, n)（含 0 帧）；
    - ``max_interval_s`` 模式：t = 0, interval, 2·interval, … < duration；
    - ``max_frames``：本轮上限（≤ HARD_MAX_FRAMES）；interval 模式超出
      上限时**从头截断**（尾部不再抽样——抽样口径如实标注，不冒充覆盖）。
    """

    n_frames: int | None = None
    max_interval_s: float | None = None
    max_frames: int = DEFAULT_MAX_FRAMES

    def __post_init__(self) -> None:
        given = [value for value in (self.n_frames, self.max_interval_s) if value is not None]
        if len(given) != 1:
            raise ValueError("UniformStrategy 需要 n_frames 与 max_interval_s 恰给其一")
        if self.n_frames is not None and self.n_frames < 1:
            raise ValueError("n_frames 必须 >= 1")
        if self.max_interval_s is not None and self.max_interval_s <= 0:
            raise ValueError("max_interval_s 必须 > 0")
        if not 1 <= self.max_frames <= HARD_MAX_FRAMES:
            raise ValueError(f"max_frames 必须在 1..{HARD_MAX_FRAMES} 内")

    def describe(self) -> str:
        if self.n_frames is not None:
            count = min(self.n_frames, self.max_frames)
            return f"均匀抽样 {count} 帧（上限 {self.max_frames}，非逐帧）"
        return f"每 {self.max_interval_s:g}s 一帧（上限 {self.max_frames}，非逐帧）"


#: 默认策略实例（均匀 6 帧）
DEFAULT_STRATEGY = UniformStrategy(n_frames=6)


@dataclass(frozen=True)
class FrameSample:
    """一帧抽样结果：帧时刻（ms）、JPEG 字节、sha256。"""

    t_ms: int
    jpeg: bytes
    sha256: str


@dataclass(frozen=True)
class VisionSampleResult:
    """一次视觉抽帧入库的结果（全部如实；失败路径不虚构字段）。"""

    job_id: str
    resource_id: str
    capture_id: str | None
    #: job 终态（completed / retryable_failure / needs_file）
    state: str
    error_category: str | None
    #: 抽样说明（「抽样 N 帧」口径，绝不称逐帧）
    strategy_desc: str
    frames_n: int
    ocr_documents_n: int
    frame_artifacts: tuple[str, ...]
    frame_times_ms: tuple[int, ...]
    #: 部分失败如实标记（vision_ocr_failed:<t>ms）；不落 captures.missing
    #: ——deep-read 重跑会整体覆盖该列，视觉标记只在结果与 CLI 输出呈现
    missing: tuple[str, ...] = ()


# ------------------------------------------------------------------ 抽样计划


def plan_frame_times_ms(duration_ms: int, strategy: UniformStrategy) -> tuple[int, ...]:
    """纯函数：时长 + 策略 → 帧时刻列表（ms，升序去重）。

    duration ≤ 0 → 空元组（调用方按媒体损坏如实失败）。
    """
    if duration_ms <= 0:
        return ()
    if strategy.n_frames is not None:
        count = min(strategy.n_frames, strategy.max_frames)
        times = [round(index * duration_ms / count) for index in range(count)]
    else:
        step_ms = int(strategy.max_interval_s * 1000)  # type: ignore[operator]
        if step_ms <= 0:
            return ()
        times = list(range(0, duration_ms, step_ms))[: strategy.max_frames]
    deduped: list[int] = []
    for t_ms in sorted(times):
        if not deduped or t_ms > deduped[-1]:
            deduped.append(t_ms)
    return tuple(deduped)


# ------------------------------------------------------------------ 抽帧


def _run_ffmpeg(argv: list[str], *, timeout_s: float) -> None:
    """默认 runner：subprocess.run（list argv、无 shell、超时、脱敏失败）。"""
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise FrameSampleError("ffmpeg_failed") from exc
    except OSError as exc:
        raise FrameSampleError("ffmpeg_failed") from exc
    if proc.returncode != 0:
        raise FrameSampleError("ffmpeg_failed")


def sample_frames(
    media_path: Path,
    *,
    duration_ms: int,
    strategy: UniformStrategy,
    tmp_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    runner: FfmpegRunner | None = None,
    timeout_s: float = FRAME_TIMEOUT_S,
) -> list[FrameSample]:
    """按策略抽帧：媒体 → [FrameSample(t_ms, jpeg, sha256)]。

    每帧一次 ffmpeg 定点抽取（``-ss <秒> -i <媒体> -frames:v 1 -q:v 2``，
    输入定位快、单帧 JPEG 与 provider 契约一致），argv 为固定形状列表、
    无 shell；任一帧失败（非零退出/超时/空输出）raise FrameSampleError
    （工具链问题如实失败，不做部分帧静默跳过——部分失败是 OCR 层语义）。
    多帧并行执行并按原始时间戳升序返回。
    """
    times = plan_frame_times_ms(duration_ms, strategy)
    if not times:
        return []

    def _capture_one(index: int, t_ms: int) -> FrameSample:
        dest = tmp_dir / f"frame-{index:04d}.jpg"
        argv = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{t_ms / 1000:.3f}",
            "-i",
            str(media_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(dest),
        ]
        if runner is not None:
            runner(argv)
        else:
            _run_ffmpeg(argv, timeout_s=timeout_s)
        try:
            jpeg = dest.read_bytes()
        except OSError as exc:
            raise FrameSampleError("empty_frame") from exc
        if not jpeg:
            raise FrameSampleError("empty_frame")
        return FrameSample(t_ms=t_ms, jpeg=jpeg, sha256=hashlib.sha256(jpeg).hexdigest())

    if len(times) == 1:
        return [_capture_one(0, times[0])]

    max_workers = min(6, os.cpu_count() or 2, len(times))
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="siftark-frame") as pool:
        futures = [pool.submit(_capture_one, idx, t_ms) for idx, t_ms in enumerate(times)]
        try:
            return [fut.result() for fut in futures]
        except BaseException:
            for fut in futures:
                fut.cancel()
            raise


# ------------------------------------------------------------------ OCR


def ocr_frame(provider: DeepSeekVisionProvider, frame: FrameSample) -> str:
    """单帧 OCR：provider.describe(OCR_PROMPT, jpeg) → 文本（strip 后）。

    空/空白结果如实返回空串（帧上没有可见文字不是失败）；VisionError
    （脱敏）原样上抛，由编排层按「单帧失败=missing 标记、全部失败=
    vision_failed」处理。**只在授权快照上下文内可调用**——provider.describe
    挂 @require_permission("vision")。
    """
    text = provider.describe(OCR_PROMPT, frame.jpeg)
    return text.strip() if isinstance(text, str) else ""


# ------------------------------------------------------------------ 入库


def _frame_filename(t_ms: int) -> str:
    """该时刻首张帧的文件名；不同字节版本由写入方追加内容哈希。"""
    return f"frame-{t_ms:012d}.jpg"


def _write_or_reuse(
    writer: CaptureWriter, frame: FrameSample, *, model_revision: str | None
) -> ArtifactRecord:
    """同字节复用原图；同刻新字节另存哈希名，OCR 与实际输入图绑定。"""
    filename = _frame_filename(frame.t_ms)
    try:
        record = writer.write_artifact(
            KIND_FRAME,
            filename,
            frame.jpeg,
            mime="image/jpeg",
            subdir="screenshots",
        )
    except ArtifactExistsError:
        target = writer.capture_dir / "screenshots" / filename
        payload = target.read_bytes()
        if payload != frame.jpeg:
            digest = hashlib.sha256(frame.jpeg).hexdigest()
            filename = f"frame-{frame.t_ms:012d}-{digest}.jpg"
            try:
                record = writer.write_artifact(
                    KIND_FRAME,
                    filename,
                    frame.jpeg,
                    mime="image/jpeg",
                    subdir="screenshots",
                )
            except ArtifactExistsError:
                payload = (writer.capture_dir / "screenshots" / filename).read_bytes()
                if payload != frame.jpeg:
                    raise CaptureIntegrityError("frame content hash mismatch") from None
            else:
                return replace(
                    record, model_revision=model_revision, prompt_version=OCR_PROMPT_VERSION
                )
        record = ArtifactRecord(
            kind=KIND_FRAME,
            path=f"captures/{writer.capture_dir.name}/screenshots/{filename}",
            mime="image/jpeg",
            bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
    return replace(record, model_revision=model_revision, prompt_version=OCR_PROMPT_VERSION)


def _append_manifest(writer: CaptureWriter, records: list[ArtifactRecord], capture_id: str) -> None:
    """resource 级 manifest 读-改-写追加帧声明（不覆盖既有条目）。

    manifest 描述的是别的 capture（旧 capture 存量）→ 如实跳过（T21 边界
    同款语义：盘上文件 + artifacts 行是真相，不写串包 manifest）；manifest
    缺失 → 跳过（快照管道同款：只登记 catalog 行）。
    """
    manifest_path = writer.manifest_path
    if not manifest_path.is_file():
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("capture_id") != capture_id:
        return
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        raise FrameSampleError("internal_error")
    existing_paths = {
        item["path"] for item in artifacts if isinstance(item, dict) and "path" in item
    }
    appended = False
    for record in records:
        if record.path in existing_paths:
            continue
        artifacts.append(
            {
                "kind": record.kind,
                "path": record.path,
                "mime": record.mime,
                "bytes": record.bytes,
                "sha256": record.sha256,
                "model_revision": record.model_revision,
                "prompt_version": record.prompt_version,
            }
        )
        appended = True
    if appended:
        writer.write_manifest(manifest)


def persist_frames(
    conn: sqlite3.Connection,
    *,
    library_root: Path,
    resource_id: str,
    capture_id: str,
    frames: list[FrameSample],
    ocr_texts: list[str | None],
    model_revision: str | None,
) -> tuple[str, ...]:
    """帧字节入库（writer 原子写 + manifest 声明）+ catalog 登记 + documents。

    :param ocr_texts: 与 frames 等长；``None`` = 该帧 OCR 失败（只留图像
        证据，不写 documents 行）；空串 = 帧上无可见文字（同样无行）。
    :return: 帧artifact 路径元组（相对 resource 目录）。
    :raises OSError / ValueError / ManifestInvalid / CaptureIntegrityError:
        落库失败（调用方落 internal_error，不留半成品登记——writer 半成品
        文件按其原子纪律自清理，catalog 事务回滚）。
    """
    if len(frames) != len(ocr_texts):
        raise ValueError("frames 与 ocr_texts 必须等长")
    writer = CaptureWriter(library_root, resource_id, capture_id)
    records = [_write_or_reuse(writer, frame, model_revision=model_revision) for frame in frames]
    _append_manifest(writer, records, capture_id)

    conn.execute("BEGIN")
    try:
        for record in records:
            existing = conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id = ? AND path = ?",
                (capture_id, record.path),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO artifacts (artifact_id, capture_id, kind, path, "
                    "mime, bytes, sha256, model_revision, prompt_version) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        new_ulid(),
                        capture_id,
                        record.kind,
                        record.path,
                        record.mime,
                        record.bytes,
                        record.sha256,
                        record.model_revision,
                        record.prompt_version,
                    ),
                )
        blocks = []
        for frame, text, record in zip(frames, ocr_texts, records, strict=True):
            if not text:
                continue
            blocks.append(
                ContentBlock(
                    text=text,
                    kind="paragraph",
                    origin="ocr",
                    ord=VISION_ORD_BASE + len(blocks),
                    start_ms=frame.t_ms,
                    end_ms=frame.t_ms,
                    meta={
                        "timecode_precision": "exact",
                        "frame_path": record.path,
                        "frame_sha256": record.sha256,
                    },
                )
            )
        basis = json.dumps(
            {"model_revision": model_revision, "prompt_version": OCR_PROMPT_VERSION},
            sort_keys=True,
        )
        from siftark.service.indexing import write_blocks

        write_blocks(conn, capture_id, blocks, basis=basis, origins={"ocr"})
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return tuple(record.path for record in records)


# ------------------------------------------------------------------ 编排


#: 视频域媒体 kind 查找序（帧只能来自视频；audio 无法抽帧）
_VIDEO_LOCATE_KINDS: tuple[str, ...] = ("video_cache", "video")


def _locate_video(
    conn: sqlite3.Connection,
    resource_id: str,
    library_root: Path,
    *,
    capture_id: str | None = None,
) -> Path | None:
    """找该资源可用视频媒体；指定 capture_id 时严格同版本并在抽帧前核对登记完整性（R26-B04）。"""
    missing_fallback: Path | None = None
    for kind in _VIDEO_LOCATE_KINDS:
        if capture_id is not None:
            row = conn.execute(
                "SELECT path, bytes, sha256 FROM artifacts WHERE capture_id = ? AND kind = ? "
                "ORDER BY created_at DESC LIMIT 1",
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
                library_root,
                resource_id,
                rel,
                expected_bytes=row["bytes"],
                expected_sha=row["sha256"],
            )
            if verified is not None:
                return verified
            if missing_fallback is None:
                missing_fallback = (
                    library_root / "objects" / resource_id / rel
                    if rel.startswith("captures/")
                    else library_root / rel
                )
    return missing_fallback


def _drive_to_processing(queue: JobQueue, job_id: str, current: JobState) -> None:
    """把视觉 job 从任意进行前状态推到 processing（白名单内的合法边）。"""
    if current is JobState.PROCESSING:
        return
    if current is JobState.QUEUED:
        queue.transition(job_id, JobState.PROBING)
        current = JobState.PROBING
    if current is JobState.PROBING:
        queue.transition(job_id, JobState.METADATA_SAVED)
        current = JobState.METADATA_SAVED
    # 剩余合法起点：metadata_saved / content_saved → processing（其余状态
    # 由 queue.transition 的白名单校验如实 IllegalTransition）
    queue.transition(job_id, JobState.PROCESSING)


def _land(queue: JobQueue, job_id: str, target: JobState, category: str) -> str:
    return queue.transition(job_id, target, error_category=category).state.value


def _model_revision(provider: DeepSeekVisionProvider) -> str | None:
    caps = getattr(provider, "caps", None)
    if callable(caps):
        try:
            return caps().get("model")
        except Exception:  # noqa: BLE001 — 元数据取不到不阻断管道，如实 None
            return None
    return None


def _result(
    *,
    job_id: str,
    resource_id: str,
    capture_id: str | None,
    state: str,
    error_category: str | None,
    plan: UniformStrategy,
    frames_n: int = 0,
    ocr_documents_n: int = 0,
    frame_artifacts: tuple[str, ...] = (),
    frame_times_ms: tuple[int, ...] = (),
    missing: tuple[str, ...] = (),
) -> VisionSampleResult:
    return VisionSampleResult(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=capture_id,
        state=state,
        error_category=error_category,
        strategy_desc=plan.describe(),
        frames_n=frames_n,
        ocr_documents_n=ocr_documents_n,
        frame_artifacts=frame_artifacts,
        frame_times_ms=frame_times_ms,
        missing=missing,
    )


def run_vision_sampling(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    library_root: str | Path,
    policy: Policy,
    provider: DeepSeekVisionProvider,
    resource_id: str,
    strategy: UniformStrategy | None = None,
    media_fetcher: Callable[[sqlite3.Connection, str], Path | None] | None = None,
) -> VisionSampleResult:
    """视觉抽帧入库编排（入口双闸门；纪律清单见模块 docstring）。

    :raises JobNotFound: job 不存在
    :raises ValueError: job 与资源不匹配 / 快照损坏
    :raises siftark.jobs.IllegalTransition: job 处于无法推进的状态
    :raises PermissionDenied: 快照未批 vision（或云端 provider 未批
        cloud_processing）——job 停留 queued（waiting_auth），provider 零调用
    """
    job = queue.get(job_id)
    if job is None:
        raise JobNotFound(job_id)
    if job.resource_id != resource_id:
        raise ValueError("job 与 resource_id 不匹配（视觉抽帧拒绝串资源执行）")

    try:
        snapshot = PermissionSnapshot.from_json(strip_keep_media(json.loads(job.permissions)))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("jobs.permissions 快照损坏，无法反序列化（视觉抽帧拒绝执行）") from exc

    # ---- 双闸门（未授权 = provider 零调用，job 停留 queued 等授权）
    if not snapshot.vision:
        raise PermissionDenied("vision", "scope not granted in current permission snapshot")
    if not has_capture_scoped_authorization(
        conn, resource_id, "vision", job.capture_id, job_id=job_id
    ):
        raise PermissionDenied(
            "vision", "capture-scoped authorization required for multi-capture resource"
        )
    if isinstance(provider, DeepSeekVisionProvider) and not snapshot.cloud_processing:
        raise PermissionDenied(
            "cloud_processing", "scope not granted in current permission snapshot"
        )

    plan = strategy if strategy is not None else DEFAULT_STRATEGY

    with permission_scope(snapshot):
        return _run_authorized(
            conn,
            queue,
            job_id,
            resource_id=resource_id,
            library_root=Path(library_root),
            provider=provider,
            plan=plan,
            media_fetcher=media_fetcher,
        )


def _run_authorized(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    resource_id: str,
    library_root: Path,
    provider: DeepSeekVisionProvider,
    plan: UniformStrategy,
    media_fetcher: Callable[[sqlite3.Connection, str], Path | None] | None = None,
) -> VisionSampleResult:
    """授权链闭合后的执行体（调用方保证 permission_scope 已包住）。"""
    job = queue.get(job_id)
    assert job is not None  # run_vision_sampling 刚读过（同连接无并发写）
    _drive_to_processing(queue, job_id, job.state)

    if job.capture_id:
        capture = conn.execute(
            "SELECT capture_id, dir FROM captures WHERE resource_id = ? AND capture_id = ?",
            (resource_id, job.capture_id),
        ).fetchone()
    else:
        capture = _latest_capture(conn, resource_id)
    capture_id: str | None = capture["capture_id"] if capture is not None else None
    try:
        media = (
            _locate_video(conn, resource_id, library_root, capture_id=capture_id)
            if capture is not None
            else None
        )
    except MediaRetentionError as exc:
        target_state = (
            JobState.UNAVAILABLE
            if exc.category == "schema_mismatch"
            else JobState.RETRYABLE_FAILURE
        )
        _land(queue, job_id, target_state, exc.category)
        return _result(
            job_id=job_id,
            resource_id=resource_id,
            capture_id=capture_id,
            state=target_state.value,
            error_category=exc.category,
            plan=plan,
        )
    if (media is None or not media.is_file()) and capture is not None and media_fetcher is not None:
        # 授权执行期媒体缺口补取（与深读 _deep_media_fetcher 同款协作）：
        # bilibili → ensure_video_media（yt-dlp 拉保守低码率视频轨）。
        # 下载面只在 vision 授权后到达这里（闸门在入口），完整性冲突如实落 unavailable，
        # 其余补取失败如实旁路 needs_file。
        try:
            fetched = media_fetcher(conn, resource_id)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "category", None) == "schema_mismatch":
                _land(queue, job_id, JobState.UNAVAILABLE, "schema_mismatch")
                return _result(
                    job_id=job_id,
                    resource_id=resource_id,
                    capture_id=capture_id,
                    state=JobState.UNAVAILABLE.value,
                    error_category="schema_mismatch",
                    plan=plan,
                )
            fetched = None
        if fetched is not None and fetched.is_file():
            media = fetched
    if media is None or not media.is_file():
        # 无 capture 或无视频媒体（音频资源/未导入/补取失败）：深读同款
        # 四跳落 needs_file（等待用户提供视频文件，如实旁路）
        _land_needs_file(queue, job_id)
        return _result(
            job_id=job_id,
            resource_id=resource_id,
            capture_id=capture_id,
            state=JobState.NEEDS_FILE.value,
            error_category="needs_file",
            plan=plan,
        )

    # ---- 时长 + 抽帧（临时目录用完即删；最终字节经 writer 入库）
    try:
        duration_ms = int(probe_duration(media) * 1000)
    except SegmentationError:
        return _result(
            job_id=job_id,
            resource_id=resource_id,
            capture_id=capture_id,
            state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error"),
            error_category="internal_error",
            plan=plan,
        )
    if not plan_frame_times_ms(duration_ms, plan):
        # 时长取到但计划为空 = duration ≤ 0 = 媒体损坏（如实失败）
        return _result(
            job_id=job_id,
            resource_id=resource_id,
            capture_id=capture_id,
            state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error"),
            error_category="internal_error",
            plan=plan,
        )
    with tempfile.TemporaryDirectory(prefix="clip-vision-") as tmp:
        try:
            frames = sample_frames(media, duration_ms=duration_ms, strategy=plan, tmp_dir=Path(tmp))
        except FrameSampleError:
            return _result(
                job_id=job_id,
                resource_id=resource_id,
                capture_id=capture_id,
                state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error"),
                error_category="internal_error",
                plan=plan,
            )

    # ---- OCR（provider 调用只发生在授权快照内；单帧失败=missing 标记）
    ocr_texts: list[str | None] = []
    missing: list[str] = []
    for frame in frames:
        try:
            ocr_texts.append(ocr_frame(provider, frame))
        except VisionError:
            ocr_texts.append(None)
            missing.append(f"vision_ocr_failed:{frame.t_ms}ms")
    if frames and all(text is None for text in ocr_texts):
        return _result(
            job_id=job_id,
            resource_id=resource_id,
            capture_id=capture_id,
            state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, "vision_failed"),
            error_category="vision_failed",
            plan=plan,
        )

    # ---- 入库（帧字节 + manifest + catalog + documents）
    try:
        paths = persist_frames(
            conn,
            library_root=library_root,
            resource_id=resource_id,
            capture_id=capture_id,
            frames=frames,
            ocr_texts=ocr_texts,
            model_revision=_model_revision(provider),
        )
    except (OSError, ValueError, ManifestInvalid, CaptureIntegrityError):
        return _result(
            job_id=job_id,
            resource_id=resource_id,
            capture_id=capture_id,
            state=_land(queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error"),
            error_category="internal_error",
            plan=plan,
        )

    final = queue.transition(job_id, JobState.COMPLETED)
    return _result(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=capture_id,
        state=final.state.value,
        error_category=None,
        plan=plan,
        frames_n=len(frames),
        ocr_documents_n=sum(1 for text in ocr_texts if text),
        frame_artifacts=paths,
        frame_times_ms=tuple(frame.t_ms for frame in frames),
        missing=tuple(missing),
    )


# ------------------------------------------------------------------ job 登记


def ensure_vision_job(
    conn: sqlite3.Connection,
    queue: JobQueue,
    resource_id: str,
    *,
    default_permissions: str,
    capture_id: str | None = None,
) -> str:
    """为指定版本（缺省最新 capture）确保一个可推进的视觉 job。

    仅复用同版本活跃视觉 job；仅继承同版本真实 job 的权限快照，绝不把
    旧 capture 的 vision 授权继承给 refetch 后的新 capture。
    """
    exists = conn.execute(
        "SELECT 1 FROM resources WHERE resource_id = ?", (resource_id,)
    ).fetchone()
    if exists is None:
        raise JobNotFound(resource_id)

    target_cid = capture_id
    if target_cid is None:
        latest = _latest_capture(conn, resource_id)
        target_cid = latest["capture_id"] if latest is not None else None

    if target_cid is not None:
        row = conn.execute(
            "SELECT job_id FROM jobs WHERE resource_id = ? AND capture_id = ? "
            "AND kind = 'vision' "
            "AND state IN ('queued', 'probing', 'metadata_saved', 'content_saved', 'processing') "
            "ORDER BY created_at, job_id LIMIT 1",
            (resource_id, target_cid),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT job_id FROM jobs WHERE resource_id = ? AND capture_id IS NULL "
            "AND kind = 'vision' "
            "AND state IN ('queued', 'probing', 'metadata_saved', 'content_saved', 'processing') "
            "ORDER BY created_at, job_id LIMIT 1",
            (resource_id,),
        ).fetchone()
    if row is not None:
        return row["job_id"]

    def _has_effective_perms(raw: str | None) -> bool:
        if not raw:
            return False
        try:
            doc = json.loads(raw)
        except (TypeError, ValueError):
            return False
        return isinstance(doc, dict) and bool(doc)

    def _vision_purpose_jobs(pool: list) -> list:
        return [
            item
            for item in pool
            if item.kind in ("capture", "vision") and _has_effective_perms(item.permissions)
        ]

    def _effective_perm_jobs(pool: list) -> list:
        return [item for item in pool if _has_effective_perms(item.permissions)]

    def _select_vision_perm_source(pool: list) -> list:
        return _vision_purpose_jobs(pool) or _effective_perm_jobs(pool)

    jobs = queue.get_by_resource(resource_id)
    real = [item for item in jobs if not is_duplicate_marker(item.state, item.last_error)]
    if target_cid is not None:
        same_cap = [item for item in real if item.capture_id == target_cid]
        same_cap_vision = _vision_purpose_jobs(same_cap)
        if same_cap_vision:
            candidate_perms = same_cap_vision[-1].permissions
            try:
                has_vision_flag = json.loads(candidate_perms).get("vision") is True
            except (TypeError, ValueError, AttributeError):
                has_vision_flag = False
            if has_vision_flag and not has_capture_scoped_authorization(
                conn, resource_id, "vision", target_cid
            ):
                inherited = default_permissions
            else:
                inherited = candidate_perms
        else:
            cap_count = conn.execute(
                "SELECT COUNT(*) FROM captures WHERE resource_id = ?", (resource_id,)
            ).fetchone()[0]
            unbound = [item for item in real if item.capture_id is None]
            unbound_vision = _vision_purpose_jobs(unbound)
            if cap_count == 1 and unbound_vision:
                inherited = unbound_vision[-1].permissions
            else:
                same_cap_any = _effective_perm_jobs(same_cap)
                if same_cap_any:
                    candidate_perms = same_cap_any[-1].permissions
                    try:
                        has_vision_flag = json.loads(candidate_perms).get("vision") is True
                    except (TypeError, ValueError, AttributeError):
                        has_vision_flag = False
                    if has_vision_flag and not has_capture_scoped_authorization(
                        conn, resource_id, "vision", target_cid
                    ):
                        inherited = default_permissions
                    else:
                        inherited = candidate_perms
                else:
                    unbound_any = _effective_perm_jobs(unbound)
                    inherited = (
                        unbound_any[-1].permissions
                        if cap_count == 1 and unbound_any
                        else default_permissions
                    )
    else:
        real_pool = _select_vision_perm_source(real)
        inherited = real_pool[-1].permissions if real_pool else default_permissions

    job_id = new_ulid()
    conn.execute("BEGIN")
    try:
        conn.execute(
            "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES (?, ?, ?, 'vision', 'queued', ?)",
            (job_id, resource_id, target_cid, inherited),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return job_id
