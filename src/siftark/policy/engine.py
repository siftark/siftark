"""policy.json 加载（fail-closed）与任务权限快照合并（§3.4）。

任何加载失败（文件缺失 / JSON 损坏 / schema 校验失败 / schema_version
不识别）一律抛 PolicyLoadError，绝不回退到默认值——闸门失灵比没有闸门更危险。
"""

from __future__ import annotations

import dataclasses
import hashlib
import ipaddress
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import jsonschema
from pydantic import ValidationError

from siftark.policy.chat import ChatCatalog, Wire
from siftark.policy.llm_options import LlmOptions
from siftark.policy.local_decision_model import LocalDecisionModelOptions
from siftark.policy.schema import POLICY_SCHEMA, POLICY_SCHEMA_VERSION


class PolicyLoadError(Exception):
    """policy.json 加载失败：缺失 / 损坏 / 校验失败 / schema_version 不识别。"""


@dataclass(frozen=True)
class PermissionSnapshot:
    """任务权限快照（写入 jobs.permissions）。

    默认起步全 False；scope 集合固定为 asr / vision / cloud_processing。
    """

    asr: bool
    vision: bool
    cloud_processing: bool

    def to_json(self) -> dict[str, bool]:
        """序列化为 JSON 可存的普通 dict。"""
        return dataclasses.asdict(self)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> PermissionSnapshot:
        """从 jobs.permissions 反序列化，严格校验（未知/缺失/非布尔一律拒绝）。"""
        unknown = sorted(set(data) - KNOWN_SCOPES)
        if unknown:
            raise ValueError(f"unknown permission scope(s): {', '.join(unknown)}")
        missing = sorted(KNOWN_SCOPES - set(data))
        if missing:
            raise ValueError(f"missing permission scope(s): {', '.join(missing)}")
        bad_types = sorted(k for k, v in data.items() if not isinstance(v, bool))
        if bad_types:
            raise ValueError(f"permission scope value(s) not boolean: {', '.join(bad_types)}")
        return cls(
            asr=data["asr"], vision=data["vision"], cloud_processing=data["cloud_processing"]
        )


KNOWN_SCOPES: frozenset[str] = frozenset(f.name for f in dataclasses.fields(PermissionSnapshot))


@dataclass(frozen=True)
class PermissionsDefault:
    asr: bool
    vision: bool
    cloud_processing: bool


@dataclass(frozen=True)
class MediaRetention:
    keep_audio: bool
    keep_video: bool


@dataclass(frozen=True)
class SnapshotConfig:
    max_lossless_bytes: int
    allow_downscale: bool
    long_edge_px: int


@dataclass(frozen=True)
class RetryConfig:
    max_attempts: int
    backoff_seconds: list[float]


@dataclass(frozen=True)
class NetworkConfig:
    forbid_internal_targets: bool
    local_service_allowlist: list[str]


def classify_asr_endpoint(endpoint: str) -> Literal["local", "remote", "invalid"]:
    """Strictly classify an ASR endpoint without DNS resolution or side effects.

    Only explicit ``http``/``https`` URLs targeting ``localhost``, ``::1``, or
    an IPv4 loopback literal (``127.0.0.0/8``) qualify as ``"local"``.
    """
    if not isinstance(endpoint, str) or not endpoint.strip():
        return "invalid"
    try:
        parts = urlsplit(endpoint.strip())
        _ = parts.port
    except ValueError:
        return "invalid"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "invalid"
    if parts.username is not None or parts.password is not None:
        return "invalid"
    raw_host = parts.hostname.lower()
    if raw_host.endswith(".."):
        return "invalid"
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host:
        return "invalid"
    if host == "localhost":
        return "local"
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return "remote"
    return "local" if addr.is_loopback else "remote"


def endpoint_fingerprint(endpoint: str) -> str:
    """Stable SHA-256 digest of a normalized ASR endpoint (scheme/host/port/path)."""
    try:
        parts = urlsplit(endpoint.strip())
        port = parts.port
    except (AttributeError, ValueError):
        return hashlib.sha256(str(endpoint).encode("utf-8")).hexdigest()
    scheme = parts.scheme.lower()
    raw_host = (parts.hostname or "").lower()
    host = (
        raw_host[:-1]
        if raw_host.endswith(".") and not raw_host.endswith("..")
        else raw_host
    )
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    canonical = f"{scheme}://{netloc}{parts.path.rstrip('/')}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def asr_endpoint_mode(endpoint: str) -> Literal["local", "cloud"]:
    """按 ASR 端点主机区分目的地。旧配置里无法解析的地址不显示为本地。"""
    return "local" if classify_asr_endpoint(endpoint) == "local" else "cloud"


@dataclass(frozen=True)
class AutoTranscriptionConfig:
    """Bounded, opt-in local-only automatic transcription consent."""

    enabled: bool = False
    mode: Literal["local_only"] = "local_only"
    platforms: tuple[str, ...] = ()
    allow_audio_fetch: bool = False
    include_imports: bool = False
    keep_audio: bool = False
    max_duration_minutes: int | None = None
    effective_from: str | None = None
    consent_revision: int = 0
    endpoint_fingerprint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "platforms": list(self.platforms),
            "allow_audio_fetch": self.allow_audio_fetch,
            "include_imports": self.include_imports,
            "keep_audio": self.keep_audio,
            "max_duration_minutes": self.max_duration_minutes,
            "effective_from": self.effective_from,
            "consent_revision": self.consent_revision,
            "endpoint_fingerprint": self.endpoint_fingerprint,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> AutoTranscriptionConfig:
        if not raw:
            return cls()
        return cls(
            enabled=bool(raw.get("enabled", False)),
            mode="local_only",
            platforms=tuple(str(p) for p in raw.get("platforms", ())),
            allow_audio_fetch=bool(raw.get("allow_audio_fetch", False)),
            include_imports=bool(raw.get("include_imports", False)),
            keep_audio=bool(raw.get("keep_audio", False)),
            max_duration_minutes=raw.get("max_duration_minutes"),
            effective_from=raw.get("effective_from"),
            consent_revision=int(raw.get("consent_revision", 0)),
            endpoint_fingerprint=raw.get("endpoint_fingerprint"),
        )


