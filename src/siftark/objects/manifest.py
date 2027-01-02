"""manifest.json 的 JSON Schema、校验与敏感内容禁式扫描（任务卡 P1-T6，§3.2）。

§3.2 禁令逐字：「Cookie、token、带签名媒体 URL 的完整查询串**禁止**写入
manifest 与任何可导出文件。」本模块设两道程序防线：

1. MANIFEST_SCHEMA：逐字覆盖 §3.2 的全部字段与枚举，所有对象层级
   additionalProperties=false——夹带凭证的未知键直接拒收（第一道）；
2. MANIFEST_FORBIDDEN_KEY_TERMS / MANIFEST_FORBIDDEN_PATTERNS：键名黑名单
   （递归子串匹配）+ 序列化文本的已知值形态扫描（SESSDATA=、__biz=、
   chksm= 等），宁严勿松（第二道）。已知误杀（属设计意图）：
   - 键名含 cookie/token/key/secret 等子串的任何键（如 monkey、keyboard）
     会被拒——冻结 schema 的合法键均不含这些子串，误杀只发生在越权键上；
   - URL 值里带 __biz=/chksm=/token= 等签名查询参数（如公众号分享链接
     原样入库）会被拒——这正是禁令要挡的形态，适配器必须先规范化 URL。

时间字段：captured_at 必须是带时区的 ISO-8601（§3.2 原文要求；手写校验，
不依赖 jsonschema format checker）；published_at 为字符串时同样要求带时区。

路径字段：artifacts[].path 为相对 **resource 目录** 的安全相对路径
（``captures/<capture_id>/source.html`` 形态，§3.1 修复后 manifest 落
resource 级）；禁 ``../`` 穿越与绝对路径。

异常纪律：ManifestInvalid 消息只含字段路径（json_path）与失败类别
（validator 关键字 / 模式名），绝不回显字段值——疑似凭证不进日志。
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import unquote

from siftark.objects.layout import SAFE_FILENAME_RE, SAFE_ID_RE

MAX_UNQUOTE_PASSES = 5


def bounded_unquote_layers(value: str, *, max_passes: int = MAX_UNQUOTE_PASSES) -> list[str]:
    """Iteratively percent-decode ``value`` up to ``max_passes`` until a fixed point."""
    if not isinstance(value, str) or "%" not in value or max_passes <= 0:
        return []
    layers: list[str] = []
    current = value
    for _ in range(max_passes):
        decoded = unquote(current)
        if decoded == current:
            break
        layers.append(decoded)
        current = decoded
    return layers


#: 键名黑名单（递归匹配，lower 后做子串命中；宁严勿松）
MANIFEST_FORBIDDEN_KEY_TERMS: tuple[str, ...] = (
    "cookie",
    "authorization",
    "pass_ticket",
    "sessdata",
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "chksm",
    "xsec_token",
    "__biz",
    "apikey",
    "api_key",
    "access_key",
    "private_key",
    "sessionid",
    "session_id",
    "key",
)

#: 序列化文本的敏感值形态（大小写不敏感，高危前缀严格大小写；命中即拒，报模式名不报原文）
MANIFEST_FORBIDDEN_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"set-cookie",
        r"sessdata\s*=",
        r"pass_ticket\s*=",
        r"__biz\s*=",
        r"chksm\s*=",
        r"xsec_token\s*=",
        r"(?<![A-Za-z0-9_])token(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"access[_-]?token(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"refresh[_-]?token(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"api[_-]?key(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"apikey(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"access[_-]?key(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"private[_-]?key(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"secret(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"password(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"passwd(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"(?<![A-Za-z0-9_])signature(?:\s*=|(?:[\"']|\\\"|\\')\s*[:=])",
        r"(?<![A-Za-z0-9_])sig\s*=\s*[^\s,;<>&\"']{8,}",
        r"authorization(?:[\"']|\\\"|\\')?\s*:",
        r"bearer\s+[A-Za-z0-9._+/~-]{8,}",
        r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*://[^/\s?#\"<>\\{}]+@",
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
        r"(?<![A-Za-z0-9_])(?-i:(?:AKIA|ASIA)[0-9A-Z]{16})(?![A-Za-z0-9_])",
        r"(?<![A-Za-z0-9_])(?-i:AIza[0-9A-Za-z_-]{20,})",
        r"(?<![A-Za-z0-9_])(?-i:xox[baprs]-[0-9A-Za-z-]{10,})",
        r"(?<![A-Za-z0-9_])(?-i:github_pat_[0-9A-Za-z_]{20,})",
        r"(?<![A-Za-z0-9_])(?-i:hf_[A-Za-z0-9]{20,})",
        r"(?<![A-Za-z0-9_])(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9_-]{20,})",
        r"(?<![A-Za-z0-9_])(?-i:eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,})",
    )
)

_HEX64 = r"^[0-9a-f]{64}$"

#: §3.2 全部字段与枚举的逐字覆盖（schema_version 1，所有层级禁止未知字段）。
#:
#: 枚举演进记录：P1-T7（2026-10-04）为文章全文归档在 coverage.mode 增加
#: ``"full_text"``——§3.2 原枚举五值全是视频覆盖度口径，文章完整抓取无对应值。
#: 这是**向后兼容扩充**（旧 manifest 仍全部合法），MANIFEST_SCHEMA_VERSION
#: 保持 1，决策详见 .superpowers/sdd/task-P1-T7-report.md。
#: R14-T01（2026-10-15）：content_type 增 ``"image"``（独立图片收藏）、
#: coverage.mode 增 ``"image_content"``、新增可选顶层 ``images`` 数组
#: （导入图片的有限元数据：尺寸/帧数/格式/状态）。同为向后兼容扩充，
#: 旧 manifest 仍全部合法；additionalProperties=false 纪律不放松。
MANIFEST_SCHEMA: dict = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "clip-library manifest.json (schema_version 1)",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "resource_id",
        "capture_id",
        "submitted_url",
        "resolved_page_url",
        "canonical_identity",
        "content_type",
        "access_state",
        "captured_at",
        "published_at",
        "provenance",
        "coverage",
        "permissions",
        "artifacts",
        "relations",
    ],
    "properties": {
        "schema_version": {"type": "integer", "const": 1},
        "resource_id": {"type": "string", "pattern": SAFE_ID_RE.pattern},
        "capture_id": {"type": "string", "pattern": SAFE_ID_RE.pattern},
        "submitted_url": {"type": "string", "minLength": 1},
        "resolved_page_url": {"type": ["string", "null"], "minLength": 1},
        "canonical_identity": {
            "type": "object",
            "additionalProperties": False,
            "required": ["platform", "native_id", "part_id"],
            "properties": {
                "platform": {"type": "string", "minLength": 1},
                "native_id": {"type": "string", "minLength": 1},
                "part_id": {"type": ["string", "null"]},
            },
        },
        "content_type": {
            "type": "string",
            "enum": ["article", "video", "collection", "file", "image"],
        },
        "access_state": {
            "type": "string",
            "enum": ["public", "authenticated", "client_required", "unavailable"],
        },
        "captured_at": {"type": "string"},
        "published_at": {"type": ["string", "null"]},
        "provenance": {
            "type": "object",
            "additionalProperties": False,
            "required": ["adapter", "adapter_revision", "method"],
            "properties": {
                "adapter": {"type": "string", "minLength": 1},
                "adapter_revision": {"type": ["string", "null"]},
                "method": {"type": "string", "minLength": 1},
                # R03-T05 受控渲染取得：可选子对象（视图清单/闸门执行层级/
                # 渲染状态——additionalProperties=false 纪律不放松，键显式）
                "render": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["status"],
                    "properties": {
                        "status": {"type": "string", "minLength": 1},
                        "views": {"type": "array", "items": {"type": "object"}},
                        "enforcement": {
                            "type": ["object", "null"],
                            "additionalProperties": False,
                            "properties": {
                                "navigation": {"type": "boolean"},
                                "redirect": {"type": "boolean"},
                                "subresource": {"type": "boolean"},
                                "popup": {"type": "boolean"},
                                "download": {"type": "boolean"},
                            },
                        },
                    },
                },
            },
        },
        "coverage": {
            "type": "object",
            "additionalProperties": False,
            "required": ["mode", "complete", "missing"],
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": [
                        "metadata_only",
                        "full_text",
                        "platform_subtitle",
                        "local_transcript",
                        "transcript_plus_frames",
                        "partial_deep_read",
                        "image_content",
                    ],
                },
                "complete": {"type": "boolean"},
                "missing": {"type": "array", "items": {"type": "string"}},
            },
        },
        "permissions": {
            "type": "object",
            "additionalProperties": False,
            "required": ["asr", "vision", "cloud_processing"],
            "properties": {
                "asr": {"type": "boolean"},
                "vision": {"type": "boolean"},
                "cloud_processing": {"type": "boolean"},
            },
        },
        "artifacts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "kind",
                    "path",
                    "mime",
                    "bytes",
                    "sha256",
                    "model_revision",
                    "prompt_version",
                ],
                "properties": {
                    "kind": {"type": "string", "minLength": 1},
                    "path": {"type": "string", "minLength": 1},
                    "mime": {"type": ["string", "null"]},
                    "bytes": {"type": "integer", "minimum": 0},
                    "sha256": {"type": "string", "pattern": _HEX64},
                    "model_revision": {"type": ["string", "null"]},
                    "prompt_version": {"type": ["string", "null"]},
                },
            },
        },
        "relations": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "target"],
                "properties": {
                    "type": {
                        "type": "string",
                        "enum": ["embedded_in", "part_of", "repost", "similar"],
                    },
                    "target": {"type": "string", "pattern": SAFE_ID_RE.pattern},
                },
            },
        },
        # R14-T01：可选图片清单（独立图片导入先落；抓取管道映射 T03 扩展）。
        # R14-T03/REV08：抓取侧逐图来源映射加入——`source_url`（远程原 URL，
        # 仅新抓取写入；失败条目 `path` 为 null + 脱敏 `reason`）。键名显式、
        # additionalProperties=false 纪律不放松；旧 manifest（无 images 或无
        # source_url）仍全部合法。字段不得含敏感禁式（沿用第二道扫描）。
        "images": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["ordinal", "path", "status"],
                "properties": {
                    "ordinal": {"type": "integer", "minimum": 1},
                    "source_url": {"type": ["string", "null"]},
                    "path": {"type": ["string", "null"], "minLength": 1},
                    "status": {"type": "string", "enum": ["saved", "failed"]},
                    "reason": {"type": ["string", "null"]},
                    "format": {"type": ["string", "null"]},
                    "width": {"type": ["integer", "null"], "minimum": 1},
                    "height": {"type": ["integer", "null"], "minimum": 1},
                    "frames": {"type": ["integer", "null"], "minimum": 1},
                },
            },
        },
    },
}

_VALIDATOR_LOCK = threading.Lock()
_VALIDATOR: Any = None


def _get_validator() -> Any:
    """Lazy-compile Draft202012Validator on first manifest validation."""
    global _VALIDATOR
    validator = _VALIDATOR
    if validator is not None:
        return validator
    with _VALIDATOR_LOCK:
        if _VALIDATOR is None:
            import jsonschema

            _VALIDATOR = jsonschema.Draft202012Validator(MANIFEST_SCHEMA)
        return _VALIDATOR


class ManifestInvalid(Exception):
    """manifest 不符合 §3.2 schema / 时间格式 / 安全相对路径，或命中敏感禁式。

    消息只含字段路径与失败类别，绝不含字段值。
    """


def validate_manifest(obj: Mapping) -> None:
    """四步校验：jsonschema → 时间带时区 → artifact 安全相对路径 → 禁式扫描。

    不符 raise ManifestInvalid（消息含 jsonschema 错误摘要：字段路径 +
    validator 类别，值一律不回显）。
    """
    if not isinstance(obj, Mapping):
        raise ManifestInvalid("manifest must be a JSON object (mapping)")
    validator = _get_validator()
    errors = sorted(validator.iter_errors(obj), key=lambda e: (e.json_path, str(e.validator)))
    if errors:
        shown = "; ".join(f"{e.json_path} ({e.validator})" for e in errors[:5])
        more = f"; (+{len(errors) - 5} more)" if len(errors) > 5 else ""
        raise ManifestInvalid(f"manifest schema validation failed: {shown}{more}")
    _validate_timestamp(obj["captured_at"], "$.captured_at")
    if isinstance(obj["published_at"], str):
        _validate_timestamp(obj["published_at"], "$.published_at")
    for i, artifact in enumerate(obj["artifacts"]):
        if not is_safe_artifact_relpath(artifact["path"]):
            raise ManifestInvalid(
                f"$.artifacts[{i}].path is not a safe relative path under the resource dir"
            )
    check_forbidden_patterns(obj)


def is_safe_artifact_relpath(value: object) -> bool:
    """artifact.path 必须是相对 **resource 目录** 的安全相对路径。

    形如 ``captures/<capture_id>/source.html``（§3.1：manifest 在 resource
    级，artifact 落 capture 级）。禁绝对路径、反斜杠、空段、``.`` / ``..``
    段；每段过 SAFE_FILENAME_RE（防 ``../`` 穿越出 resource 目录）。
    """
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        return False
    segments = value.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return False
    return all(SAFE_FILENAME_RE.fullmatch(seg) for seg in segments)


def _validate_timestamp(value: object, json_path: str) -> None:
    """ISO-8601 且必须带时区（datetime.fromisoformat 手写校验，3.12 支持 Z）。"""
    if not isinstance(value, str):
        raise ManifestInvalid(f"{json_path} must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ManifestInvalid(f"{json_path} is not a valid ISO-8601 timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ManifestInvalid(f"{json_path} must carry a timezone offset (ISO-8601 with tz)")


def _iter_keys(obj: object, prefix: str = "$") -> Iterator[tuple[str, str]]:
    """递归产出 (json_path, key)——键名黑名单扫描用，覆盖 dict/list/嵌套。"""
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            if isinstance(key, str):
                kpath = f"{prefix}.{key}"
                yield kpath, key
            else:
                kpath = f"{prefix}[{key!r}]"
                yield kpath, repr(key)
            yield from _iter_keys(value, kpath)
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            yield from _iter_keys(item, f"{prefix}[{i}]")


def _iter_string_values(obj: object) -> Iterator[str]:
    """Yield every string leaf inside nested dicts/lists/tuples."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, Mapping):
        for value in obj.values():
            yield from _iter_string_values(value)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_string_values(item)


