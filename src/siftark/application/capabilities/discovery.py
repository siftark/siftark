"""Software capability discovery and local readiness checks (zero cloud calls)."""

from __future__ import annotations

from typing import Any

from siftark import capabilities as platform_caps
from siftark.application.capabilities.context import InteractionContext
from siftark.application.experience import ai_wait_reason
from siftark.application.transcription_settings import (
    load_transcription_settings,
    probe_transcription_service,
)

__all__ = ["system_capabilities", "system_readiness"]


def _platform_matrix() -> list[dict[str, Any]]:
    rows = []
    for cap in platform_caps.PLATFORM_CAPABILITIES.values():
        rows.append(
            {
                "platform": cap.platform,
                "display_name": cap.display_name,
                "capabilities": sorted(cap.capabilities),
                "capability_labels": [
                    platform_caps.CAPABILITY_LABELS.get(k, k) for k in sorted(cap.capabilities)
                ],
                "limits": list(cap.limits),
            }
        )
    return rows


def system_readiness(service: Any, *, probe_asr: bool = False) -> dict[str, Any]:
    tx = load_transcription_settings(service)
    asr_probe = probe_transcription_service(service) if probe_asr else None
    wait_reason = ai_wait_reason(service)
    return {
        "ai_chat": {
            "ready": wait_reason is None,
            "reason": wait_reason,
        },
        "local_asr": {
            "endpoint_mode": tx["endpoint_mode"],
            "endpoint_drifted": tx["endpoint_drifted"],
            "auto_transcription_enabled": tx["enabled"],
            "auto_platforms": tx["platforms"],
            "keep_audio_default": tx["keep_audio"],
            "permissions_default_asr": tx["permissions_default_asr"],
            "probe": asr_probe,
        },
        "platforms": _platform_matrix(),
    }


def system_capabilities(
    registry: Any,
    service: Any,
    ctx: InteractionContext,
    *,
    domain: str | None = None,
    probe_asr: bool = False,
) -> dict[str, Any]:
    return {
        "caller": ctx.caller,
        "capabilities": registry.describe_all(service, caller=ctx.caller, domain=domain),
        "readiness": system_readiness(service, probe_asr=probe_asr),
    }
