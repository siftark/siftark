"""DeepSeekLlmProvider 单元测试：全离线（httpx.MockTransport + 假 DNS resolver）。

覆盖：https 公网闸门（http/内网拒绝）/ cloud_processing 授权闸门（无快照、
未授权、已授权三态）/ key 只进请求头 / 错误映射（key_invalid/
model_unavailable/upstream_error/timeout/decode_error）/ caps / policy 工厂
（llm 块→deepseek，缺块→omlx，绝不互相兜底）。
"""

from __future__ import annotations

import json

import httpx
import pytest
from smlib import DEEPSEEK_LLM_BLOCK, make_policy

from siftark.policy import PermissionDenied, PermissionSnapshot, permission_scope
from siftark.summarize.llm import (
    DeepSeekLlmProvider,
    LlmError,
    OmlxLlmProvider,
    default_llm_provider,
)

CLOUD_KEY = "test-deepseek-key-MUST-NOT-LEAK"
PUBLIC_DNS = lambda host: ["8.8.8.8"]  # noqa: E731 - 假公网解析
GRANTED = PermissionSnapshot(asr=False, vision=False, cloud_processing=True)
DENIED = PermissionSnapshot(asr=False, vision=False, cloud_processing=False)


def _cloud_policy(tmp_path, *, base_url=None, key_name="deepseek_api_key"):
    key_file = tmp_path / "secrets" / key_name
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(CLOUD_KEY + "\n", encoding="utf-8")
    block = dict(DEEPSEEK_LLM_BLOCK)
    block["key_ref"] = str(key_file)
    if base_url:
        block["base_url"] = base_url
    policy = make_policy(llm=block, cloud_processing=True)
    return policy, key_file


def _provider(policy, key_file, transport):
    """统一构造：secrets_dir 指 tmp 假根（read_secret 根内校验）。"""
    return DeepSeekLlmProvider(
        policy, transport=transport, resolver=PUBLIC_DNS, secrets_dir=str(key_file.parent)
    )


def _ok_transport(seen: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "OK-总结"}}]},
        )

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# 构造期闸门
# ---------------------------------------------------------------------------


def test_construct_forbids_http_scheme(tmp_path):
    policy, key_file = _cloud_policy(tmp_path, base_url="http://api.deepseek.com/v1")
    with pytest.raises(LlmError) as ei:
        DeepSeekLlmProvider(policy, resolver=PUBLIC_DNS)
    assert ei.value.category == "endpoint_forbidden"


def test_construct_forbids_loopback_target(tmp_path):
    """云 LLM 不得指回本机（fetch_external 对回环一律拒，即便 https）。"""
    policy, key_file = _cloud_policy(tmp_path, base_url="https://127.0.0.1:8000/v1")
    with pytest.raises(LlmError) as ei:
        DeepSeekLlmProvider(policy, resolver=PUBLIC_DNS)
    assert ei.value.category == "endpoint_forbidden"


def test_construct_forbids_dns_resolving_to_internal(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    with pytest.raises(LlmError) as ei:
        DeepSeekLlmProvider(policy, resolver=lambda host: ["192.168.1.5"])
    assert ei.value.category == "endpoint_forbidden"


def test_construct_requires_llm_block(tmp_path):
    with pytest.raises(LlmError) as ei:
        DeepSeekLlmProvider(make_policy(), resolver=PUBLIC_DNS)
    assert ei.value.category == "endpoint_forbidden"


# ---------------------------------------------------------------------------
# 授权闸门（Protocol 强制约束：文本出机器 = cloud_processing）
# ---------------------------------------------------------------------------


def test_complete_denied_without_snapshot(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    provider = _provider(policy, key_file, _ok_transport({}))
    with pytest.raises(PermissionDenied):
        provider.complete("s", "u")


def test_complete_denied_when_scope_not_granted(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    provider = _provider(policy, key_file, _ok_transport({}))
    with permission_scope(DENIED), pytest.raises(PermissionDenied):
        provider.complete("s", "u")


def test_complete_ok_when_granted(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    seen: dict = {}
    provider = _provider(policy, key_file, _ok_transport(seen))
    with permission_scope(GRANTED):
        out = provider.complete("系统提示", "用户内容")
    assert out == "OK-总结"
    assert seen["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert seen["auth"] == f"Bearer {CLOUD_KEY}"  # key 只进请求头
    assert seen["body"]["model"] == "deepseek-flash"
    assert seen["body"]["messages"] == [
        {"role": "system", "content": "系统提示"},
        {"role": "user", "content": "用户内容"},
    ]


def test_key_never_in_errors(tmp_path):
    """脱敏哨兵：任何异常文本都不得含 key 值（铁律 3）。"""
    policy, key_file = _cloud_policy(tmp_path)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(401, json={"error": "bad " + CLOUD_KEY})
    )
    provider = _provider(policy, key_file, transport)
    with permission_scope(GRANTED), pytest.raises(LlmError) as ei:
        provider.complete("s", "u")
    assert ei.value.category == "key_invalid"
    assert CLOUD_KEY not in str(ei.value)


# ---------------------------------------------------------------------------
# 错误映射 / caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, "key_invalid"),
        (403, "key_invalid"),
        (404, "model_unavailable"),
        (500, "upstream_error"),
    ],
)
def test_status_mapping(tmp_path, status, category):
    policy, key_file = _cloud_policy(tmp_path)
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json={}))
    provider = _provider(policy, key_file, transport)
    with permission_scope(GRANTED), pytest.raises(LlmError) as ei:
        provider.complete("s", "u")
    assert ei.value.category == category


