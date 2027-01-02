"""Strict local ASR destination checks and non-transcribing reachability probe."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from siftark.policy.engine import classify_asr_endpoint, endpoint_fingerprint
from siftark.policy.network import LOCAL_MODEL, NetworkForbidden, NetworkGuard

__all__ = [
    "classify_asr_endpoint",
    "endpoint_fingerprint",
    "is_local_asr_ready",
    "probe_local_asr",
]


def _models_url(endpoint: str) -> str:
    parts = urlsplit(endpoint.strip())
    return f"{parts.scheme}://{parts.netloc}/v1/models"


def probe_local_asr(
    endpoint: str,
    *,
    policy: Any = None,
    timeout_s: float = 1.5,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, object]:
    """Check whether a loopback ASR endpoint responds on /v1/models.

    Never sends audio, never follows redirects, never reads proxy env vars,
    enforces ``NetworkGuard(..., LOCAL_MODEL)`` when ``policy`` is supplied,
    and clearly separates reachability from an actual transcription test.
    """
    mode = classify_asr_endpoint(endpoint)
    fp = endpoint_fingerprint(endpoint) if mode != "invalid" else ""
    if mode != "local":
        return {
            "endpoint_mode": mode,
            "endpoint_fingerprint": fp,
            "reachable": False,
            "local_asr_ready": False,
            "tested_transcription": False,
            "reason": "endpoint_not_local" if mode == "remote" else "endpoint_invalid",
            "message": (
                "当前转写地址不是本机回环服务，无法用于自动本地转写。"
                if mode == "remote"
                else "当前转写地址无效，请检查本机服务配置。"
            ),
        }
    url = _models_url(endpoint)
    if policy is not None:
        try:
            NetworkGuard(policy).check_url(url, LOCAL_MODEL)
        except (NetworkForbidden, AttributeError, ValueError):
            return {
                "endpoint_mode": "local",
                "endpoint_fingerprint": fp,
                "reachable": False,
                "local_asr_ready": False,
                "tested_transcription": False,
                "reason": "endpoint_forbidden",
                "message": (
                    "当前本机转写地址不在本地服务白名单中，"
                    "请重新保存转写服务地址或更新策略白名单。"
                ),
            }
    try:
        with httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            response = client.get(url, timeout=timeout_s)
    except httpx.TimeoutException:
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": False,
            "local_asr_ready": False,
            "tested_transcription": False,
            "reason": "timeout",
            "message": "本机转写服务响应超时，请确认服务已启动。",
        }
    except httpx.HTTPError:
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": False,
            "local_asr_ready": False,
            "tested_transcription": False,
            "reason": "unreachable",
            "message": "暂时连不上本机转写服务，请确认服务已启动。",
        }
    if 300 <= response.status_code < 400:
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": False,
            "local_asr_ready": False,
            "tested_transcription": False,
            "reason": "redirect_blocked",
            "message": "本机转写服务返回了重定向，已拒绝跟随。",
        }
    if response.status_code in (401, 403):
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": True,
            "local_asr_ready": False,
            "tested_transcription": False,
            "reason": "auth_required",
            "message": "服务可连接，但需要密钥验证；尚未实测转写。",
        }
    if 200 <= response.status_code < 300:
        model_ready = False
        detected_model: str | None = None
        if response.status_code != 204:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                models = [
                    str(item.get("id", "")).strip()
                    for item in body["data"]
                    if isinstance(item, dict) and str(item.get("id", "")).strip()
                ]
                model_ready = bool(models)
                detected_model = models[0] if models else None
            elif isinstance(body, dict) and isinstance(body.get("model"), str):
                detected_model = body["model"].strip() or None
                model_ready = detected_model is not None
        if not model_ready:
            return {
                "endpoint_mode": "local",
                "endpoint_fingerprint": fp,
                "reachable": True,
                "local_asr_ready": False,
                "model_configured": False,
                "tested_transcription": False,
                "reason": "model_missing",
                "message": "本机转写服务可连接，但未检测到已加载的可用模型。",
            }
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": True,
            "local_asr_ready": True,
            "model_configured": True,
            "detected_model": detected_model,
            "tested_transcription": False,
            "reason": "ok",
            "message": "服务可连接（尚未实测音频转写）。",
        }
    return {
        "endpoint_mode": "local",
        "endpoint_fingerprint": fp,
        "reachable": False,
        "local_asr_ready": False,
        "tested_transcription": False,
        "reason": f"http_{response.status_code}",
        "message": f"本机转写服务返回状态 {response.status_code}。",
    }


def is_local_asr_ready(
    policy: Any,
    *,
    probe_provider: bool = True,
    timeout_s: float = 1.5,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Verify loopback endpoint + available model (via config or /v1/models) + non-401/403 2xx."""
    asr_cfg = getattr(policy, "asr", None) if policy is not None else None
    endpoint = str(getattr(asr_cfg, "endpoint", "") or "").strip()
    has_model_attr = asr_cfg is not None and hasattr(asr_cfg, "model")
    configured_model = str(getattr(asr_cfg, "model", "") or "").strip() if has_model_attr else ""
    if not endpoint:
        return {
            "ready": False,
            "local_asr_ready": False,
            "endpoint_mode": "invalid",
            "endpoint_fingerprint": "",
            "model_configured": bool(configured_model),
            "reachable": False,
            "reason": "unconfigured",
            "message": "尚未配置本地转写服务。",
        }
    mode = classify_asr_endpoint(endpoint)
    fp = endpoint_fingerprint(endpoint) if mode != "invalid" else ""
    if mode != "local":
        return {
            "ready": False,
            "local_asr_ready": False,
            "endpoint_mode": mode,
            "endpoint_fingerprint": fp,
            "model_configured": bool(configured_model),
            "reachable": False,
            "reason": "endpoint_not_local" if mode == "remote" else "endpoint_invalid",
            "message": (
                "当前转写地址不是本机回环服务。"
                if mode == "remote"
                else "本地转写地址无效，请检查配置。"
            ),
        }
    if has_model_attr and not configured_model:
        return {
            "ready": False,
            "local_asr_ready": False,
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "model_configured": False,
            "reachable": False,
            "reason": "model_missing",
            "message": "尚未配置本地转写模型名称，请先在设置中填写。",
        }
    if policy is not None:
        try:
            NetworkGuard(policy).check_url(_models_url(endpoint), LOCAL_MODEL)
        except (NetworkForbidden, AttributeError, ValueError):
            return {
                "ready": False,
                "local_asr_ready": False,
                "endpoint_mode": "local",
                "endpoint_fingerprint": fp,
                "model_configured": bool(configured_model) if has_model_attr else None,
                "reachable": False,
                "reason": "endpoint_forbidden",
                "message": (
                    "当前本机转写地址不在本地服务白名单中，"
                    "请重新保存转写服务地址或更新策略白名单。"
                ),
            }
    if not probe_provider:
        return {
            "ready": False,
            "local_asr_ready": False,
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "model_configured": bool(configured_model) if has_model_attr else None,
            "reachable": None,
            "reason": "unprobed",
            "message": "已配置本机转写地址（未检测连通性）。",
        }
    probe = probe_local_asr(endpoint, policy=policy, timeout_s=timeout_s, transport=transport)
    ready = bool(probe.get("local_asr_ready"))
    return {
        **probe,
        "ready": ready,
        "local_asr_ready": ready,
        "model_configured": bool(probe.get("model_configured", ready)),
    }
