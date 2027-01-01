"""统一转写中间格式（P2-A3）：核验报告 §6.3 schema 的构建 / 校验 / 人读层。

业务端不依赖某个 provider 的返回结构（§6.3「建议统一 ASR 中间格式」），
一律落 ``transcript.raw.json``（schema 见 :data:`TRANSCRIPT_RAW_SCHEMA`，
逐字覆盖 §6.3 字段与枚举）。纪律：

- **不填模型没产出的字段**（§6.3 原文）：置信度 / 说话人 / 词级时间戳
  没有就如实标注——``speaker_diarization`` 恒 ``'unsupported'``
  （docs/omlx-probe.md 实测：Qwen3-ASR-1.7B segment 级时间戳、无词级、
  无说话人分离）；confidence 字段 §6.3 schema 里不存在，**不添加**；
- **时间戳缺失不编造**：merge 后的段仍可能缺 start_ms/end_ms（如 provider
  只回纯文本的退化路径）——§6.3 要求 segment 必带时间戳，此类段防御性
  **跳过并计数**（跳过数 = ``len(merge_outcome.result.segments) -
  len(transcript_raw["segments"])``，调用方据此如实上报）；
- :func:`validate_transcript_raw` 异常消息只含字段路径（json_path）与
  validator 类别，不回显字段值（疑似内容不进日志，同 manifest.py 纪律）。
"""

from __future__ import annotations

from collections.abc import Mapping

import jsonschema

from siftark.asr.merge import MergeOutcome

__all__ = [
    "SPEAKER_DIARIZATION_UNSUPPORTED",
    "TRANSCRIPT_RAW_SCHEMA",
    "TRANSCRIPT_SCHEMA_VERSION",
    "TranscriptSchemaError",
    "build_readable_markdown",
    "build_transcript_raw",
    "validate_transcript_raw",
]

#: transcript.raw.json 的格式版本；§6.3 schema 变更时递增
TRANSCRIPT_SCHEMA_VERSION = 1

#: 说话人分离的如实取值：探测结论（docs/omlx-probe.md）——Qwen3-ASR 无说话人
SPEAKER_DIARIZATION_UNSUPPORTED = "unsupported"

_HEX64 = r"^[0-9a-f]{64}$"

#: §6.3 统一转写中间 JSON 的 JSON Schema（逐字覆盖：schema_version /
#: source_audio_sha256 / engine / model_revision / language / segments /
#: time_alignment / speaker_diarization / coverage_status；无 confidence——
#: §6.3 没有的字段不造，additionalProperties=False 连夹带一起拒）。
TRANSCRIPT_RAW_SCHEMA: dict = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "clip-library transcript.raw.json (schema_version 1)",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "source_audio_sha256",
        "engine",
        "model_revision",
        "language",
        "segments",
        "time_alignment",
        "speaker_diarization",
        "coverage_status",
    ],
    "properties": {
        "schema_version": {"type": "integer", "const": 1},
        "source_audio_sha256": {"type": "string", "pattern": _HEX64},
        "engine": {"type": "string", "minLength": 1},
        "model_revision": {"type": ["string", "null"]},
        "language": {"type": "string", "minLength": 1},
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "start_ms", "end_ms", "text"],
                "properties": {
                    "id": {"type": "string", "minLength": 1},
                    "start_ms": {"type": "integer", "minimum": 0},
                    "end_ms": {"type": "integer", "minimum": 0},
                    "text": {"type": "string", "minLength": 1},
                },
            },
        },
        "time_alignment": {"type": "string", "enum": ["segment", "word", "none"]},
        "speaker_diarization": {
            "type": "string",
            "enum": ["available", "not_run", "unsupported"],
        },
        "coverage_status": {"type": "string", "enum": ["complete", "partial", "unknown"]},
    },
}

_VALIDATOR = jsonschema.Draft202012Validator(TRANSCRIPT_RAW_SCHEMA)

_ALIGNMENT_LABELS: Mapping[str, str] = {
    "segment": "片段级（segment）",
    "word": "词级（word）",
    "none": "无时间戳（none）",
}

_COVERAGE_LABELS: Mapping[str, str] = {
    "complete": "完整（complete）",
    "partial": "部分（partial）",
    "unknown": "未知（unknown）",
}

_DIARIZATION_LABELS: Mapping[str, str] = {
    "available": "有（available）",
    "not_run": "未执行（not_run）",
    "unsupported": "不支持（unsupported）",
}