def test_decode_error_on_garbage(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, content=b"not-json", headers={"content-type": "application/json"}
        )
    )
    provider = _provider(policy, key_file, transport)
    with permission_scope(GRANTED), pytest.raises(LlmError) as ei:
        provider.complete("s", "u")
    assert ei.value.category == "decode_error"


def test_key_missing_when_file_absent(tmp_path):
    secrets_root = tmp_path / "secrets"
    secrets_root.mkdir()
    block = dict(DEEPSEEK_LLM_BLOCK)
    block["key_ref"] = str(secrets_root / "absent-key")
    policy = make_policy(llm=block, cloud_processing=True)
    provider = DeepSeekLlmProvider(
        policy,
        transport=_ok_transport({}),
        resolver=PUBLIC_DNS,
        secrets_dir=str(secrets_root),
    )
    with permission_scope(GRANTED), pytest.raises(LlmError) as ei:
        provider.complete("s", "u")
    assert ei.value.category == "key_missing"


def test_caps_fixed_model(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    provider = DeepSeekLlmProvider(policy, resolver=PUBLIC_DNS)
    caps = provider.caps()
    assert caps.provider_name == "deepseek"
    assert caps.model_id == "deepseek-flash"  # 固定取配置，不探测
    assert caps.endpoint == "https://api.deepseek.com/v1"


# ---------------------------------------------------------------------------
# 默认工厂（policy 驱动；绝不本地↔云端互相兜底）
# ---------------------------------------------------------------------------


def test_factory_picks_deepseek_when_configured(tmp_path):
    policy, _ = _cloud_policy(tmp_path, base_url="https://93.184.216.34/v1")
    assert isinstance(default_llm_provider(policy), DeepSeekLlmProvider)


def test_factory_falls_back_to_omlx_only_when_block_absent():
    assert isinstance(default_llm_provider(make_policy()), OmlxLlmProvider)


# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["deepseek-v4-pro", "my-org/reasoner:2026", "plain"])
def test_explicit_model_id_is_opaque(name):
    policy = make_policy(llm={**DEEPSEEK_LLM_BLOCK, "model": name}, cloud_processing=True)
    assert DeepSeekLlmProvider(policy, resolver=PUBLIC_DNS).model_id == name


@pytest.mark.parametrize("name", ["", "  ", "bad\nname"])
def test_invalid_model_id(name):
    from siftark.policy.chat import valid_model_id

    assert not valid_model_id(name)


def test_agent_complete_response_format_passthrough_and_default_omitted(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    seen: dict = {}
    provider = _provider(policy, key_file, _ok_transport(seen))
    with permission_scope(GRANTED):
        provider.agent_complete([{"role": "user", "content": "hi"}], tools=[])
    assert "response_format" not in seen["body"]

    seen_json: dict = {}
    provider_json = _provider(policy, key_file, _ok_transport(seen_json))
    with permission_scope(GRANTED):
        provider_json.agent_complete(
            [{"role": "user", "content": "hi"}],
            tools=[],
            response_format={"type": "json_object"},
        )
    assert seen_json["body"]["response_format"] == {"type": "json_object"}


def test_agent_complete_rejects_non_dict_response_format_without_http(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    provider = _provider(policy, key_file, httpx.MockTransport(handler))
    with permission_scope(GRANTED), pytest.raises(LlmError) as ei:
        provider.agent_complete(
            [{"role": "user", "content": "hi"}],
            tools=[],
            response_format="json_object",  # type: ignore[arg-type]
        )
    assert ei.value.category == "context_limit"
    assert sent == []


def test_agent_complete_temperature_validation_and_wire_rules(tmp_path):
    policy, key_file = _cloud_policy(tmp_path)
    seen_default: dict = {}
    provider = _provider(policy, key_file, _ok_transport(seen_default))
    with permission_scope(GRANTED):
        provider.agent_complete([{"role": "user", "content": "hi"}], tools=[])
    assert "temperature" not in seen_default["body"]

    seen_zero: dict = {}
    provider_zero = _provider(policy, key_file, _ok_transport(seen_zero))
    with permission_scope(GRANTED):
        provider_zero.agent_complete([{"role": "user", "content": "hi"}], tools=[], temperature=0)
    assert seen_zero["body"]["temperature"] == 0

    seen_think: dict = {}
    provider_think = _provider(policy, key_file, _ok_transport(seen_think))
    with permission_scope(GRANTED):
        provider_think.agent_complete(
            [{"role": "user", "content": "hi"}],
            tools=[],
            thinking_mode=True,
            temperature=0,
        )
    assert "temperature" not in seen_think["body"]

    seen_reasoning: dict = {}
    provider_reasoning = _provider(policy, key_file, _ok_transport(seen_reasoning))
    provider_reasoning.wire = "reasoning"
    with permission_scope(GRANTED):
        provider_reasoning.agent_complete(
            [{"role": "user", "content": "hi"}],
            tools=[],
            temperature=0,
        )
    assert "temperature" not in seen_reasoning["body"]

    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    bad_provider = _provider(policy, key_file, httpx.MockTransport(handler))
    for bad in (True, -1, 3, float("nan")):
        with permission_scope(GRANTED), pytest.raises(LlmError) as ei:
            bad_provider.agent_complete(
                [{"role": "user", "content": "hi"}],
                tools=[],
                temperature=bad,  # type: ignore[arg-type]
            )
        assert ei.value.category == "context_limit"
    assert sent == []
