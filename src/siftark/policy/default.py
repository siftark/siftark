"""默认 policy.json 内容（§3.4 JSON 原文）与原子写出（tmp + rename）。"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from siftark.paths import default_secrets_dir

DEFAULT_POLICY_DICT: dict[str, Any] = {
    "schema_version": 1,
    "privacy_mode": "cloud_assisted",
    "permissions_default": {"asr": False, "vision": False, "cloud_processing": False},
    "media_retention": {"keep_audio": False, "keep_video": False},
    "snapshot": {"max_lossless_bytes": 512000, "allow_downscale": True, "long_edge_px": 1600},
    "retry": {"max_attempts": 3, "backoff_seconds": [5, 30, 120]},
    "network": {
        "forbid_internal_targets": True,
        "local_service_allowlist": ["http://127.0.0.1:8000"],
    },
    "asr": {
        "endpoint": "http://127.0.0.1:8000/v1/audio/transcriptions",
        "key_ref": str(default_secrets_dir(expand=False) / "omlx_api_key"),
    },
    # Free-form string map for optional platform/plugin credential references.
    "secrets_refs": {},
}


def default_policy_dict() -> dict[str, Any]:
    """Return a fresh default policy dict with OS-aware ``asr.key_ref``."""
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["asr"]["key_ref"] = str(default_secrets_dir(expand=False) / "omlx_api_key")
    return doc


def write_default_policy(path: str | Path) -> Path:
    """把默认政策原子写到 path（同目录 tmp 文件 + os.replace），返回目标路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = default_policy_dict()
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target
