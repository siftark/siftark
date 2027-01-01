"""ASR Provider 抽象（P2-A1）：可换 provider、规范返回字段、错误脱敏。

核验报告 §5.3（4DPocket 教训）的改造要求在类型层面落地：
- ``AsrProvider`` Protocol——业务管道只依赖它，换 provider 不改管道；
- ``TranscriptResult`` 规范返回字段，字段对齐 §6.3 统一转写中间 JSON
  （segments / time_alignment / coverage_status / model_revision；schema_version
  与 source_audio_sha256 属 A3 落库卡的职责，本卡不含）；
- ``AsrError`` 只携带脱敏类别（+ HTTP 状态码/异常类型名），**绝不携带
  API key、响应体原文**（铁律 3/6）。

纪律：上游接口字段（时间戳有无、模型 ID、错误码）必须探测实测；
没有的字段一律 None / "unknown"，绝不编造时间戳或覆盖范围。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

__all__ = [
    "ASR_ERROR_CATEGORIES",
    "AsrError",
    "AsrProvider",
    "ProviderCaps",
    "TranscriptResult",
    "TranscriptSegment",
]

#: AsrError.category 的封闭集合（脱敏类别，不是上游原文）
ASR_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "endpoint_forbidden",  # 端点不在 local_model 白名单（NetworkGuard 拒绝）
        "key_missing",  # key_ref 未配置 / 文件缺失 / 引用越界或不可读
        "key_invalid",  # 上游 401/403
        "upload_too_large",  # 上游 413
        "model_unavailable",  # 上游 404
        "timeout",  # 请求超时
        "decode_error",  # 响应不是可解析 JSON
        "upstream_error",  # 其余上游失败（5xx、连接拒绝、未映射 4xx）
    }
)


class AsrError(Exception):
    """ASR 调用失败的脱敏异常。

    消息只含 category、可选 HTTP 状态码与调用方给定的**脱敏** detail
    （内部调用点只传状态码 / 异常类型名 / 固定文案，不传响应体与 key）。
    """

    def __init__(self, category: str, status: int | None = None, detail: str = "") -> None:
        if category not in ASR_ERROR_CATEGORIES:
            raise ValueError(f"unknown asr error category: {category!r}")
        self.category = category
        self.status = status
        self.detail = detail
        parts = [f"asr error (category={category}"]
        if status is not None:
            parts.append(f"status={status}")
        if detail:
            parts.append(f"detail={detail}")
        super().__init__("; ".join(parts) + ")")


@dataclass(frozen=True)
class TranscriptSegment:
    """一段转写文本；start_ms/end_ms 缺失即 None（不编造时间戳）。"""

    start_ms: int | None
    end_ms: int | None
    text: str


@dataclass(frozen=True)
class TranscriptResult:
    """规范返回字段（对齐核验报告 §6.3 中间 JSON 的本卡子集）。

    - time_alignment: 按响应实际字段判定——"word"（有词级时间戳）/
      "segment"（有片段时间戳）/"none"（仅纯文本），不猜。
    - coverage_status: "complete"（200 且可解析）/ "partial" / "unknown"。
    - error_category: 部分失败场景的脱敏类别；完整成功为 None。
    """

    segments: tuple[TranscriptSegment, ...]
    raw_text: str | None
    time_alignment: str
    coverage_status: str
    model_revision: str | None
    error_category: str | None


@dataclass(frozen=True)
class ProviderCaps:
    """能力探测结论（探测实测，不凭记忆预设）。

    布尔型能力字段用 ``bool | None``：None = 未实测（探测步骤未跑成），
    不是 False。notes 为探测结论的自由注记（脱敏：只含状态码/类别/文案）。
    """

    provider_name: str
    endpoint: str
    model_id: str | None
    max_upload_bytes: int | None
    segment_timestamps: bool | None
    word_timestamps: bool | None
    http_error_codes_observed: tuple[int, ...]
    notes: tuple[str, ...]


class AsrProvider(Protocol):
    """ASR 提供方接口（业务管道唯一依赖；换 provider 不改管道）。"""

    def probe(self) -> ProviderCaps:
        """探测实际能力：模型 ID / 上传上限 / 时间戳字段 / 错误码。"""
        ...

    def transcribe(
        self,
        audio_path: Path,
        *,
        language: str | None = None,
        timeout_s: float = 600,
    ) -> TranscriptResult:
        """单文件转写（须在 permission_scope(asr 已批准) 内调用）。"""
        ...