class TranscriptSchemaError(Exception):
    """transcript.raw.json 不符合 §6.3 schema。

    消息只含字段路径（json_path）与 validator 类别，绝不回显字段值。
    """


def build_transcript_raw(
    merge_outcome: MergeOutcome,
    *,
    audio_sha256: str,
    engine: str = "omlx",
    model_revision: str | None,
    language: str,
) -> dict:
    """A2 合并结果 → §6.3 统一中间 JSON dict（落库前过 validate 自检）。

    - segments：带 start_ms/end_ms（缺时间戳的段防御性跳过——A2 merge 后
      正常不应有 None；跳过数由调用方用段数差值计算并如实上报）；
      id 重新连续编号（seg-0001…，跳过的不占号）；
    - time_alignment / coverage_status 从合并结果透传（保守值已由 merge 取好）；
    - speaker_diarization 恒 ``'unsupported'``（探测实测结论，不因单次结果
      好看而升级）；confidence 等 §6.3 没有的字段一律不造。
    """
    segments: list[dict] = []
    for seg in merge_outcome.result.segments:
        if seg.start_ms is None or seg.end_ms is None:
            continue  # 防御性跳过：§6.3 段必带时间戳，缺失不编造
        segments.append(
            {
                "id": f"seg-{len(segments) + 1:04d}",
                "start_ms": int(seg.start_ms),
                "end_ms": int(seg.end_ms),
                "text": seg.text,
            }
        )
    return {
        "schema_version": TRANSCRIPT_SCHEMA_VERSION,
        "source_audio_sha256": audio_sha256,
        "engine": engine,
        "model_revision": model_revision,
        "language": language,
        "segments": segments,
        "time_alignment": merge_outcome.result.time_alignment,
        "speaker_diarization": SPEAKER_DIARIZATION_UNSUPPORTED,
        "coverage_status": merge_outcome.result.coverage_status,
    }


def validate_transcript_raw(obj: object) -> None:
    """校验 transcript.raw.json 符合 §6.3 schema；不符 raise TranscriptSchemaError。"""
    errors = sorted(_VALIDATOR.iter_errors(obj), key=lambda e: (e.json_path, str(e.validator)))
    if errors:
        shown = "; ".join(f"{e.json_path} ({e.validator})" for e in errors[:5])
        more = f"; (+{len(errors) - 5} more)" if len(errors) > 5 else ""
        raise TranscriptSchemaError(f"transcript schema validation failed: {shown}{more}")


def _mmss(ms: int) -> str:
    """毫秒 → ``mm:ss``（分钟不封顶：61:05 表示 1 小时 1 分 5 秒）。"""
    return f"{ms // 60_000:02d}:{(ms % 60_000) // 1000:02d}"


def build_readable_markdown(
    transcript_raw: Mapping,
    *,
    subtitle_kind_note: str | None = None,
) -> str:
    """§6.3 中间 JSON → 人读 Markdown：头部注记 + ``[mm:ss] 文本`` 行序列。

    头部注记：引擎 / 模型 / 语言 / 时间戳精度 / 说话人分离 / 覆盖状态，
    外加可选 ``subtitle_kind_note``（调用方给的字幕/转写来源与缺失区间
    说明——缺失区间不在 §6.3 JSON 里，由调用方如实注明）。输出确定性：
    不含时间戳等易变字段，同一转写输入必产同一字节串（幂等重写同名文件
    时内容自洽）。
    """
    validate_transcript_raw(transcript_raw)

    def label(labels: Mapping[str, str], value: str) -> str:
        return labels.get(value, value)

    header = [
        "# 转写（可读版）",
        "",
        f"- 引擎: {transcript_raw['engine']}",
        f"- 模型: {transcript_raw['model_revision'] or '未上报'}",
        f"- 语言: {transcript_raw['language']}",
        "- 时间戳精度: "
        f"{label(_ALIGNMENT_LABELS, transcript_raw['time_alignment'])}",
        "- 说话人分离: "
        f"{label(_DIARIZATION_LABELS, transcript_raw['speaker_diarization'])}",
        "- 覆盖状态: "
        f"{label(_COVERAGE_LABELS, transcript_raw['coverage_status'])}",
    ]
    if subtitle_kind_note:
        header.append(f"- 注记: {subtitle_kind_note}")
    header.extend(["", "## 正文", ""])
    body = [
        f"[{_mmss(seg['start_ms'])}] {seg['text']}" for seg in transcript_raw["segments"]
    ]
    if not body:
        body = ["（无带时间戳的转写段——如实为空，不虚构）"]
    return "\n".join(header + body) + "\n"
