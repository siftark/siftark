"""load_policy fail-closed 四连 + 权限快照合并语义（§3.4 / P1-T2）。"""

from __future__ import annotations

import copy
import dataclasses

import pytest

from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import (
    PermissionsDefault,
    PermissionSnapshot,
    Policy,
    PolicyEngine,
    PolicyLoadError,
    load_policy,
)
from siftark.policy.schema import POLICY_SCHEMA_VERSION


def _engine(
    asr: bool = False, vision: bool = False, cloud_processing: bool = False
) -> PolicyEngine:
    policy = dataclasses.replace(
        Policy.from_dict(DEFAULT_POLICY_DICT),
        permissions_default=PermissionsDefault(
            asr=asr, vision=vision, cloud_processing=cloud_processing
        ),
    )
    return PolicyEngine(policy)


# ---------- load_policy：合法路径 ----------


def test_load_valid_default_policy(write_policy):
    policy = load_policy(write_policy())
    assert policy.schema_version == POLICY_SCHEMA_VERSION == 1
    assert policy.privacy_mode == "cloud_assisted"
    defaults = policy.permissions_default
    assert (defaults.asr, defaults.vision, defaults.cloud_processing) == (False, False, False)
    assert (policy.media_retention.keep_audio, policy.media_retention.keep_video) == (
        False,
        False,
    )
    assert policy.snapshot.max_lossless_bytes == 512000
    assert policy.snapshot.allow_downscale is True
    assert policy.snapshot.long_edge_px == 1600
    assert policy.retry.max_attempts == 3
    assert policy.retry.backoff_seconds == [5, 30, 120]
    assert policy.network.forbid_internal_targets is True
    assert policy.network.local_service_allowlist == ["http://127.0.0.1:8000"]
    assert policy.asr.endpoint == "http://127.0.0.1:8000/v1/audio/transcriptions"
    assert policy.asr.key_ref == "~/Library/Application Support/Siftark/secrets/omlx_api_key"
    assert policy.secrets_refs == {}


# ---------- load_policy：fail-closed 四连 ----------


def test_load_missing_file(tmp_path):
    with pytest.raises(PolicyLoadError):
        load_policy(tmp_path / "absent.json")


def test_load_corrupt_json(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text("{ not json", encoding="utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)


def test_load_empty_file(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text("", encoding="utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)


def test_load_non_object_json(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)


_SCHEMA_VIOLATIONS = [
    pytest.param(lambda d: d.pop("retry"), id="missing_top_level_key"),
    pytest.param(lambda d: d.update(privacy_mode="hybrid"), id="bad_privacy_mode_enum"),
    pytest.param(
        lambda d: d["permissions_default"].update(asr="false"), id="asr_default_not_bool"
    ),
    pytest.param(
        lambda d: d["network"].update(forbid_internal_targets="yes"),
        id="forbid_flag_not_bool",
    ),
    pytest.param(
        lambda d: d["snapshot"].update(max_lossless_bytes="big"),
        id="max_lossless_bytes_not_int",
    ),
    pytest.param(lambda d: d.update(extra_field=1), id="unknown_top_level_key"),
    pytest.param(lambda d: d["media_retention"].pop("keep_video"), id="missing_nested_required"),
    pytest.param(
        lambda d: d["network"].update(local_service_allowlist="127.0.0.1"),
        id="allowlist_not_list",
    ),
]


@pytest.mark.parametrize("mutate", _SCHEMA_VIOLATIONS)
def test_load_schema_violation(write_policy, mutate):
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    mutate(doc)
    with pytest.raises(PolicyLoadError):
        load_policy(write_policy(doc))


def test_load_unknown_schema_version(write_policy):
    doc = {**DEFAULT_POLICY_DICT, "schema_version": 99}
    with pytest.raises(PolicyLoadError, match="schema_version"):
        load_policy(write_policy(doc))


def test_load_schema_version_as_string(write_policy):
    doc = {**DEFAULT_POLICY_DICT, "schema_version": "1"}
    with pytest.raises(PolicyLoadError):
        load_policy(write_policy(doc))


# ---------- 权限快照合并 ----------


def test_effective_permissions_default_all_false():
    snap = _engine().effective_permissions(None)
    assert snap == PermissionSnapshot(asr=False, vision=False, cloud_processing=False)


def test_engine_from_loaded_default_policy(write_policy):
    engine = PolicyEngine(load_policy(write_policy()))
    assert engine.effective_permissions(None) == PermissionSnapshot(False, False, False)


def test_empty_approvals_stay_all_false():
    assert _engine().effective_permissions({}) == PermissionSnapshot(False, False, False)


def test_approve_asr_only_does_not_grant_others():
    snap = _engine().effective_permissions({"asr": True})
    assert snap.asr is True
    assert snap.vision is False
    assert snap.cloud_processing is False


def test_approval_false_does_not_grant():
    snap = _engine().effective_permissions({"asr": False})
    assert snap.asr is False


def test_unknown_scope_raises():
    with pytest.raises(ValueError, match="unknown permission scope"):
        _engine().effective_permissions({"deepleep": True})


def test_unknown_scope_with_false_value_also_raises():
    with pytest.raises(ValueError):
        _engine().effective_permissions({"asr": True, "nope": False})


def test_permissions_default_true_is_honored():
    """§3.4：快照 = permissions_default + 用户批准，合并产出。"""
    snap = _engine(asr=True).effective_permissions(None)
    assert snap.asr is True
    assert snap.vision is False


def test_approval_adds_on_top_of_defaults_without_cross_grant():
    snap = _engine(asr=True).effective_permissions({"vision": True})
    assert snap == PermissionSnapshot(True, True, False)


# ---------- 快照序列化 ----------


def test_snapshot_json_roundtrip():
    snap = PermissionSnapshot(True, False, True)
    as_json = snap.to_json()
    assert as_json == {"asr": True, "vision": False, "cloud_processing": True}
    assert PermissionSnapshot.from_json(as_json) == snap


def test_snapshot_from_json_rejects_unknown_keys():
    data = {"asr": True, "vision": False, "cloud_processing": False, "extra": True}
    with pytest.raises(ValueError):
        PermissionSnapshot.from_json(data)


def test_snapshot_from_json_rejects_missing_keys():
    with pytest.raises(ValueError):
        PermissionSnapshot.from_json({"asr": True})


def test_snapshot_from_json_rejects_non_bool_values():
    data = {"asr": 1, "vision": False, "cloud_processing": False}
    with pytest.raises(ValueError):
        PermissionSnapshot.from_json(data)


def test_snapshot_is_frozen():
    snap = PermissionSnapshot(False, False, False)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.asr = True