@dataclass(frozen=True)
class AsrConfig:
    endpoint: str
    key_ref: str


@dataclass(frozen=True)
class LlmConfig:
    """云端 LLM 配置（P09：policy.llm 可选块；缺块 = None = 本地 oMLX 兼容）。

    provider 使用 Chat Completions 兼容协议。base_url 须 https
    公网（provider 构造期 NetworkGuard 拒内网/回环）；model 显式固定
    （云端按模型计费，不探测）；key_ref 只以 ~/.secrets/ 路径引用。
    ``semantic_review``（R03-T10）：摘要受控语义复核开关，缺省 True；
    False 时跳过复核调用（省一次计费），确定性层结论保留、脚注如实
    标注 skipped。
    """

    provider: str
    base_url: str
    model: str
    key_ref: str
    semantic_review: bool = True
    options: LlmOptions = field(default_factory=LlmOptions)
    wire: Wire = "deepseek"
    allow_local_http: bool = False

    def __post_init__(self):
        if isinstance(self.options, dict):
            object.__setattr__(self, "options", LlmOptions.model_validate(self.options))


@dataclass(frozen=True)
class Policy:
    """§3.4 policy.json 的全部字段（构造前提：已通过 schema 校验）。"""

    schema_version: int
    privacy_mode: str
    permissions_default: PermissionsDefault
    media_retention: MediaRetention
    snapshot: SnapshotConfig
    retry: RetryConfig
    network: NetworkConfig
    asr: AsrConfig
    llm: LlmConfig | None
    secrets_refs: dict[str, str]
    local_decision_model: LocalDecisionModelOptions | None = None
    chat: ChatCatalog | None = None
    auto_transcription: AutoTranscriptionConfig = field(default_factory=AutoTranscriptionConfig)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Policy:
        """从已通过 schema 校验的 dict 构造（load_policy 内部使用）。"""
        d = dict(data)
        llm = d.get("llm")
        if llm and llm.get("provider") == "openai" and "wire" not in llm:
            llm = {**llm, "wire": "compatible"}
        ldm_raw = d.get("local_decision_model")
        ldm = None if ldm_raw is None else LocalDecisionModelOptions.model_validate(ldm_raw)
        return cls(
            schema_version=d["schema_version"],
            privacy_mode=d["privacy_mode"],
            permissions_default=PermissionsDefault(**d["permissions_default"]),
            media_retention=MediaRetention(**d["media_retention"]),
            snapshot=SnapshotConfig(**d["snapshot"]),
            retry=RetryConfig(**d["retry"]),
            network=NetworkConfig(**d["network"]),
            asr=AsrConfig(**d["asr"]),
            llm=LlmConfig(**llm) if llm else None,
            secrets_refs=dict(d["secrets_refs"]),
            local_decision_model=ldm,
            chat=ChatCatalog.model_validate(d["chat"]) if "chat" in d else None,
            auto_transcription=AutoTranscriptionConfig.from_mapping(d.get("auto_transcription")),
        )


def load_policy(path: str | Path) -> Policy:
    """读 policy.json → jsonschema 校验 → 构造 Policy。fail-closed。

    校验失败信息只含字段位置（json_path），不含字段值。
    """
    p = Path(path).expanduser()
    try:
        raw = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PolicyLoadError(f"cannot read policy file (type={type(exc).__name__})") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PolicyLoadError("policy file is not valid JSON") from exc
    try:
        jsonschema.validate(data, POLICY_SCHEMA)
    except jsonschema.exceptions.ValidationError as exc:
        raise PolicyLoadError(f"policy schema validation failed at {exc.json_path}") from exc
    if data["schema_version"] != POLICY_SCHEMA_VERSION:
        raise PolicyLoadError(
            f"unsupported schema_version {data['schema_version']!r}; "
            f"this engine implements schema_version {POLICY_SCHEMA_VERSION}"
        )
    try:
        return Policy.from_dict(data)
    except ValidationError:
        raise PolicyLoadError("policy llm options are inconsistent") from None


class PolicyEngine:
    """按 permissions_default + 用户单次批准合并出任务权限快照（§3.4）。

    批准只增不减：仅显式批准（True）的 scope 置 True；未批准或显式
    False 都不开启该 scope，批准 asr 不隐含任何其他 scope。未知 scope
    名一律 ValueError，禁止静默吞掉。
    """

    def __init__(self, policy: Policy) -> None:
        self.policy = policy

    def effective_permissions(
        self, approvals: Mapping[str, bool] | None = None
    ) -> PermissionSnapshot:
        defaults = self.policy.permissions_default
        granted: dict[str, bool] = {
            "asr": defaults.asr,
            "vision": defaults.vision,
            "cloud_processing": defaults.cloud_processing,
        }
        if approvals:
            unknown = sorted(set(approvals) - KNOWN_SCOPES)
            if unknown:
                raise ValueError(f"unknown permission scope(s): {', '.join(unknown)}")
            for scope, approved in approvals.items():
                if approved:
                    granted[scope] = True
        return PermissionSnapshot(**granted)
