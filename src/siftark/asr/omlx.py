"""oMLX ASR Provider（P2-A1）：本地 OpenAI 兼容转写端点的第一个真实实现。

安全边界（全部执行层强制，不靠约定）：
- 构造即 ``NetworkGuard.check_url(endpoint, "local_model")``——白名单外
  直接拒（fail-closed），绝不发 HTTP（铁律 5）；
- ``transcribe`` 被 ``@require_permission("asr")`` 装饰——无授权快照 /
  未批准 asr → PermissionDenied，函数体一次不执行（铁律 1，G1-2）；
- key 只经 ``read_secret`` 从 secrets 根读，只进请求头；异常/返回对象
  永不含 key 与响应体原文（铁律 3/6）。

接口纪律（核验报告 §6.3）：上游字段（时间戳有无、模型 ID、错误码）以
实测为准——请求构造「最小 → 按脱敏类别迭代」，响应解析「字段在就用，
不在标 None」，绝不编造时间戳。
"""

from __future__ import annotations

import io
import json
import mimetypes
import tempfile
import wave
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from siftark.asr.provider import (
    AsrError,
    ProviderCaps,
    TranscriptResult,
    TranscriptSegment,
)
from siftark.policy import (
    NetworkForbidden,
    NetworkGuard,
    Policy,
    read_secret,
    secret_is_available,
)
from siftark.policy.engine import asr_endpoint_mode, classify_asr_endpoint
from siftark.policy.gate import PermissionDenied, require_permission
from siftark.policy.network import ResponseTooLarge, make_pinned_client, read_bounded_bytes
from siftark.policy.secrets import SecretRefError

__all__ = ["PROBE_WAV_BYTES", "OmlxAsrProvider", "make_silence_wav", "run_probe"]

#: 探测各步骤的统一超时（秒）；transcribe 超时由调用方传 timeout_s
_PROBE_TIMEOUT_S = 30.0

#: 单次 ASR 响应 JSON 读取上限（16 MiB）
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024

#: 探测时对已知模型 ID 的最大尝试个数（models 清单可能含非 ASR 模型）
_PROBE_MAX_MODEL_ATTEMPTS = 3


def _models_url(endpoint: str) -> str:
    """从 transcribe 端点推导同源 /v1/models（OpenAI 兼容惯例）。"""
    parts = urlsplit(endpoint)
    return f"{parts.scheme}://{parts.netloc}/v1/models"


def check_asr_url(policy: Policy, url: str, *, local_only: bool = False) -> str:
    """ASR 端点双通道闸门（P09.2：转写本地/云端可配）。

    回环端点 → local_model 白名单（oMLX 语义不变）；非回环 → 必须 https
    公网（fetch_external 拒内网/私有；音频明文 http 出机器一律拒）。
    ``local_only=True`` 时强制仅允许严格回环地址（拒绝一切远端/公网/代理）。
    返回 "local" / "cloud"；被拒抛 NetworkForbidden/ValueError（调用方映射）。
    """
    if local_only:
        if classify_asr_endpoint(url) != "local":
            raise NetworkForbidden("endpoint_not_local", url)
        NetworkGuard(policy).check_url(url, "local_model")
        return "local"
    if asr_endpoint_mode(url) == "local":
        NetworkGuard(policy).check_url(url, "local_model")
        return "local"
    if urlsplit(url).scheme != "https":
        raise NetworkForbidden("scheme_forbidden", url)
    NetworkGuard(policy).check_url(url, "fetch_external")
    return "cloud"


