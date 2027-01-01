"""默认政策内容（§3.4 原文）与原子写出。"""

from __future__ import annotations

import json

import jsonschema

from siftark.policy.default import DEFAULT_POLICY_DICT, write_default_policy
from siftark.policy.engine import load_policy
from siftark.policy.schema import POLICY_SCHEMA, POLICY_SCHEMA_VERSION


def test_default_dict_validates_against_schema():
    jsonschema.validate(DEFAULT_POLICY_DICT, POLICY_SCHEMA)
    assert DEFAULT_POLICY_DICT["schema_version"] == POLICY_SCHEMA_VERSION == 1


def test_default_dict_matches_plan_section_3_4():
    assert DEFAULT_POLICY_DICT["privacy_mode"] == "cloud_assisted"
    assert DEFAULT_POLICY_DICT["permissions_default"] == {
        "asr": False,
        "vision": False,
        "cloud_processing": False,
    }
    assert DEFAULT_POLICY_DICT["media_retention"] == {"keep_audio": False, "keep_video": False}
    assert DEFAULT_POLICY_DICT["snapshot"] == {
        "max_lossless_bytes": 512000,
        "allow_downscale": True,
        "long_edge_px": 1600,
    }
    assert DEFAULT_POLICY_DICT["retry"] == {"max_attempts": 3, "backoff_seconds": [5, 30, 120]}
    assert DEFAULT_POLICY_DICT["network"] == {
        "forbid_internal_targets": True,
        "local_service_allowlist": ["http://127.0.0.1:8000"],
    }
    assert DEFAULT_POLICY_DICT["asr"] == {
        "endpoint": "http://127.0.0.1:8000/v1/audio/transcriptions",
        "key_ref": "~/Library/Application Support/Siftark/secrets/omlx_api_key",
    }
    assert DEFAULT_POLICY_DICT["secrets_refs"] == {}


def test_write_then_load_roundtrip(tmp_path):
    path = write_default_policy(tmp_path / "policy.json")
    assert path.exists()
    policy = load_policy(path)
    assert policy.privacy_mode == "cloud_assisted"
    assert policy.retry.max_attempts == 3
    assert policy.permissions_default.asr is False


def test_written_json_equals_default_dict(tmp_path):
    path = write_default_policy(tmp_path / "policy.json")
    assert json.loads(path.read_text(encoding="utf-8")) == DEFAULT_POLICY_DICT


def test_write_creates_parent_dirs_and_leaves_no_temp_files(tmp_path):
    target = tmp_path / "nested" / "dir" / "policy.json"
    write_default_policy(target)
    write_default_policy(target)  # 覆盖写也走原子替换
    assert target.exists()
    assert [p.name for p in target.parent.iterdir()] == ["policy.json"]
