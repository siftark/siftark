"""兼容 Chat Completions 的图片模态 provider（P13 视觉理解）。

纪律（与 summarize.llm.DeepSeekLlmProvider 同源）：
- 构造期 https 公网闸门（fetch_external 拒内网/回环）+ 显式模型 ID。
- ``describe`` 挂 ``@require_permission("vision")``——无快照/未授权时
  一次 HTTP 都不发（铁律 1）；
- key 只进请求头；错误脱敏（类别+状态码，零请求响应体）；
- 图片以 base64 data URL 进 content 数组（OpenAI 兼容多模态形态）。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from siftark.policy import (
    NetworkForbidden,
    NetworkGuard,
    Policy,
    read_secret,
    require_permission,
)
from siftark.policy.chat import valid_model_id
from siftark.policy.network import (
    FETCH_EXTERNAL,
    ResponseTooLarge,
    make_pinned_client,
    read_bounded_bytes,
)
from siftark.policy.secrets import SecretRefError

__all__ = ["DeepSeekVisionProvider", "VisionError"]

_MAX_RESPONSE_BYTES = 4 * 1024 * 1024

#: 视觉错误类别（封闭集，脱敏）
VISION_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "endpoint_forbidden",
        "model_forbidden",
        "key_missing",
        "key_invalid",
        "timeout",
        "upstream_error",
        "decode_error",
        "bad_image",
    }
)


class VisionError(Exception):
    """视觉调用失败的脱敏异常（同 LlmError 纪律：类别+状态码，零载荷）。"""

    def __init__(self, category: str, status: int | None = None, detail: str = "") -> None:
        if category not in VISION_ERROR_CATEGORIES:
            raise ValueError(f"unknown vision error category: {category!r}")
        self.category = category
        self.status = status
        super().__init__(f"vision error (category={category}; status={status}; detail={detail})")


class DeepSeekVisionProvider:
    """图片→文本（OCR/描述）。复用 policy.llm 配置（base_url/model/key_ref）。"""

    provider_name = "deepseek-vision"

    def __init__(
        self,
        policy: Policy,
        *,
        transport: httpx.BaseTransport | None = None,
        secrets_dir: str | Path | None = None,
        resolver=None,
    ) -> None:
        cfg = getattr(policy, "llm", None)
        if cfg is None or cfg.provider not in {"deepseek", "openai"}:
            raise VisionError("endpoint_forbidden", detail="policy.llm not configured")
        if urlsplit(cfg.base_url).scheme != "https":
            raise VisionError("endpoint_forbidden", detail="cloud vision requires https")
        if not valid_model_id(cfg.model):
            raise VisionError("model_forbidden", detail="invalid model ID")
        self.policy = policy
        self._base = cfg.base_url.rstrip("/")
        self.endpoint = f"{self._base}/chat/completions"
        self._model = cfg.model
        self._transport = transport
        self._secrets_dir = secrets_dir
        self._resolver = resolver
        self._key_ref = cfg.key_ref
        try:
            NetworkGuard(policy, resolver=resolver).check_url(self.endpoint, FETCH_EXTERNAL)
        except (NetworkForbidden, ValueError) as exc:
            raise VisionError("endpoint_forbidden", detail=type(exc).__name__) from exc

    def _read_key(self) -> str:
        try:
            return read_secret(self._key_ref, secrets_dir=self._secrets_dir)
        except SecretRefError as exc:
            raise VisionError(
                "key_missing", detail=f"secret ref unusable ({type(exc).__name__})"
            ) from exc

    @require_permission("vision")
    def describe(self, prompt: str, image_jpeg: bytes, *, timeout_s: float = 120) -> str:
        """一张 JPEG + 提示词 → 文本。vision 授权闸门内（铁律 1）。"""
        if not image_jpeg:
            raise VisionError("bad_image", detail="empty image bytes")
        key = self._read_key()
        b64 = base64.b64encode(image_jpeg).decode("ascii")
        payload = {
            "model": self._model,
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                        },
                    ],
                }
            ],
        }
        try:
            guard = NetworkGuard(self.policy, resolver=self._resolver)
            guard.check_url(self.endpoint, FETCH_EXTERNAL)
            headers = {"Authorization": f"Bearer {key}", "Accept-Encoding": "identity"}
            client = (
                make_pinned_client(
                    guard,
                    timeout=timeout_s,
                    headers={"Accept-Encoding": "identity"},
                    follow_redirects=False,
                )
                if self._transport is None
                else httpx.Client(
                    transport=self._transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=timeout_s,
                )
            )
            with (
                client,
                client.stream(
                    "POST",
                    self.endpoint,
                    json=payload,
                    headers=headers,
                    timeout=timeout_s,
                ) as response,
            ):
                status = response.status_code
                if not 200 <= status < 300:
                    if status in (401, 403):
                        raise VisionError("key_invalid", status=status)
                    raise VisionError("upstream_error", status=status)
                try:
                    raw = read_bounded_bytes(
                        response, _MAX_RESPONSE_BYTES, label="vision"
                    )
                except ResponseTooLarge as exc:
                    raise VisionError("upstream_error", detail="response_too_large") from exc
        except httpx.TimeoutException as exc:
            raise VisionError("timeout", detail=type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise VisionError("upstream_error", detail=type(exc).__name__) from exc
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise VisionError("decode_error") from exc
        # 同构解析：choices[0].message.content（含分段形态）
        from siftark.summarize.llm import OmlxLlmProvider

        return OmlxLlmProvider._extract_content(doc)

    def caps(self) -> dict[str, str]:
        return {"provider": self.provider_name, "endpoint": self._base, "model": self._model}
