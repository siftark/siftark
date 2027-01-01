"""R03-T21：bundle.schema.json 加载与 validate_bundle 错误清单形态。

（文件名带 bundle 前缀：与 tests/catalog/test_schema.py 避免无 __init__
目录下的同名模块冲突。）
"""

from __future__ import annotations

from siftark.export import validate_bundle
from siftark.export.schema import BUNDLE_SCHEMA_VERSION, load_bundle_schema


def _valid_bundle() -> dict:
    """最小合法 bundle（schema 全必填字段的合法取值）。"""
    return {
        "schema_version": 1,
        "generated_at": "2026-10-06T12:00:00.000Z",
        "scope": {
            "kind": "resources",
            "resource_ids": ["res-1"],
            "count": 1,
            "description": "共 1 个资源（资源 1 个）",
        },
        "items": [
            {
                "resource_id": "res-1",
                "capture_id": "cap-1",
                "title": "标题",
                "submitted_url": "https://example.com/a",
                "captured_at": "2026-10-01T00:00:00Z",
                "notes": [],
                "tags": [],
                "citations": [],
                "attachments": [
                    {
                        "artifact_id": "art-1",
                        "capture_id": "cap-1",
                        "kind": "audio",
                        "path": "captures/cap-1/audio.m4a",
                        "mime": "audio/mp4",
                        "bytes": 10,
                        "sha256": "a" * 64,
                        "description": "音频轨",
                        "copied_file": None,
                    }
                ],
                "quality": None,
                "missing": [],
            }
        ],
        "missing_report": [],
    }


class TestSchemaLoad:
    def test_schema_file_is_draft_2020_12_v1(self):
        schema = load_bundle_schema()
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        props = schema["properties"]["schema_version"]
        assert props == {"type": "integer", "const": 1}
        assert BUNDLE_SCHEMA_VERSION == 1

    def test_scope_kind_enum_locked(self):
        scope_props = load_bundle_schema()["properties"]["scope"]["properties"]["kind"]
        assert set(scope_props["enum"]) == {"resources", "captures", "topic"}


class TestValidateBundle:
    def test_valid_minimal_bundle(self):
        assert validate_bundle(_valid_bundle()) == []

    def test_optional_fields_omittable(self):
        obj = _valid_bundle()
        del obj["items"][0]["capture_id"]
        assert validate_bundle(obj) == []

    def test_wrong_version_const(self):
        obj = _valid_bundle()
        obj["schema_version"] = 2
        errors = validate_bundle(obj)
        assert any("$.schema_version" in e and "const" in e for e in errors)

    def test_missing_required_lists_keys(self):
        errors = validate_bundle({})
        assert "$ (required: schema_version)" in errors
        assert "$ (required: missing_report)" in errors

    def test_unknown_field_rejected(self):
        obj = _valid_bundle()
        obj["items"][0]["session_cookie"] = "x"
        errors = validate_bundle(obj)
        assert any("additionalProperties" in e for e in errors)

    def test_scope_kind_requires_matching_ids(self):
        obj = _valid_bundle()
        obj["scope"] = {"kind": "captures", "count": 0, "description": "d"}
        errors = validate_bundle(obj)
        assert any("$.scope" in e and "required" in e for e in errors)

    def test_not_object(self):
        assert validate_bundle([1, 2]) and validate_bundle("x")

    def test_citation_shape(self):
        obj = _valid_bundle()
        obj["items"][0]["citations"] = [
            {"doc_id": "d1", "quote": "逐字", "section": ["第一章"], "timecode": "[[00:07]]"}
        ]
        assert validate_bundle(obj) == []
        obj["items"][0]["citations"][0]["timecode"] = 7
        assert validate_bundle(obj)
