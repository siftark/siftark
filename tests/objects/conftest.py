"""tests/objects 公共夹具：全部离线，只用 tmp_path 假库根，零网络。

绝不含真实库根（~/Documents/Siftark Library/）路径；manifest 构造器
按 §3.2 原文结构填充合法值，供 schema/禁式/写入器测试复用。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from siftark.objects.writer import ArtifactRecord

#: 固定的合法 ULID（Crockford Base32，26 字符，无 I/L/O/U）
RESOURCE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CAPTURE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
RELATED_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAX"


@pytest.fixture
def library_root(tmp_path):
    """假库根（tmp_path）：绝不指向真实库根。"""
    return tmp_path


def _artifact_to_manifest_entry(record: ArtifactRecord) -> dict[str, Any]:
    """ArtifactRecord → §3.2 manifest.artifacts 元素（七字段一一对应）。"""
    return {
        "kind": record.kind,
        "path": record.path,
        "mime": record.mime,
        "bytes": record.bytes,
        "sha256": record.sha256,
        "model_revision": record.model_revision,
        "prompt_version": record.prompt_version,
    }


@pytest.fixture
def to_manifest_entry():
    """暴露 record → manifest artifact 元素的转换（writer 测试组装 manifest 用）。"""
    return _artifact_to_manifest_entry


@pytest.fixture
def build_manifest():
    """构造 §3.2 结构的合法 manifest；artifacts 传 ArtifactRecord 序列。"""

    def _build(artifacts: Sequence[ArtifactRecord] = (), **overrides: Any) -> dict[str, Any]:
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "resource_id": RESOURCE_ID,
            "capture_id": CAPTURE_ID,
            "submitted_url": "https://www.bilibili.com/video/BV1xx411c7mD",
            "resolved_page_url": "https://www.bilibili.com/video/BV1xx411c7mD?p=2",
            "canonical_identity": {
                "platform": "bilibili",
                "native_id": "BV1xx411c7mD",
                "part_id": "p2",
            },
            "content_type": "video",
            "access_state": "public",
            "captured_at": "2026-10-04T12:34:56+08:00",
            "published_at": None,
            "provenance": {
                "adapter": "bilibili",
                "adapter_revision": "yt-dlp 2026.09.01",
                "method": "platform_subtitle",
            },
            "coverage": {
                "mode": "platform_subtitle",
                "complete": False,
                "missing": ["subtitle_tail"],
            },
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [_artifact_to_manifest_entry(r) for r in artifacts],
            "relations": [{"type": "part_of", "target": RELATED_ID}],
        }
        manifest.update(overrides)
        return manifest

    return _build