class OmlxAsrProvider:
    """oMLX（OpenAI 兼容 /v1/audio/transcriptions）实现。

    ``transport`` / ``secrets_dir`` 是测试注入口（MockTransport / 假 secrets
    根），生产保持 None（真实 transport / ~/.secrets）。
    """

    provider_name = "omlx"

    def __init__(
        self,
        policy: Policy,
        *,
        transport: httpx.BaseTransport | None = None,
        secrets_dir: str | Path | None = None,
        model: str | None = None,
        local_only: bool = False,
        preflight_check: Callable[[], None] | None = None,
    ) -> None:
        # 铁律 5：构造即网络闸门。白名单外 = 配置错误，fail-closed 不再往下走。
        try:
            check_asr_url(policy, policy.asr.endpoint, local_only=local_only)
        except (NetworkForbidden, ValueError) as exc:
            raise AsrError("endpoint_forbidden", detail=type(exc).__name__) from exc

        self.policy = policy
        self.endpoint = policy.asr.endpoint
        self._transport = transport
        self._secrets_dir = secrets_dir
        self._key_ref = policy.asr.key_ref
        self._local_only = local_only
        self._preflight_check = preflight_check
        # key 可选（§5.3）：文件缺失不阻断构造，只记录状态；
        # probe 注明、transcribe 时按 key_missing 拒。
        self.key_available = secret_is_available(self._key_ref, secrets_dir=self._secrets_dir)
        #: 已知模型 ID（构造参数或懒解析结果写入）
        self.model_id: str | None = model

    def resolve_model(self) -> str:
        """懒解析 ASR 模型 ID（transcribe 的 model 字段必填，实测见
        docs/omlx-probe.md）：/v1/models 优先含 ASR/whisper 字样者，
        解析成功后缓存到 self.model_id。无可用模型 → model_unavailable。
        """
        candidates = self.fetch_models()
        lowered = [mid.lower() for mid in candidates]
        pick = next(
            (
                mid
                for mid, low in zip(candidates, lowered, strict=False)
                if "asr" in low or "whisper" in low
            ),
            candidates[0] if candidates else None,
        )
        if pick is None:
            raise AsrError("model_unavailable", detail="no model id resolvable")
        self.model_id = pick
        return pick

    # ------------------------------------------------------------------
    # HTTP 基件
    # ------------------------------------------------------------------

    def _client(self, *, timeout_s: float = _PROBE_TIMEOUT_S) -> httpx.Client:
        if (
            self._transport is not None
            or self._local_only
            or asr_endpoint_mode(self.endpoint) == "local"
        ):
            return httpx.Client(
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                timeout=timeout_s,
                headers={"Accept-Encoding": "identity"},
            )
        return make_pinned_client(
            NetworkGuard(self.policy),
            timeout=timeout_s,
            follow_redirects=False,
            headers={"Accept-Encoding": "identity"},
        )

    @staticmethod
    def _read_json(response: httpx.Response) -> object:
        try:
            raw = read_bounded_bytes(response, _MAX_RESPONSE_BYTES, label="asr")
        except ResponseTooLarge as exc:
            raise AsrError("upstream_error", detail="response_too_large") from exc
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise AsrError("decode_error") from exc

    def _read_key(self) -> str:
        """读 key（只进请求头；任何失败都归入脱敏 key_missing）。"""
        try:
            return read_secret(self._key_ref, secrets_dir=self._secrets_dir)
        except SecretRefError as exc:
            raise AsrError(
                "key_missing", detail=f"secret ref unusable ({type(exc).__name__})"
            ) from exc

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        """按任务卡固定映射把非 2xx 转为脱敏 AsrError（不含响应体）。"""
        status = response.status_code
        if 200 <= status < 300:
            return
        if status in (401, 403):
            raise AsrError("key_invalid", status=status)
        if status == 413:
            raise AsrError("upload_too_large", status=status)
        if status == 404:
            raise AsrError("model_unavailable", status=status)
        raise AsrError("upstream_error", status=status)

    @classmethod
    def _parse_response(cls, response: httpx.Response) -> TranscriptResult:
        """宽容解析 OpenAI 兼容 transcription 形态；绝不编造字段。"""
        doc = cls._read_json(response)
        if not isinstance(doc, dict):
            raise AsrError("decode_error", detail="response JSON is not an object")

        raw_text = doc.get("text")
        if raw_text is not None and not isinstance(raw_text, str):
            raw_text = None

        segments: list[TranscriptSegment] = []
        seg_field = doc.get("segments")
        if isinstance(seg_field, list):
            for item in seg_field:
                if not isinstance(item, dict):
                    continue
                text = item.get("text")
                if not isinstance(text, str):
                    continue  # 没有文本的条目不是可用转写段
                segments.append(
                    TranscriptSegment(
                        start_ms=_seconds_to_ms(item.get("start")),
                        end_ms=_seconds_to_ms(item.get("end")),
                        text=text,
                    )
                )

        words = doc.get("words")
        has_words = isinstance(words, list) and len(words) > 0

        if has_words:
            time_alignment = "word"
        elif segments:
            time_alignment = "segment"
        else:
            time_alignment = "none"

        model_revision = doc.get("model")
        if not isinstance(model_revision, str):
            model_revision = None

        return TranscriptResult(
            segments=tuple(segments),
            raw_text=raw_text,
            time_alignment=time_alignment,
            coverage_status="complete",  # 200 且可解析：本次请求覆盖完整
            model_revision=model_revision,
            error_category=None,
        )

    # ------------------------------------------------------------------
    # AsrProvider 接口
    # ------------------------------------------------------------------

    def fetch_models(self, *, timeout_s: float = _PROBE_TIMEOUT_S) -> list[str]:
        """GET /v1/models → 模型 ID 清单（模型列表属能力元数据，非转写，
        不受 asr 授权闸门管；端点已在构造时过 local_model 白名单）。"""
        if self._preflight_check is not None:
            self._preflight_check()
        url = _models_url(self.endpoint)
        try:
            check_asr_url(self.policy, url, local_only=self._local_only)
        except (NetworkForbidden, ValueError) as exc:
            raise AsrError("endpoint_forbidden", detail=type(exc).__name__) from exc
        headers = {}
        if self.key_available:
            headers["Authorization"] = f"Bearer {self._read_key()}"
        try:
            with (
                self._client(timeout_s=timeout_s) as client,
                client.stream("GET", url, headers=headers, timeout=timeout_s) as response,
            ):
                self._raise_for_status(response)
                doc = self._read_json(response)
        except httpx.TimeoutException as exc:
            raise AsrError("timeout", detail=type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise AsrError("upstream_error", detail=type(exc).__name__) from exc
        data = doc.get("data") if isinstance(doc, dict) else None
        if not isinstance(data, list):
            raise AsrError("decode_error", detail="models payload shape unexpected")
        ids = [item.get("id") for item in data if isinstance(item, dict)]
        return [mid for mid in ids if isinstance(mid, str) and mid]

    @require_permission("asr")
    def transcribe(
        self,
        audio_path: Path,
        *,
        language: str | None = None,
        timeout_s: float = 600,
    ) -> TranscriptResult:
        """multipart POST 转写（铁律 1：闸门前置，无授权绝不开口）。"""
        if self._preflight_check is not None:
            self._preflight_check()
        if self._local_only:
            try:
                check_asr_url(self.policy, self.endpoint, local_only=True)
            except (NetworkForbidden, ValueError) as exc:
                raise AsrError("endpoint_forbidden", detail=type(exc).__name__) from exc
        if not self.key_available:
            raise AsrError("key_missing", detail="key_ref file not found")
        key = self._read_key()
        mime = mimetypes.guess_type(audio_path.name)[0] or "application/octet-stream"

        # 最小请求纪律已由实测修正（docs/omlx-probe.md）：oMLX 的
        # transcriptions 端点 **model 必填**（缺失即 422 invalid_request）。
        # model_id 未定时懒解析：/v1/models 优先含 ASR/whisper 字样者，
        # 解析结果缓存到实例（后续调用零额外探测）。
        model_id = self.model_id or self.resolve_model()
        if self._preflight_check is not None:
            self._preflight_check()
        data: dict[str, str] = {"model": model_id}
        if language is not None:
            data["language"] = language

        try:
            with (
                audio_path.open("rb") as audio_fh,
                self._client(timeout_s=timeout_s) as client,
                client.stream(
                    "POST",
                    self.endpoint,
                    files={"file": (audio_path.name, audio_fh, mime)},
                    data=data,
                    headers={"Authorization": f"Bearer {key}"},
                    timeout=timeout_s,
                ) as response,
            ):
                self._raise_for_status(response)
                return self._parse_response(response)
        except httpx.TimeoutException as exc:
            raise AsrError("timeout", detail=type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise AsrError("upstream_error", detail=type(exc).__name__) from exc

    def probe(self) -> ProviderCaps:
        """探测模型、时间戳和错误码。"""
        return run_probe(self)


def _seconds_to_ms(value: object) -> int | None:
    """上游时间戳（秒，float/int）→ 毫秒 int；非法/缺失 → None（不编造）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(float(value) * 1000))


#: 探测用静音 WAV 的目标字节数（小请求，避免无谓占用上游内存）
PROBE_WAV_BYTES = 512

#: 8 kHz / 16-bit / 单声道：合法且最小的通用 WAV 形态
_WAV_FRAMERATE = 8000
_WAV_SAMPLE_WIDTH = 2
_WAV_CHANNELS = 1


def make_silence_wav(target_bytes: int = PROBE_WAV_BYTES) -> bytes:
    """用 stdlib wave 生成恰好 target_bytes 的合法静音 WAV（不依赖 ffmpeg）。

    先写 1 帧测出头部长度，再按剩余字节精确补静音帧。
    """
    probe = io.BytesIO()
    with wave.open(probe, "wb") as writer:
        writer.setnchannels(_WAV_CHANNELS)
        writer.setsampwidth(_WAV_SAMPLE_WIDTH)
        writer.setframerate(_WAV_FRAMERATE)
        writer.writeframes(b"\x00" * _WAV_SAMPLE_WIDTH)
    frame_bytes = _WAV_CHANNELS * _WAV_SAMPLE_WIDTH
    header_len = len(probe.getvalue()) - frame_bytes
    frames = (target_bytes - header_len) // frame_bytes
    if frames <= 0:
        raise ValueError(f"target_bytes={target_bytes} too small for a valid WAV")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setnchannels(_WAV_CHANNELS)
        writer.setsampwidth(_WAV_SAMPLE_WIDTH)
        writer.setframerate(_WAV_FRAMERATE)
        writer.writeframes(b"\x00" * (frames * frame_bytes))
    return buf.getvalue()


def run_probe(provider: OmlxAsrProvider) -> ProviderCaps:
    """对已构造的 provider 跑三步探测（每步独立 try，失败不中断）。"""
    notes: list[str] = []
    observed_statuses: set[int] = set()

    # ① 模型清单
    model_ids: list[str] = []
    try:
        model_ids = provider.fetch_models()
        notes.append(f"models: 实测到 {len(model_ids)} 个模型 ID")
    except AsrError as exc:
        _record_asr_error(exc, "models", notes, observed_statuses)
    except Exception as exc:  # 探测要活过任何意外，如实记类型名
        notes.append(f"models: 意外错误 (type={type(exc).__name__})")

    # ② 静音 WAV 转写（授权闸门之内；时间戳字段实测）
    ok_model: str | None = None
    result: TranscriptResult | None = None
    try:
        candidates: list[str | None] = (
            model_ids[:_PROBE_MAX_MODEL_ATTEMPTS] if model_ids else [None]
        )
        for candidate in candidates:
            provider.model_id = candidate
            try:
                with tempfile.TemporaryDirectory(prefix="clip-asr-probe-") as tmp:
                    wav_path = Path(tmp) / "probe-silence.wav"
                    wav_path.write_bytes(make_silence_wav())
                    result = provider.transcribe(wav_path, timeout_s=60.0)
                ok_model = candidate
                break
            except AsrError as exc:
                _record_asr_error(exc, "transcribe", notes, observed_statuses)
        # 探测后 provider 状态保持自洽：成功模型（或未验证 → None）
        provider.model_id = ok_model
        if result is not None:
            notes.append(
                f"transcribe: 成功"
                f"（model={ok_model or '(不带 model)'}；"
                f"time_alignment={result.time_alignment}；"
                f"segments={len(result.segments)}）"
            )
        else:
            notes.append("transcribe: 全部候选模型均未成功")
    except PermissionDenied as exc:
        notes.append(f"transcribe: 被授权闸门拒绝（scope={exc.scope}）——未发起 HTTP")
    except Exception as exc:
        notes.append(f"transcribe: 意外错误 (type={type(exc).__name__})")

    # key 状态如实注明（缺失不阻断探测，但 transcribe 会以 key_missing 拒）
    if not provider.key_available:
        notes.append("key: key_ref 文件缺失；transcribe 将以 key_missing 拒绝")
    # 上传上限：本卡不实测（需大文件探测），docs/omlx-probe.md 待真实填写
    notes.append("max_upload_bytes: 未实测（需大文件探测，待真实探测补充）")

    segment_ts: bool | None = None
    word_ts: bool | None = None
    if result is not None:
        segment_ts = bool(result.segments)
        word_ts = result.time_alignment == "word"

    chosen_model = ok_model if ok_model is not None else (model_ids[0] if model_ids else None)
    if result is None and model_ids:
        notes.append(f"model_id 取 models 清单首个（转写未验证）: {model_ids[0]}")

    return ProviderCaps(
        provider_name=provider.provider_name,
        endpoint=provider.endpoint,
        model_id=chosen_model,
        max_upload_bytes=None,
        segment_timestamps=segment_ts,
        word_timestamps=word_ts,
        http_error_codes_observed=tuple(sorted(observed_statuses)),
        notes=tuple(notes),
    )


def _record_asr_error(exc: AsrError, step: str, notes: list[str], observed: set[int]) -> None:
    """把一步的 AsrError 记成脱敏 note + 状态码观测（不记响应体）。"""
    if exc.status is not None:
        observed.add(exc.status)
        notes.append(f"{step}: 失败 category={exc.category} status={exc.status}")
    else:
        notes.append(f"{step}: 失败 category={exc.category}")
