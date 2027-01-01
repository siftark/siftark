"""Strict local ASR destination checks and non-transcribing reachability probe."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from siftark.policy.engine import classify_asr_endpoint, endpoint_fingerprint

__all__ = ["classify_asr_endpoint", "endpoint_fingerprint", "probe_local_asr"]


def _models_url(endpoint: str) -> str:
    parts = urlsplit(endpoint.strip())
    return f"{parts.scheme}://{parts.netloc}/v1/models"


def probe_local_asr(
    endpoint: str,
    *,
    timeout_s: float = 1.5,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, object]:
    """Check whether a loopback ASR endpoint responds on /v1/models.

    Never sends audio, never follows redirects, never reads proxy env vars,
    and clearly separates reachability from an actual transcription test.
    """
    mode = classify_asr_endpoint(endpoint)
    fp = endpoint_fingerprint(endpoint) if mode != "invalid" else ""
    if mode != "local":
        return {
            "endpoint_mode": mode,
            "endpoint_fingerprint": fp,
            "reachable": False,
            "tested_transcription": False,
            "reason": "endpoint_not_local" if mode == "remote" else "endpoint_invalid",
            "message": (
                "当前转写地址不是本机回环服务，无法用于自动本地转写。"
                if mode == "remote"
                else "当前转写地址无效，请检查本机服务配置。"
            ),
        }
    url = _models_url(endpoint)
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
            "tested_transcription": False,
            "reason": "timeout",
            "message": "本机转写服务响应超时，请确认服务已启动。",
        }
    except httpx.HTTPError:
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": False,
            "tested_transcription": False,
            "reason": "unreachable",
            "message": "暂时连不上本机转写服务，请确认服务已启动。",
        }
    if 300 <= response.status_code < 400:
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": False,
            "tested_transcription": False,
            "reason": "redirect_blocked",
            "message": "本机转写服务返回了重定向，已拒绝跟随。",
        }
    if response.status_code in (401, 403):
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": True,
            "tested_transcription": False,
            "reason": "auth_required",
            "message": "服务可连接，但需要密钥验证；尚未实测转写。",
        }
    if 200 <= response.status_code < 300:
        return {
            "endpoint_mode": "local",
            "endpoint_fingerprint": fp,
            "reachable": True,
            "tested_transcription": False,
            "reason": "ok",
            "message": "服务可连接（尚未实测音频转写）。",
        }
    return {
        "endpoint_mode": "local",
        "endpoint_fingerprint": fp,
        "reachable": False,
        "tested_transcription": False,
        "reason": f"http_{response.status_code}",
        "message": f"本机转写服务返回状态 {response.status_code}。",
    }
