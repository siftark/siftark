"""输出 bundle 的 JSON Schema 加载与校验入口（R03-T21，契约 §6）。

schema 文件为 ``bundle.schema.json``（草案 2020-12，``schema_version`` 冻结
为 1），随包分发。本模块提供两个入口：

- :func:`load_bundle_schema`：加载 schema dict（进程内缓存；文件损坏时
  抛 ``SchemaFileError``——发布期资产损坏属致命错误，fail-closed）；
- :func:`validate_bundle`：``obj → list[str]`` 错误清单（**不抛裸异常**，
  消费方拿空列表=合法）。错误串形态 ``$.items[0].citations[2] (required)``
  ——只含字段路径与 validator 类别，不回显字段值（疑似凭证不进日志，
  与 objects/manifest 的 ManifestInvalid 同纪律）。

契约 §6 之外的校验层（脱敏/路径穿越）由 export.redact 与 export.attachments
各自承担；本模块只管结构合法。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

import jsonschema

__all__ = [
    "BUNDLE_SCHEMA_VERSION",
    "SchemaFileError",
    "load_bundle_schema",
    "validate_bundle",
]

#: bundle 结构版本（契约 §6 冻结 v1；schema_version 字段 const 锁定）
BUNDLE_SCHEMA_VERSION = 1

#: schema 文件位置（随包分发的数据文件）
_SCHEMA_FILE = Path(__file__).with_name("bundle.schema.json")


class SchemaFileError(Exception):
    """bundle.schema.json 缺失/损坏（发布期资产错误，消息不含外部数据）。"""


@lru_cache(maxsize=1)
def _schema_cached(mtime_key: str) -> dict:
    del mtime_key  # 仅作缓存键（测试改文件后可失效），不参与逻辑
    try:
        raw = _SCHEMA_FILE.read_text(encoding="utf-8")
        schema = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise SchemaFileError(
            f"bundle.schema.json 不可读或不是合法 JSON（type={type(exc).__name__}）"
        ) from exc
    return schema


def load_bundle_schema() -> dict:
    """加载 bundle v1 schema（lru 缓存；文件 mtime 变化时自动失效）。"""
    try:
        key = str(_SCHEMA_FILE.stat().st_mtime_ns)
    except OSError as exc:
        raise SchemaFileError("bundle.schema.json 不可读（type=OSError）") from exc
    return _schema_cached(key)


@lru_cache(maxsize=1)
def _validator_cached(mtime_key: str) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(load_bundle_schema())


def validate_bundle(obj: object) -> list[str]:
    """结构校验：obj → 错误清单（空列表 = 合法）。

    不抛校验异常（``iter_errors`` 全量收集；排序 ``json_path`` 后取前 8
    条防错误风暴）；非 object 输入返回单条错误。错误串不含字段值。
    """
    if not isinstance(obj, dict):
        return ["$ (type): bundle 必须是 JSON object（mapping）"]
    try:
        key = str(_SCHEMA_FILE.stat().st_mtime_ns)
    except OSError:
        return ["$ (schema): bundle.schema.json 不可读"]
    validator = _validator_cached(key)
    errors = sorted(validator.iter_errors(obj), key=lambda e: (e.json_path, str(e.validator)))
    shown = [_describe(e) for e in errors[:8]]
    if len(errors) > 8:
        shown.append(f"$ (+{len(errors) - 8} more)")
    return shown


def _describe(error: jsonschema.ValidationError) -> str:
    """错误 → ``json_path (validator: 细节)``；细节只含 schema 自身的键名
    （required 的 message 里是 schema 键名，不是字段值），不含被校验对象的
    字段值（疑似凭证不进日志）。"""
    detail = ""
    if error.validator == "required":
        names = re.findall(r"'([^']+)'", error.message)
        if names:
            detail = ": " + ", ".join(names[:6])
    return f"{error.json_path} ({error.validator}{detail})"
