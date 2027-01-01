"""R12 local_decision_model（本地决策模型）政策开关测试。

测试目标：
- 缺省不写块 = None（policy 顶层 local_decision_model 缺键时不引入）
- 显式 enabled=False 关闭
- 配置非法（base_url 非公网之外的回环）→ 加载期拒绝
- 写入 + 加载后字段与 schema 校验语义一致（fail-closed）
"""

from __future__ import annotations

import copy

import pytest

from siftark.policy import (
    PolicyLoadError,
    load_policy,
)
from siftark.policy.default import DEFAULT_POLICY_DICT


def _doc_with(block: dict | None) -> dict:
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    if block is None:
        doc.pop("local_decision_model", None)
    else:
        doc["local_decision_model"] = block
    return doc


def test_default_policy_has_no_local_decision_model_block():
    """DEFAULT_POLICY_DICT 不含 local_decision_model 块（向后兼容约束）。"""
    assert "local_decision_model" not in DEFAULT_POLICY_DICT


def test_policy_without_block_defaults_to_none(tmp_path):
    """缺块 = None，不自动启用。"""
    p = tmp_path / "policy.json"
    p.write_text(
        __import__("json").dumps(DEFAULT_POLICY_DICT, ensure_ascii=False) + "\n", "utf-8"
    )
    policy = load_policy(p)
    assert policy.local_decision_model is None


def test_policy_with_enabled_true_loads(tmp_path):
    """显式开 enabled=True + 合法回环地址 → 正常加载。"""
    doc = _doc_with(
        {
            "enabled": True,
            "base_url": "http://127.0.0.1:8765",
            "model_release": "jev-style-0.8b-decision-v3",
            "timeout_ms": 3000,
            "confidence_threshold": 0.7,
        }
    )
    p = tmp_path / "policy.json"
    p.write_text(__import__("json").dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    policy = load_policy(p)
    assert policy.local_decision_model is not None
    assert policy.local_decision_model.enabled is True
    assert policy.local_decision_model.base_url == "http://127.0.0.1:8765"
    assert policy.local_decision_model.model_release == "jev-style-0.8b-decision-v3"
    assert policy.local_decision_model.timeout_ms == 3000
    assert policy.local_decision_model.confidence_threshold == 0.7


def test_policy_with_enabled_false_loads(tmp_path):
    """显式 enabled=False 也正常加载（fail-closed 不阻碍路径）。"""
    doc = _doc_with({"enabled": False})
    p = tmp_path / "policy.json"
    p.write_text(__import__("json").dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    policy = load_policy(p)
    assert policy.local_decision_model is not None
    assert policy.local_decision_model.enabled is False


def test_policy_rejects_non_loopback_base_url(tmp_path):
    """公网地址 → PolicyLoadError（fail-closed：不允许把模型推理放到公网）。"""
    doc = _doc_with({"enabled": True, "base_url": "https://api.example.com:8765"})
    p = tmp_path / "policy.json"
    p.write_text(__import__("json").dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)


def test_policy_rejects_unknown_keys(tmp_path):
    """未知键 → PolicyLoadError（额外 key fail-closed）。"""
    doc = _doc_with({"enabled": True, "future_field": 1})
    p = tmp_path / "policy.json"
    p.write_text(__import__("json").dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)


def test_policy_rejects_missing_enabled(tmp_path):
    """缺 enabled 必填键 → PolicyLoadError。"""
    doc = _doc_with({"base_url": "http://127.0.0.1:8765"})
    p = tmp_path / "policy.json"
    p.write_text(__import__("json").dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)


def test_policy_rejects_bad_timeout_range(tmp_path):
    """timeout_ms 超出 [200, 10000] → PolicyLoadError。"""
    doc = _doc_with({"enabled": True, "timeout_ms": 10})
    p = tmp_path / "policy.json"
    p.write_text(__import__("json").dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)


def test_policy_rejects_non_bool_enabled(tmp_path):
    """enabled 不是 bool → PolicyLoadError。"""
    doc = _doc_with({"enabled": "yes"})
    p = tmp_path / "policy.json"
    p.write_text(__import__("json").dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)


@pytest.mark.parametrize(
    "spoof_url",
    [
        "http://127.0.0.1@evil.example:8765",
        "http://127.0.0.1.evil.example:8765",
        "http://127.0.0.1.nip.io:8765",
        "http://localhost@evil.example:8765",
        "http://localhost.evil.example:8765",
        "http://[::1]@evil.example:8765",
        "http://[::1].evil.example:8765",
        "http://127.0.0.1:8765@169.254.169.254",
        "http://127.0.0.1:8765?x=1",
        "https://127.0.0.1:8765",
    ],
)
def test_policy_rejects_spoofed_loopback_base_urls(tmp_path, spoof_url):
    doc = _doc_with({"enabled": True, "base_url": spoof_url})
    p = tmp_path / "policy.json"
    p.write_text(__import__("json").dumps(doc, ensure_ascii=False) + "\n", "utf-8")
    with pytest.raises(PolicyLoadError):
        load_policy(p)