def check_forbidden_patterns(obj: object) -> None:
    """第二道防线：键名黑名单（递归）+ 序列化文本值形态扫描。

    命中 raise ManifestInvalid（消息只含键路径/模式名，不含命中的原文——
    原文可能就是凭证本身）。
    """
    for kpath, key in _iter_keys(obj):
        lowered = key.lower()
        for term in MANIFEST_FORBIDDEN_KEY_TERMS:
            if term in lowered:
                raise ManifestInvalid(
                    f"manifest forbidden key name at {kpath} (term={term!r}; value suppressed)"
                )
    try:
        text = json.dumps(obj, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        raise ManifestInvalid(
            f"manifest is not JSON-serializable (type={type(exc).__name__})"
        ) from exc
    for pattern in MANIFEST_FORBIDDEN_PATTERNS:
        if pattern.search(text):
            raise ManifestInvalid(
                f"manifest forbidden value pattern matched: {pattern.pattern!r} "
                "(matched text suppressed)"
            )
    for value in _iter_string_values(obj):
        layers = bounded_unquote_layers(value)
        if not layers:
            continue
        for pattern in MANIFEST_FORBIDDEN_PATTERNS:
            if any(pattern.search(layer) for layer in layers):
                raise ManifestInvalid(
                    f"manifest forbidden encoded value pattern matched: {pattern.pattern!r} "
                    "(matched text suppressed)"
                )


def manifest_permissions(permissions_json: str) -> dict[str, bool]:
    """jobs.permissions 快照 → manifest.permissions（坏数据回退全 False）。"""
    from siftark.policy.engine import PermissionSnapshot

    try:
        return PermissionSnapshot.from_json(json.loads(permissions_json)).to_json()
    except (ValueError, TypeError):
        return PermissionSnapshot(False, False, False).to_json()
