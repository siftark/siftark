"""长音频转写编排（P2-A2）：分段 → 逐段转写 → 合并 → 缓存。

流程（核验报告 §7.2）：sha256(音频) → cache_key → 命中直返；未命中：
probe_duration（真实时长）→ detect_pauses（停顿点；**探测失败退化为
无停顿硬切**——§7.2「按语音停顿**或有界时长**分段」明示有界时长是合法
退路，退化事实记入缓存 merge_meta.pause_detection）→ plan_segments →
逐段 extract_segment + provider.transcribe → merge_transcripts → cache.put。

失败语义（Q02：失败的段落明确列出，不用其他段落推测填补）：

- **每段独立 try**：单段失败不炸全局，段号进 ``failed_segments``，脱敏
  error_category 透传（provider 的 AsrError.category / 分段失败的
  ffmpeg_failed），该段时间范围进 MergeOutcome.missing_spans；
- **全段失败 → LongformOutcome 如实**（coverage unknown + 全部段 failed），
  **不 raise**；
- 授权被拒（PermissionDenied）：闸门是全局的（provider.transcribe 上的
  ``@require_permission("asr")``），不是单段故障——继续跑只会每段白付一次
  ffmpeg 提取，故记首段失败类别 permission_denied 后停止尝试，其余段同样
  标记 failed（对整次运行而言授权确实缺失，这不是编造）。

权限语义：本函数**不重复挂授权装饰器**——provider.transcribe 已挂
``@require_permission("asr")``；调用方应在 ``permission_scope(已批准 asr
的快照)`` 内调用本函数，否则每段都会被闸门拒绝并如上上报。

缓存键成分（cache.cache_key）：音频 sha256 + 模型 ID + 语言 + 参数摘要 +
SEGMENTATION_RULES_VERSION——**不含视频 ID**（§7.2 教训）。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from siftark.asr.cache import AsrCache, CacheEntry, cache_key
from siftark.asr.merge import MergeOutcome, merge_transcripts
from siftark.asr.provider import AsrError, AsrProvider, TranscriptResult
from siftark.asr.segmentation import (
    SEGMENTATION_RULES_VERSION,
    SegmentationError,
    detect_pauses,
    extract_segment,
    plan_segments,
    probe_duration,
)
from siftark.file_hash import sha256_file
from siftark.policy.gate import PermissionDenied

__all__ = ["LongformOutcome", "transcribe_long"]

#: provider 未暴露模型 ID 且调用方未给 model_hint 时的兜底键成分。
#: 用显式占位而不是空串：让「模型未知」的缓存自成一类，绝不与任何已知
#: 模型的缓存混淆（§7.2：模型/版本混淆即缓存污染）。
UNKNOWN_MODEL_ID = "unknown-model"


@dataclass(frozen=True)
class LongformOutcome:
    """长音频转写结果（含缓存与失败事实，全部如实）。"""

    #: 合并后的转写结果 + 失败段时间范围（missing_spans，绝不填补）
    result: MergeOutcome
    #: 本次调用是否命中缓存（True = provider 零调用）
    cache_hit: bool
    #: 分段总数（含失败段）
    segments_n: int
    #: 失败段号（0 起，升序）
    failed_segments: tuple[int, ...]


def _resolve_model_id(provider: AsrProvider, model_hint: str | None) -> str:
    """模型 ID 解析：provider 的廉价属性（如 OmlxAsrProvider.model_id，
    不发探测 HTTP）→ model_hint 参数 → 'unknown-model' 显式占位。"""
    provider_model = getattr(provider, "model_id", None)
    if isinstance(provider_model, str) and provider_model:
        return provider_model
    if model_hint:
        return model_hint
    return UNKNOWN_MODEL_ID


def _all_segments_failed(entry: CacheEntry) -> bool:
    meta = entry.merge_meta
    n = meta.get("segments_n")
    failed = meta.get("failed_segments")
    if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
        return False
    if not isinstance(failed, list):
        return False
    return sorted(failed) == list(range(n))


def _is_cacheable_transcript(result: TranscriptResult) -> bool:
    if result.time_alignment not in ("segment", "word", "none"):
        return False
    if result.coverage_status not in ("complete", "partial", "unknown"):
        return False
    has_searchable = False
    for seg in result.segments:
        if seg.start_ms is None or seg.end_ms is None:
            continue
        if (
            isinstance(seg.start_ms, bool)
            or isinstance(seg.end_ms, bool)
            or seg.start_ms < 0
            or seg.end_ms < 0
            or not isinstance(seg.text, str)
            or not seg.text
        ):
            return False
        if seg.text.strip():
            has_searchable = True
    return has_searchable


def _params_digest(params: Mapping[str, object]) -> str:
    """参数摘要（缓存键成分）：影响转写内容的参数全量、键序无关。"""
    material = json.dumps(dict(params), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _spans_from_meta(meta: Mapping[str, object]) -> tuple[tuple[float, float], ...]:
    raw = meta.get("missing_spans")
    if not isinstance(raw, (list, tuple)):
        return ()
    spans: list[tuple[float, float]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            try:
                spans.append((float(item[0]), float(item[1])))
            except (TypeError, ValueError):
                continue
    return tuple(spans)


def _int_tuple_from_meta(meta: Mapping[str, object], field: str) -> tuple[int, ...]:
    raw = meta.get(field)
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(item for item in raw if isinstance(item, int) and not isinstance(item, bool))


def transcribe_long(
    provider: AsrProvider,
    audio_path: Path,
    *,
    cache_root: Path,
    language: str = "zh",
    max_seg_s: float = 900.0,
    overlap_s: float = 2.0,
    noise_db: float = -35.0,
    min_pause_s: float = 0.6,
    model_hint: str | None = None,
    progress_cb: Callable[[int, int, tuple[float, float]], None] | None = None,
    preflight_check: Callable[[], None] | None = None,
    work_dir: Path | None = None,
    audio_sha256: str | None = None,
    duration_s: float | None = None,
) -> LongformOutcome:
    """长音频转写（分段 → 逐段 → 合并 → 缓存）。

    :param cache_root: 库根（缓存落 ``<cache_root>/cache/asr/``）。
    :param model_hint: provider 不暴露模型 ID 时的缓存键成分；
        provider 与 hint 都没有 → 'unknown-model'（自成一类，不冒充）。
    :param progress_cb: 每段处理前回调 ``(段号, 总段数, (start, end))``。
    :param audio_sha256: 可选预计算音频 SHA-256（避免对大 WAV 重复哈希）。
    :param duration_s: 可选预探测音频时长（秒，避免重复调用 ffprobe）。
    :raises SegmentationError: probe_duration 失败（连真实时长都拿不到，
        分段无从谈起——这是工具链故障，不是段失败，交调用方映射任务状态）。

    权限：调用方须在 ``permission_scope(asr 已批准)`` 内调用（本函数不
    重复挂装饰器，闸门在 provider.transcribe 上）。
    """
    audio_sha = audio_sha256 if audio_sha256 is not None else sha256_file(audio_path)
    model_id = _resolve_model_id(provider, model_hint)
    params: dict[str, object] = {
        "language": language,
        "max_seg_s": max_seg_s,
        "overlap_s": overlap_s,
        "noise_db": noise_db,
        "min_pause_s": min_pause_s,
    }
    key = cache_key(
        audio_sha, model_id, language, _params_digest(params), SEGMENTATION_RULES_VERSION
    )
    cache = AsrCache(cache_root)

    # ------------------------------------------------------------- 缓存命中
    # 全失败或零有效时间戳正文缓存不命中：重跑属显式动作，应真转写而非回放失败。
    entry = cache.load(key)
    if (
        entry is not None
        and not _all_segments_failed(entry)
        and _is_cacheable_transcript(entry.result)
    ):
        if preflight_check is not None:
            preflight_check()
        return LongformOutcome(
            result=MergeOutcome(
                result=entry.result,
                missing_spans=_spans_from_meta(entry.merge_meta),
            ),
            cache_hit=True,
            segments_n=(
                entry.merge_meta["segments_n"]
                if isinstance(entry.merge_meta.get("segments_n"), int)
                and not isinstance(entry.merge_meta.get("segments_n"), bool)
                else 0
            ),
            failed_segments=_int_tuple_from_meta(entry.merge_meta, "failed_segments"),
        )

    # ------------------------------------------------------------- 分段
    resolved_duration_s = (
        float(duration_s)
        if duration_s is not None and float(duration_s) > 0
        else probe_duration(audio_path)
    )
    try:
        pauses = detect_pauses(
            audio_path,
            noise_db=noise_db,
            min_pause_s=min_pause_s,
            duration_s=resolved_duration_s,
            max_seg_s=max_seg_s,
        )
        pause_detection = "ok"
    except SegmentationError:
        # §7.2：停顿探测失败 → 有界时长硬切（plan_segments 无停顿路径），
        # 退化事实进 merge_meta（缓存命中时调用方仍可看到）。
        pauses = ()
        pause_detection = "fallback_hard_cut"
    spans = plan_segments(resolved_duration_s, pauses, max_seg_s=max_seg_s, overlap_s=overlap_s)

    # ------------------------------------------------------------- 逐段转写
    collected: list[tuple[tuple[float, float], TranscriptResult]] = []
    failed: list[int] = []
    permission_denied = False
    seg_dir: Path | None = None
    owns_tmp: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is not None:
        seg_dir = work_dir / "segments"
        seg_dir.mkdir(parents=True, exist_ok=True)
    else:
        owns_tmp = tempfile.TemporaryDirectory(prefix="clip-asr-longform-")
        seg_dir = Path(owns_tmp.name)
    try:
        for idx, (start, end) in enumerate(spans):
            if preflight_check is not None:
                preflight_check()
            if progress_cb is not None:
                progress_cb(idx, len(spans), (start, end))
            seg_path = seg_dir / f"seg-{idx:04d}.wav"
            category: str | None = None
            if permission_denied:
                category = "permission_denied"  # 闸门全局缺失：余段不再白付提取
            else:
                try:
                    # Avoid redundant full-file re-extraction when input is already a single WAV.
                    if (
                        len(spans) == 1
                        and start == 0.0
                        and abs(end - resolved_duration_s) < 1e-6
                        and audio_path.suffix.lower() == ".wav"
                    ):
                        target_audio = audio_path
                    else:
                        extract_segment(audio_path, start, end, seg_path)
                        target_audio = seg_path
                    if preflight_check is not None:
                        preflight_check()
                    provider_lang = None if language == "auto" else language
                    result = provider.transcribe(target_audio, language=provider_lang)
                    if preflight_check is not None:
                        preflight_check()
                except AsrError as exc:
                    category = exc.category
                except SegmentationError as exc:
                    category = exc.category  # ffmpeg_failed（提取失败）
                except PermissionDenied:
                    category = "permission_denied"
                    permission_denied = True
                else:
                    collected.append(((start, end), result))
                    continue
            failed.append(idx)
            collected.append(
                (
                    (start, end),
                    TranscriptResult(
                        segments=(),
                        raw_text=None,
                        time_alignment="none",
                        coverage_status="unknown",
                        model_revision=None,
                        error_category=category,
                    ),
                )
            )
    finally:
        if owns_tmp is not None:
            owns_tmp.cleanup()
        elif seg_dir is not None:
            shutil.rmtree(seg_dir, ignore_errors=True)

    outcome = merge_transcripts(collected)
    if preflight_check is not None:
        preflight_check()

    # ------------------------------------------------------------- 写缓存
    # 部分失败也缓存（已成功段不重转）；仅当至少含 1 条有效时间戳正文时落缓存，
    # 零有效正文（如全失败或纯无时间戳文本）不污染缓存，确保同参数重试会真实重转。
    if _is_cacheable_transcript(outcome.result):
        cache.put(
            key,
            outcome.result,
            merge_meta={
                "missing_spans": [[start, end] for start, end in outcome.missing_spans],
                "segments_n": len(spans),
                "failed_segments": list(failed),
                "rules_version": SEGMENTATION_RULES_VERSION,
                "model_id": model_id,
                "audio_sha256": audio_sha,
                "params": dict(params),
                "pause_detection": pause_detection,
                "duration_s": resolved_duration_s,
            },
        )
    return LongformOutcome(
        result=outcome,
        cache_hit=False,
        segments_n=len(spans),
        failed_segments=tuple(failed),
    )
