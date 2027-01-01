"""摘要模型 Provider 抽象（P2-S1）：最小接口 + oMLX 本地实现。

与 asr.provider 同款纪律（A1 模式）：

- ``LlmProvider`` Protocol——摘要管道只依赖它，换 provider 不改管道；
- ``LlmError`` 只携带脱敏类别（+ HTTP 状态码 / 异常类型名），**绝不携带
  API key、请求体、响应体原文**（铁律 3/6；脱敏纪律同 A1）；
- 构造即 ``NetworkGuard.check_url(endpoint, "local_model")``——白名单外
  直接拒（fail-closed），绝不发 HTTP（铁律 5）。

授权语义（D7）：本地 LLM 在本机处理已入库文本，**不是云辅助**，因此
``complete`` 不挂 ``@require_permission``；asr 授权覆盖的是「语音转写」
这一敏感输入处理，摘要对已入库转写文本的本地再加工不新增敏感面。
若未来加入云 Provider，**必须**给 ``complete`` 挂
``@require_permission("cloud_processing")``（见 Protocol docstring 的
强制约束）。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from siftark.policy import (
    NetworkForbidden,
    NetworkGuard,
    Policy,
    read_secret,
    require_permission,
    secret_is_available,
)
from siftark.policy.chat import LOOPBACK_HOSTS, valid_model_id
from siftark.policy.network import FETCH_EXTERNAL, make_pinned_client
from siftark.policy.secrets import SecretRefError
from siftark.usage.ledger import UsageRecorder

__all__ = [
    "LLM_ERROR_CATEGORIES",
    "LlmCaps",
    "LlmError",
    "LlmProvider",
    "OmlxLlmProvider",
    "DeepSeekLlmProvider",
    "default_llm_provider",
    "is_local_loopback_llm",
    "is_loopback_llm_url",
    "provider_is_local_loopback",
]

#: LlmError.category 的封闭集合（脱敏类别，不是上游原文）。
#: 前两个只在构造/入口出现；后五个是 complete 的运行时映射
#: （任务卡 P2-S1 固定：key_invalid/model_unavailable/timeout/
#: upstream_error/decode_error）。
LLM_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "endpoint_forbidden",  # 端点不在 local_model 白名单（NetworkGuard 拒绝）
        "key_missing",  # key_ref 未配置 / 文件缺失 / 引用不可读
        "key_invalid",  # 上游 401/403
        "model_unavailable",  # 上游 404
        "timeout",  # 请求超时
        "upstream_error",  # 其余上游失败（5xx、连接错误、未映射 4xx）
        "decode_error",  # 响应不是可解析 JSON / 结构不含可用 content
        "model_forbidden",  # 模型标识无效或不支持所需能力
        "context_limit",  # 调用参数或内容超过已配置边界
        "input_limit",  # 输入超过已配置的单次容量
    }
)


class LlmError(Exception):
    """摘要模型调用失败的脱敏异常。

    消息只含 category、可选 HTTP 状态码与调用方给定的**脱敏** detail
    （内部调用点只传状态码 / 异常类型名 / 固定文案，不传请求响应体与 key）。
    """

    def __init__(self, category: str, status: int | None = None, detail: str = "") -> None:
        if category not in LLM_ERROR_CATEGORIES:
            raise ValueError(f"unknown llm error category: {category!r}")
        self.category = category
        self.status = status
        self.detail = detail
        parts = [f"llm error (category={category}"]
        if status is not None:
            parts.append(f"status={status}")
        if detail:
            parts.append(f"detail={detail}")
        super().__init__("; ".join(parts) + ")")


@dataclass(frozen=True)
class LlmCaps:
    """摘要模型能力声明（最小集：谁、在哪、什么模型）。

    model_id 为 None = 尚未固定（探测式 provider 首次 complete 时解析）。
    """

    provider_name: str
    endpoint: str
    model_id: str | None


class LlmProvider(Protocol):
    """摘要模型接口（摘要管道唯一依赖；换 provider 不改管道）。

    **云 Provider 强制约束**：本 Protocol 的既有实现（OmlxLlmProvider）是
    本地模型（D7：本地处理不触发 cloud_processing）。任何把文本送往外部
    服务的实现**必须**用 ``@require_permission("cloud_processing")`` 装饰
    ``complete``——否则违反铁律 1/5 的程序化执行要求。
    """

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        """一次文本补全（system+user 双消息；返回首个 choice 的 content）。"""
        ...

    def caps(self) -> LlmCaps:
        """能力声明（provider 名 / 端点 / 模型 ID 或 None）。"""
        ...


def _read_llm_key(key_ref: str, secrets_dir: str | Path | None) -> str:
    try:
        return read_secret(key_ref, secrets_dir=secrets_dir)
    except SecretRefError as exc:
        raise LlmError("key_missing", detail=f"secret ref unusable ({type(exc).__name__})") from exc


def is_loopback_llm_url(value: str) -> bool:
    """Return True iff ``value`` is a clean HTTP/HTTPS URL targeting strict loopback."""
    if (
        not isinstance(value, str)
        or not value
        or "?" in value
        or "#" in value
        or "\\" in value
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        return False
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return False
    host = (url.hostname or "").lower()
    return (
        url.scheme in ("http", "https")
        and host in LOOPBACK_HOSTS
        and url.username is None
        and url.password is None
        and port != 0
    )


def is_local_loopback_llm(policy: Policy) -> bool:
    """Return True iff ``policy.llm`` explicitly targets a verified loopback endpoint."""
    cfg = getattr(policy, "llm", None)
    return bool(cfg is not None and cfg.allow_local_http and is_loopback_llm_url(cfg.base_url))


def provider_is_local_loopback(provider: object | None, policy: Policy | None = None) -> bool:
    """Return True iff the outbound ``provider`` itself targets a strict loopback endpoint.

    Never lets a later ``policy.llm.base_url`` switch exempt an already-constructed
    remote provider from live ``cloud_processing`` checks.
    """
    if provider is None:
        return bool(policy is not None and is_local_loopback_llm(policy))
    endpoint = getattr(provider, "endpoint", None)
    if not isinstance(endpoint, str) or not endpoint:
        caps_fn = getattr(provider, "caps", None)
        if callable(caps_fn):
            try:
                endpoint = caps_fn().endpoint
            except Exception:
                return False
    if not isinstance(endpoint, str) or not is_loopback_llm_url(endpoint):
        return False
    if isinstance(provider, OmlxLlmProvider):
        return True
    if hasattr(provider, "_is_local_loopback"):
        return bool(provider._is_local_loopback)
    bound_policy = getattr(provider, "policy", None)
    cfg = getattr(bound_policy, "llm", None) if bound_policy is not None else None
    if cfg is not None:
        return bool(cfg.allow_local_http and is_loopback_llm_url(cfg.base_url))
    return False


def _post_completion(
    provider, payload: dict, key: str, timeout_s: float, *, detailed_errors: bool = True
) -> dict:
    """One HTTP attempt, with optional local metadata accounting and no retries."""
    recorder = provider.usage_recorder
    attempt = recorder.begin(provider.endpoint, provider.model_id) if recorder else None
    status = None
    doc = None
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    is_local = isinstance(provider, OmlxLlmProvider) or bool(
        getattr(provider, "_is_local_loopback", False)
    )
    try:
        if provider._transport is not None:
            client_ctx = httpx.Client(
                transport=provider._transport, follow_redirects=False, trust_env=False
            )
        elif is_local:
            client_ctx = httpx.Client(follow_redirects=False, trust_env=False)
        else:
            guard = NetworkGuard(provider.policy, resolver=getattr(provider, "_resolver", None))
            client_ctx = make_pinned_client(
                guard, timeout=timeout_s, headers=headers, follow_redirects=False
            )
        with client_ctx as client:
            provider.http_requests += 1
            response = client.post(
                provider.endpoint,
                json=payload,
                headers=headers,
                timeout=timeout_s,
            )
        status = response.status_code
        if not 200 <= status < 300:
            category = (
                "key_invalid"
                if status in (401, 403)
                else "model_unavailable"
                if status == 404
                else "upstream_error"
            )
            raise LlmError(category, status=status)
        try:
            doc = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise LlmError("decode_error") from exc
        if not isinstance(doc, dict):
            raise LlmError("decode_error")
    except httpx.HTTPError as exc:
        category = "timeout" if isinstance(exc, httpx.TimeoutException) else "upstream_error"
        if attempt:
            attempt.finish(state="failed", category=category)
        raise LlmError(category, detail=type(exc).__name__ if detailed_errors else "") from exc
    except LlmError as exc:
        if attempt:
            attempt.finish(state="failed", status=status, category=exc.category, doc=doc)
        raise
    except BaseException:
        if attempt:
            attempt.finish(state="failed", status=status, category="client_error", doc=doc)
        raise
    if attempt:
        state, category = _response_result(doc, text_only=detailed_errors)
        attempt.finish(state=state, status=status, doc=doc, category=category)
    return doc


def _response_result(doc: dict, *, text_only: bool) -> tuple[str, str | None]:
    """Classify protocol validity for metrics without changing SDK behavior."""
    try:
        if text_only:
            OmlxLlmProvider._extract_content(doc)
        else:
            choice = doc["choices"][0]
            message = choice["message"]
            content = message.get("content")
            if content is not None and not isinstance(content, str):
                raise ValueError
            calls = message.get("tool_calls") or []
            if not isinstance(calls, list) or len(calls) > 20:
                raise ValueError
            for call in calls:
                function = call["function"]
                values = (function["name"], function["arguments"], call["id"])
                if not all(isinstance(v, str) and v for v in values) or len(values[1]) > 80_000:
                    raise ValueError
            if not content and not calls:
                raise ValueError
        reason = doc["choices"][0].get("finish_reason")
        if reason == "length":
            return "partial", "output_truncated"
        if reason in ("aborted", "insufficient_system_resource", "content_filter"):
            return "failed", "upstream_error"
        if reason not in (None, "stop", "tool_calls"):
            return "failed", "decode_error"
        return "success", None
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, LlmError):
        return "failed", "decode_error"


def _origin(endpoint: str) -> str:
    """从任意端点取同源根 ``scheme://host:port``（剥离 userinfo，oMLX 单服务多端点共用）。"""
    parts = urlsplit(endpoint)
    host = parts.hostname or ""
    if not host:
        return f"{parts.scheme}://"
    try:
        port = parts.port
    except ValueError as exc:
        raise LlmError("endpoint_forbidden", detail="invalid endpoint port") from exc
    netloc_host = f"[{host}]" if ":" in host else host
    netloc = f"{netloc_host}:{port}" if port is not None else netloc_host
    return f"{parts.scheme}://{netloc}"


