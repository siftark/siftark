"""policy.json 的 JSON Schema（schema_version 1）。

字段与 docs/EXECUTION_PLAN.md §3.4 的 JSON 原文逐字对应；
fail-closed：所有字段必填、多余字段拒绝、布尔字段必须是 bool。
"""

from __future__ import annotations

from siftark.policy.llm_options import LlmOptions
from siftark.policy.local_decision_model import LocalDecisionModelOptions

POLICY_SCHEMA_VERSION = 1

POLICY_SCHEMA: dict = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "clip-library policy.json (schema_version 1)",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "privacy_mode",
        "permissions_default",
        "media_retention",
        "snapshot",
        "retry",
        "network",
        "asr",
        "secrets_refs",
    ],
    "properties": {
        # 版本号只约束类型；是否支持由 load_policy 显式判定（报错更可读）
        "schema_version": {"type": "integer"},
        "privacy_mode": {"type": "string", "enum": ["cloud_assisted", "strict_local"]},
        "permissions_default": {
            "type": "object",
            "additionalProperties": False,
            "required": ["asr", "vision", "cloud_processing"],
            "properties": {
                "asr": {"type": "boolean"},
                "vision": {"type": "boolean"},
                "cloud_processing": {"type": "boolean"},
            },
        },
        "media_retention": {
            "type": "object",
            "additionalProperties": False,
            "required": ["keep_audio", "keep_video"],
            "properties": {
                "keep_audio": {"type": "boolean"},
                "keep_video": {"type": "boolean"},
            },
        },
        "snapshot": {
            "type": "object",
            "additionalProperties": False,
            "required": ["max_lossless_bytes", "allow_downscale", "long_edge_px"],
            "properties": {
                "max_lossless_bytes": {"type": "integer", "minimum": 0},
                "allow_downscale": {"type": "boolean"},
                "long_edge_px": {"type": "integer", "minimum": 1},
            },
        },
        "retry": {
            "type": "object",
            "additionalProperties": False,
            "required": ["max_attempts", "backoff_seconds"],
            "properties": {
                "max_attempts": {"type": "integer", "minimum": 1},
                "backoff_seconds": {
                    "type": "array",
                    "items": {"type": "number", "minimum": 0},
                },
            },
        },
        "network": {
            "type": "object",
            "additionalProperties": False,
            "required": ["forbid_internal_targets", "local_service_allowlist"],
            "properties": {
                "forbid_internal_targets": {"type": "boolean"},
                "local_service_allowlist": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
        },
        "asr": {
            "type": "object",
            "additionalProperties": False,
            "required": ["endpoint", "key_ref"],
            "properties": {
                "endpoint": {"type": "string", "minLength": 1},
                "key_ref": {"type": "string", "minLength": 1},
            },
        },
        "secrets_refs": {
            "type": "object",
            "additionalProperties": {"type": "string"},
        },
        # Optional LLM configuration block (cloud HTTPS or explicit loopback local HTTP).
        "chat": {"type": "object"},  # Strictly validated by ChatCatalog on load.
        "llm": {
            "type": "object",
            "additionalProperties": False,
            "required": ["provider", "base_url", "model", "key_ref"],
            "properties": {
                "provider": {"type": "string", "enum": ["deepseek", "openai"]},
                "base_url": {"type": "string", "minLength": 1},
                "model": {"type": "string", "minLength": 1},
                "key_ref": {"type": "string"},
                "wire": {"enum": ["compatible", "reasoning", "deepseek"]},
                "semantic_review": {"type": "boolean"},
                "allow_local_http": {"type": "boolean"},
                "options": LlmOptions.model_json_schema(),
            },
        },
        # Optional local discriminative decision model block (fail-closed when absent).
        "local_decision_model": {
            "type": "object",
            "additionalProperties": False,
            "required": ["enabled"],
            "properties": LocalDecisionModelOptions.model_json_schema()["properties"],
        },
        # Bounded opt-in local automatic transcription policy (fail-closed when absent).
        "auto_transcription": {
            "type": "object",
            "additionalProperties": False,
            "required": ["enabled"],
            "properties": {
                "enabled": {"type": "boolean"},
                "mode": {"type": "string", "enum": ["local_only"]},
                "platforms": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "uniqueItems": True,
                },
                "allow_audio_fetch": {"type": "boolean"},
                "include_imports": {"type": "boolean"},
                "keep_audio": {"type": "boolean"},
                "max_duration_minutes": {"type": ["integer", "null"], "minimum": 1, "maximum": 360},
                "effective_from": {"type": ["string", "null"]},
                "consent_revision": {"type": "integer", "minimum": 0},
                "endpoint_fingerprint": {"type": ["string", "null"]},
            },
        },
    },
}
