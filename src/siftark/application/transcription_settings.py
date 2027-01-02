"""Trusted desktop settings and bounded opt-in auto-transcription consent."""

from __future__ import annotations

import threading
from typing import Any
from urllib.parse import urlsplit

import jsonschema
from pydantic import SecretStr

from siftark.application.settings import edit_policy
from siftark.asr.destination import (
    classify_asr_endpoint,
    endpoint_fingerprint,
    probe_local_asr,
)
from siftark.jobs import new_ulid
from siftark.jobs.queue import utc_now_iso
from siftark.plugins import iter_platform_plugins
from siftark.policy.engine import AutoTranscriptionConfig
from siftark.policy.schema import POLICY_SCHEMA
from siftark.policy.secrets import SecretRefError, write_secret

AUTO_POLICY_LOCK = threading.RLock()

__all__ = [
    "load_transcription_settings",
    "probe_transcription_service",
    "revoke_auto_policy_grants",
    "save_asr_endpoint",
    "save_transcription_settings",
]


def load_transcription_settings(service: Any) -> dict[str, Any]:
    policy = service.policy
    cfg = policy.auto_transcription
    endpoint = policy.asr.endpoint
    mode = classify_asr_endpoint(endpoint)
    fp = endpoint_fingerprint(endpoint) if mode != "invalid" else ""
    return {
        "endpoint": endpoint,
        "endpoint_mode": mode,
        "endpoint_fingerprint": fp,
        "enabled": cfg.enabled,
        "mode": cfg.mode,
        "platforms": list(cfg.platforms),
        "allow_audio_fetch": cfg.allow_audio_fetch,
        "include_imports": cfg.include_imports,
        "keep_audio": cfg.keep_audio,
        "max_duration_minutes": cfg.max_duration_minutes,
        "effective_from": cfg.effective_from,
        "consent_revision": cfg.consent_revision,
        "endpoint_drifted": bool(
            cfg.enabled and cfg.endpoint_fingerprint and cfg.endpoint_fingerprint != fp
        ),
        "permissions_default_asr": bool(policy.permissions_default.asr),
    }


def probe_transcription_service(service: Any, *, transport=None) -> dict[str, Any]:
    return probe_local_asr(
        service.policy.asr.endpoint,
        policy=service.policy,
        transport=transport,
    )


def revoke_auto_policy_grants(conn, *, reason: str = "policy_changed") -> int:
    stamp = utc_now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT grant_id, action_id FROM action_grants "
            "WHERE grant_type='auto_policy' AND action_kind='video.transcription.request' "
            "AND state='active'"
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE action_grants SET state='revoked', revoked_at=? WHERE grant_id=?",
                (stamp, row["grant_id"]),
            )
            if row["action_id"]:
                conn.execute(
                    "UPDATE action_requests SET state='revoked', error_category=?, updated_at=? "
                    "WHERE action_id=? AND state IN ('confirmed','queued','running')",
                    (reason, stamp, row["action_id"]),
                )
        conn.commit()
        return len(rows)
    except BaseException:
        conn.rollback()
        raise


