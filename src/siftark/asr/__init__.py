"""ASR 管道（P2-A1 + P2-A2 + P2-A3）：Provider 抽象 → oMLX 实现 → 长音频
分段/合并/缓存 → 统一格式落库与深读编排。

- A1：``OmlxAsrProvider.transcribe`` 被 ``@require_permission("asr")`` 装饰，
  无授权快照/未批准 → PermissionDenied，绝不发起 HTTP（铁律 1）；
- A2：长音频按停顿/有界时长分段（segmentation）、段结果合并去重与失败段
  如实上报（merge）、内容寻址缓存（cache，键不含视频 ID）、全流程编排
  （longform——调用方须在 permission_scope(asr 已批准) 内调用）；
- A3：§6.3 统一中间 JSON 的构建/校验/人读层（transcript_format）与
  深读编排（deep_read——awaiting_deep_read 任务授权后的媒体定位/音频
  提取即删/落库/documents 写入/job 收口）。
"""

from siftark.asr.cache import CACHE_SCHEMA_VERSION, AsrCache, CacheEntry, cache_key
from siftark.asr.deep_read import (
    ASR_FAILED_CATEGORY,
    COVERAGE_LOCAL_TRANSCRIPT,
    VIDEO_SUFFIXES,
    DeepReadOutcome,
    run_deep_read,
)
from siftark.asr.longform import LongformOutcome, transcribe_long
from siftark.asr.merge import (
    DEDUP_SIMILARITY_THRESHOLD,
    DEDUP_WINDOW_CHARS,
    MergeOutcome,
    merge_transcripts,
)
from siftark.asr.omlx import PROBE_WAV_BYTES, OmlxAsrProvider, make_silence_wav, run_probe
from siftark.asr.probe import probe_omlx
from siftark.asr.provider import (
    ASR_ERROR_CATEGORIES,
    AsrError,
    ProviderCaps,
    TranscriptResult,
    TranscriptSegment,
)
from siftark.asr.segmentation import (
    SEGMENTATION_RULES_VERSION,
    SegmentationError,
    detect_pauses,
    extract_segment,
    plan_segments,
    probe_duration,
)
from siftark.asr.transcript_format import (
    TRANSCRIPT_RAW_SCHEMA,
    TRANSCRIPT_SCHEMA_VERSION,
    TranscriptSchemaError,
    build_readable_markdown,
    build_transcript_raw,
    validate_transcript_raw,
)

__all__ = [
    "ASR_ERROR_CATEGORIES",
    "ASR_FAILED_CATEGORY",
    "AsrCache",
    "AsrError",
    "CACHE_SCHEMA_VERSION",
    "COVERAGE_LOCAL_TRANSCRIPT",
    "CacheEntry",
    "DEDUP_SIMILARITY_THRESHOLD",
    "DEDUP_WINDOW_CHARS",
    "DeepReadOutcome",
    "LongformOutcome",
    "MergeOutcome",
    "OmlxAsrProvider",
    "PROBE_WAV_BYTES",
    "ProviderCaps",
    "SEGMENTATION_RULES_VERSION",
    "SegmentationError",
    "TRANSCRIPT_RAW_SCHEMA",
    "TRANSCRIPT_SCHEMA_VERSION",
    "TranscriptResult",
    "TranscriptSchemaError",
    "TranscriptSegment",
    "VIDEO_SUFFIXES",
    "build_readable_markdown",
    "build_transcript_raw",
    "cache_key",
    "detect_pauses",
    "extract_segment",
    "make_silence_wav",
    "merge_transcripts",
    "plan_segments",
    "probe_duration",
    "probe_omlx",
    "run_deep_read",
    "run_probe",
    "transcribe_long",
    "validate_transcript_raw",
]