#: 回环 host 集（构造期断言用）：LLM 端点必须回环——「本地」从推导升级
#: 为校验，即便 policy 白名单放行非回环 origin 也拒（fail-closed）。
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


#: 探测式选模时按子串排除的 ASR 模型关键词（小写匹配）。
#: **不猜**模型能力——只把明显是 ASR 的 id（whisper/asr 字样）跳过，
#: 取余下第一个；清单全是 ASR 字样时退回第一个 id（如实用上游默认）。
_ASR_MODEL_MARKERS: tuple[str, ...] = ("asr", "whisper")


def _pick_llm_model(model_ids: list[str]) -> str | None:
    """从 /v1/models 清单挑第一个非 ASR 模型（探测式启发，docstring 纪律）。"""
    for mid in model_ids:
        if not any(marker in mid.lower() for marker in _ASR_MODEL_MARKERS):
            return mid
    return model_ids[0] if model_ids else None


class OmlxLlmProvider:
    """oMLX（OpenAI 兼容 /v1/chat/completions）本地摘要模型实现。

    端点从 ``policy.asr.endpoint`` 推导同 host:port（oMLX 单服务双端点）；
    构造即断言推导 origin 的 host 为回环（127.0.0.1/localhost/::1，非回环
    raise ``endpoint_forbidden``），再过 ``local_model`` 白名单闸门
    （fail-closed）。key 与 ASR 共用（``policy.asr.key_ref``，oMLX 单 key），
    只进请求头。

    模型选择（探测式，**不猜**）：``model_id=None``（默认）时首次
    ``complete`` 先 GET /v1/models 取第一个非 ASR 字样模型并缓存于实例
    （后续调用不再探测）；显式传 ``model_id`` 则固定。探测选错模型的
    纠正方式 = 显式传 model_id（本 provider 不做能力实测——那属探测卡）。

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
        model_id: str | None = None,
        usage_recorder: UsageRecorder | None = None,
    ) -> None:
        origin = _origin(policy.asr.endpoint)
        # 回环断言（先于白名单闸门）：oMLX 语义就是本机单服务，非回环
        # origin 一律拒——「本地」不靠端点推导的巧合，靠构造期校验保证
        host = (urlsplit(origin).hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            raise LlmError("endpoint_forbidden", detail="llm endpoint must be loopback")
        # 铁律 5：构造即网络闸门。oMLX 单服务多端点共用同一 origin，
        # 检查 origin 上的 /v1/models 即代表 chat 端点（同 host:port 才放行）。
        try:
            NetworkGuard(policy).check_url(f"{origin}/v1/models", "local_model")
        except (NetworkForbidden, ValueError) as exc:
            raise LlmError("endpoint_forbidden", detail=type(exc).__name__) from exc

        self.policy = policy
        self.endpoint = f"{origin}/v1/chat/completions"
        self._models_url = f"{origin}/v1/models"
        self._transport = transport
        self._secrets_dir = secrets_dir
        self._key_ref = policy.asr.key_ref
        # key 可选（与 asr.omlx 同语义）：文件缺失不阻断构造；
        # complete 时按 key_missing 拒。
        self.key_available = secret_is_available(self._key_ref, secrets_dir=self._secrets_dir)
        #: 已固定模型 ID（构造参数或探测结果写入）；None = 未实测
        self.model_id: str | None = model_id
        self.usage_recorder = usage_recorder
        self.http_requests = 0

    # ------------------------------------------------------------------
    # HTTP 基件
    # ------------------------------------------------------------------

    def _client(self) -> httpx.Client:
        return httpx.Client(transport=self._transport, follow_redirects=False, trust_env=False)

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        """按任务卡固定映射把非 2xx 转为脱敏 LlmError（不含响应体）。"""
        status = response.status_code
        if 200 <= status < 300:
            return
        if status in (401, 403):
            raise LlmError("key_invalid", status=status)
        if status == 404:
            raise LlmError("model_unavailable", status=status)
        raise LlmError("upstream_error", status=status)

    def fetch_models(self, *, timeout_s: float = 30.0) -> list[str]:
        """GET /v1/models → 模型 ID 清单（模型列表属能力元数据，非补全）。"""
        try:
            NetworkGuard(self.policy).check_url(self._models_url, "local_model")
        except (NetworkForbidden, ValueError) as exc:
            raise LlmError("endpoint_forbidden", detail=type(exc).__name__) from exc
        headers = {}
        if self.key_available:
            headers["Authorization"] = f"Bearer {_read_llm_key(self._key_ref, self._secrets_dir)}"
        try:
            with self._client() as client:
                response = client.get(self._models_url, headers=headers, timeout=timeout_s)
        except httpx.TimeoutException as exc:
            raise LlmError("timeout", detail=type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            raise LlmError("upstream_error", detail=type(exc).__name__) from exc
        self._raise_for_status(response)
        try:
            doc = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise LlmError("decode_error") from exc
        data = doc.get("data") if isinstance(doc, dict) else None
        if not isinstance(data, list):
            raise LlmError("decode_error", detail="models payload shape unexpected")
        ids = [item.get("id") for item in data if isinstance(item, dict)]
        return [mid for mid in ids if isinstance(mid, str) and mid]

    def _resolve_model(self, *, timeout_s: float) -> str:
        """model_id 未固定时的探测式解析（结果缓存于实例，只探测一次）。"""
        if self.model_id is None:
            self.model_id = _pick_llm_model(self.fetch_models(timeout_s=min(timeout_s, 30.0)))
        if self.model_id is None:
            # 清单为空：不猜模型名，如实失败（不带 model 请求属猜测，拒绝）
            raise LlmError("model_unavailable", detail="models list empty")
        return self.model_id

    @staticmethod
    def _extract_content(doc: object) -> str:
        """宽容解析 choices[0].message.content；结构不含可用文本 → decode_error。

        content 兼容三种形态：str / 若干 {"type":"text","text":…} 的分段列表 /
        其他（拒）。绝不编造缺失字段。
        """
        if not isinstance(doc, dict):
            raise LlmError("decode_error", detail="response JSON is not an object")
        choices = doc.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LlmError("decode_error", detail="choices missing")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return content
        if isinstance(content, list):  # 分段 content（多模态兼容形态）
            parts = [
                item.get("text")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            if parts and all(isinstance(p, str) for p in parts):
                return "".join(parts)
        raise LlmError("decode_error", detail="message content unusable")

    # ------------------------------------------------------------------
    # LlmProvider 接口（本地模型：不挂 require_permission，见模块 docstring）
    # ------------------------------------------------------------------

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        """POST /v1/chat/completions（system+user 双消息，返回首个 content）。"""
        if not self.key_available:
            raise LlmError("key_missing", detail="key_ref file not found")
        key = _read_llm_key(self._key_ref, self._secrets_dir)
        model = self._resolve_model(timeout_s=timeout_s)
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        NetworkGuard(self.policy).check_url(self.endpoint, "local_model")
        doc = _post_completion(self, payload, key, timeout_s)
        return self._extract_content(doc)

    def caps(self) -> LlmCaps:
        """能力声明（model_id 未探测时如实为 None，不猜）。"""
        return LlmCaps(
            provider_name=self.provider_name,
            endpoint=self.endpoint,
            model_id=self.model_id,
        )


# ---------------------------------------------------------------------------
# 云端 Provider（P09：用户拍板 LLM 一律云端 DeepSeek，本地不跑生成模型）
# ---------------------------------------------------------------------------


@require_permission("cloud_processing")
def _enforce_cloud_processing() -> None:
    """Enforce cloud_processing permission snapshot for non-local LLM endpoints."""


class DeepSeekLlmProvider:
    """DeepSeek 云端摘要模型（OpenAI 兼容 ``{base_url}/chat/completions``）。

    与 OmlxLlmProvider 校验方向相反：端点必须是 **https 公网**——构造期
    ``NetworkGuard.check_url(endpoint, fetch_external)`` 拒内网/回环（云 LLM
    不得指回本机）。``policy.llm`` 块即端点同意书：用户显式写下
    base_url/model/key_ref 才存在云端路径，缺块 = 无云（fail-closed）。

    授权语义：文本出机器 = cloud_processing——``complete`` 挂
    ``@require_permission("cloud_processing")``（Protocol docstring 强制
    约束），无快照/未授权时一次 HTTP 都不发。

    model 固定取 ``policy.llm.model``，不探测（云端按模型计费，猜模型 =
    猜账单）。base_url 指向任何 OpenAI 兼容网关均可（https 公网即可）。
    """

    provider_name = "deepseek"

    def __init__(
        self,
        policy: Policy,
        *,
        transport: httpx.BaseTransport | None = None,
        secrets_dir: str | Path | None = None,
        resolver=None,
        usage_recorder: UsageRecorder | None = None,
    ) -> None:
        cfg = getattr(policy, "llm", None)
        if cfg is None or cfg.provider not in {"deepseek", "openai"}:
            raise LlmError("endpoint_forbidden", detail="policy.llm not configured")
        parts = urlsplit(cfg.base_url)
        is_local_loopback = bool(cfg.allow_local_http and is_loopback_llm_url(cfg.base_url))
        if not is_local_loopback and parts.scheme != "https":
            raise LlmError("endpoint_forbidden", detail="cloud llm requires https")
        if not valid_model_id(cfg.model):
            raise LlmError("model_forbidden")
        self.provider_name = cfg.provider
        self.wire = cfg.wire
        self.policy = policy
        self._is_local_loopback = is_local_loopback
        self._base = cfg.base_url.rstrip("/")
        self.endpoint = f"{self._base}/chat/completions"
        self._transport = transport
        self._secrets_dir = secrets_dir
        self._resolver = resolver  # DNS 注入口（离线测试；None=真实解析）
        self._key_ref = cfg.key_ref
        self.key_available = (is_local_loopback and not cfg.key_ref) or secret_is_available(
            cfg.key_ref, secrets_dir=secrets_dir
        )
        self.model_id: str | None = cfg.model
        self.usage_recorder = usage_recorder
        self.http_requests = 0
        if not is_local_loopback:
            try:
                NetworkGuard(policy, resolver=resolver).check_url(self.endpoint, FETCH_EXTERNAL)
            except (NetworkForbidden, ValueError) as exc:
                raise LlmError("endpoint_forbidden", detail=type(exc).__name__) from exc

    def _resolve_key(self) -> str:
        if self._is_local_loopback and not self._key_ref:
            return ""
        return _read_llm_key(self._key_ref, self._secrets_dir)

    def _check_endpoint(self) -> None:
        if self._is_local_loopback:
            if not is_loopback_llm_url(self.endpoint):
                raise LlmError("endpoint_forbidden", detail="local llm requires loopback endpoint")
            return
        NetworkGuard(self.policy, resolver=self._resolver).check_url(self.endpoint, FETCH_EXTERNAL)

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        """POST chat/completions (cloud_processing gate enforced for remote endpoints)."""
        if not self._is_local_loopback:
            _enforce_cloud_processing()
        if not self.key_available:
            raise LlmError("key_missing", detail="key_ref file not found")
        key = self._resolve_key()
        payload = {
            "model": self.model_id,
            "stream": False,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        self._check_endpoint()
        doc = _post_completion(self, payload, key, timeout_s)
        return OmlxLlmProvider._extract_content(doc)  # 同构解析，复用纪律

    def caps(self) -> LlmCaps:
        return LlmCaps(
            provider_name=self.provider_name,
            endpoint=self._base,
            model_id=self.model_id,
        )

    def agent_complete(
        self,
        messages: list[dict],
        *,
        tools: list[dict],
        timeout_s: float = 90,
        on_request=None,
        max_tokens: int | None = None,
        require_tool: bool = False,
        thinking_mode: bool = False,
        effort: str | None = None,
        response_format: dict | None = None,
        temperature: float | int | None = None,
    ) -> dict:
        """An authorized model request with real tool calls (R05-T01).

        Credentials stay inside the provider. The callback counts a request
        immediately before sending it, including uncertain paid failures.
        """
        if not self._is_local_loopback:
            _enforce_cloud_processing()
        if not self.key_available:
            raise LlmError("key_missing")
        key = self._resolve_key()
        try:
            self._check_endpoint()
        except (NetworkForbidden, ValueError) as exc:
            raise LlmError("endpoint_forbidden") from exc
        if not isinstance(thinking_mode, bool):
            raise LlmError("context_limit")
        if response_format is not None and not isinstance(response_format, dict):
            raise LlmError("context_limit")
        if temperature is not None and (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not math.isfinite(temperature)
            or not 0 <= temperature <= 2
        ):
            raise LlmError("context_limit")
        payload = {"model": self.model_id, "stream": False, "messages": messages}
        if response_format is not None:
            payload["response_format"] = response_format
        if temperature is not None and not thinking_mode and self.wire != "reasoning":
            payload["temperature"] = temperature
        if self.wire == "deepseek":
            payload["thinking"] = {"type": "enabled" if thinking_mode else "disabled"}
            if thinking_mode:
                payload["reasoning_effort"] = effort or "low"
        elif self.wire == "reasoning":
            # No implicit "none" for a separate verifier or translation request.
            if effort is not None or thinking_mode:
                payload["reasoning_effort"] = (effort or "low") if thinking_mode else "none"
        elif thinking_mode:
            raise LlmError("model_forbidden")
        if max_tokens is not None:
            if (
                type(max_tokens) is not int
                or not 1 <= max_tokens <= self.policy.llm.options.max_output_tokens
            ):
                raise LlmError("context_limit")
            field = "max_completion_tokens" if self.wire == "reasoning" else "max_tokens"
            payload[field] = max_tokens
        if tools:
            # Keep typed output validation in the SDK. Some APIs reject a forced
            # tool call while thinking, even when the final result is structured.
            payload["tools"] = tools
            if self.wire == "deepseek":
                force = require_tool and not thinking_mode
                payload["tool_choice"] = "required" if force else "auto"
                payload["parallel_tool_calls"] = False
        # A conservative local bound avoids sending oversized inputs. This is
        # UTF-8 payload bytes plus framing, not a claimed provider token count.
        # Actual cumulative usage is checked from the provider's usage fields.
        allowance = max_tokens or (65_536 if thinking_mode else 8_192)
        input_bound = len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) + 512
        options = self.policy.llm.options
        if input_bound > min(options.max_input_tokens, options.context_window - allowance):
            raise LlmError("input_limit")
        if on_request is not None:
            on_request()
        return _post_completion(self, payload, key, timeout_s, detailed_errors=False)


def default_llm_provider(policy: Policy, *, transport=None) -> LlmProvider:
    """policy 驱动的默认 provider（summarize/ask/CLI 共用工厂）。

    ``policy.llm`` 配了 deepseek → 云端；缺块 → oMLX 本地（旧 policy 兼容）。
    **永不做本地↔云端互相兜底**（用户决定 2026-10-05：LLM 不占本机算力，
    云端失败就如实失败）。构造失败由调用方按既有语义处理（degrade/fail）。
    """
    if getattr(policy, "llm", None) is not None:
        return DeepSeekLlmProvider(policy, transport=transport)
    return OmlxLlmProvider(policy, transport=transport)