def save_transcription_settings(
    service: Any,
    *,
    enabled: bool,
    platforms: list[str],
    allow_audio_fetch: bool,
    include_imports: bool,
    keep_audio: bool,
    max_duration_minutes: int | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Persist ``auto_transcription`` without touching ``permissions_default.asr``."""
    with AUTO_POLICY_LOCK:
        return _save_transcription_settings_locked(
            service,
            enabled=enabled,
            platforms=platforms,
            allow_audio_fetch=allow_audio_fetch,
            include_imports=include_imports,
            keep_audio=keep_audio,
            max_duration_minutes=max_duration_minutes,
            expected_revision=expected_revision,
        )


def _save_transcription_settings_locked(
    service: Any,
    *,
    enabled: bool,
    platforms: list[str],
    allow_audio_fetch: bool,
    include_imports: bool,
    keep_audio: bool,
    max_duration_minutes: int | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    with edit_policy(service) as doc:
        current = AutoTranscriptionConfig.from_mapping(doc.get("auto_transcription"))
        if expected_revision is not None and current.consent_revision != expected_revision:
            raise ValueError("转写设置已被其他操作修改，请刷新后重试。")

        supported_asr_platforms = {
            p.id for p in iter_platform_plugins() if p.supports_local_asr
        }
        allowed_platforms = [
            p for p in dict.fromkeys(platforms) if p in supported_asr_platforms
        ]
        endpoint = str(doc.get("asr", {}).get("endpoint", ""))
        mode = classify_asr_endpoint(endpoint)
        fp = endpoint_fingerprint(endpoint) if mode != "invalid" else ""

        if enabled:
            if mode != "local":
                raise ValueError("自动本地转写仅支持本机回环地址，请先检查转写服务配置。")
            if not allowed_platforms and not include_imports:
                raise ValueError("开启自动本地转写前，请至少勾选一个平台或允许处理本地导入。")
            if allowed_platforms and not allow_audio_fetch:
                raise ValueError("允许自动处理在线平台视频时，需要明确确认允许联网获取音频。")
        if max_duration_minutes is not None and not (1 <= int(max_duration_minutes) <= 360):
            raise ValueError("时长上限须在 1 到 360 分钟之间。")

        new_revision = current.consent_revision + 1
        new_cfg = AutoTranscriptionConfig(
            enabled=bool(enabled),
            mode="local_only",
            platforms=tuple(allowed_platforms),
            allow_audio_fetch=bool(allow_audio_fetch),
            include_imports=bool(include_imports),
            keep_audio=bool(keep_audio),
            max_duration_minutes=int(max_duration_minutes)
            if max_duration_minutes is not None
            else None,
            effective_from=utc_now_iso() if enabled else None,
            consent_revision=new_revision,
            endpoint_fingerprint=fp if enabled else None,
        )
        doc["auto_transcription"] = new_cfg.to_dict()
        jsonschema.validate(doc, POLICY_SCHEMA)

    # Disabling, narrowing platforms/duration, or changing keep/fetch revokes pending auto grants.
    duration_tightened = new_cfg.max_duration_minutes is not None and (
        current.max_duration_minutes is None
        or new_cfg.max_duration_minutes < current.max_duration_minutes
    )
    if (
        not new_cfg.enabled
        or not set(current.platforms).issubset(set(new_cfg.platforms))
        or current.endpoint_fingerprint != new_cfg.endpoint_fingerprint
        or (current.include_imports and not new_cfg.include_imports)
        or (current.allow_audio_fetch and not new_cfg.allow_audio_fetch)
        or (current.keep_audio and not new_cfg.keep_audio)
        or duration_tightened
    ):
        with service.catalog_connection() as conn:
            revoke_auto_policy_grants(
                conn, reason="auto_disabled" if not new_cfg.enabled else "policy_changed"
            )

    return load_transcription_settings(service)


def _loopback_host_port_origin(url: str) -> tuple[str, int, str] | None:
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    raw_host = parts.hostname.lower()
    if raw_host.endswith(".."):
        return None
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host:
        return None
    eff_port = port if port is not None else (443 if scheme == "https" else 80)
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    origin = f"{scheme}://{host_fmt}" if port is None else f"{scheme}://{host_fmt}:{port}"
    return host, eff_port, origin


def save_asr_endpoint(
    service: Any,
    *,
    endpoint: str,
    api_key: SecretStr | None = None,
    unbind_key: bool = False,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Update local loopback ASR endpoint (and optional secret ref) safely."""
    cleaned = endpoint.strip()
    if classify_asr_endpoint(cleaned) != "local":
        raise ValueError("本地转写服务地址仅支持本机回环地址（127.0.0.1 / localhost / ::1）。")
    cleaned = cleaned.rstrip("/")
    raw_key = api_key.get_secret_value().strip() if api_key is not None else ""
    if raw_key and unbind_key:
        raise ValueError("请取消解除绑定后再填写新密钥。")
    with AUTO_POLICY_LOCK:
        old_fp = ""
        new_fp = endpoint_fingerprint(cleaned)
        with edit_policy(service) as doc:
            current = AutoTranscriptionConfig.from_mapping(doc.get("auto_transcription"))
            if expected_revision is not None and current.consent_revision != expected_revision:
                raise ValueError("转写设置已被其他操作修改，请刷新后重试。")
            asr_doc = dict(doc.get("asr") or {})
            old_endpoint = str(asr_doc.get("endpoint", ""))
            old_fp = (
                endpoint_fingerprint(old_endpoint)
                if classify_asr_endpoint(old_endpoint) != "invalid"
                else ""
            )
            asr_doc["endpoint"] = cleaned
            if raw_key:
                try:
                    asr_doc["key_ref"] = str(write_secret(f"siftark-asr-{new_ulid()}.key", raw_key))
                except SecretRefError as exc:
                    raise ValueError("密钥格式无效或无法写入本机凭证目录。") from exc
            elif unbind_key:
                asr_doc["key_ref"] = "env:SIFTARK_ASR_API_KEY"
            doc["asr"] = asr_doc
            target = _loopback_host_port_origin(cleaned)
            if target is not None:
                want_host, want_port, origin = target
                net_doc = dict(doc.get("network") or {})
                allowlist = [str(item) for item in (net_doc.get("local_service_allowlist") or [])]
                already = any(
                    (parsed := _loopback_host_port_origin(entry)) is not None
                    and (parsed[0], parsed[1]) == (want_host, want_port)
                    for entry in allowlist
                )
                if not already:
                    allowlist.append(origin)
                    net_doc["local_service_allowlist"] = allowlist
                    doc["network"] = net_doc
            jsonschema.validate(doc, POLICY_SCHEMA)
        if old_fp and old_fp != new_fp:
            with service.catalog_connection() as conn:
                revoke_auto_policy_grants(conn, reason="policy_changed")
        return load_transcription_settings(service)
