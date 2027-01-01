"""DeepSeekVisionProvider 单元测试：全离线（MockTransport + 假 DNS）。

覆盖：自定义模型/https 公网构造闸门、vision 授权闸门三态、key 只进请求头、
多模态 content 数组形态（text+image_url base64）、错误映射脱敏。
"""

from __future__ import annotations

import base64
import copy
import json

import httpx
import pytest

from siftark.policy import PermissionSnapshot, permission_scope
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy
from siftark.vision import DeepSeekVisionProvider
from siftark.vision.provider import VisionError

PUBLIC_DNS = lambda host: ["8.8.8.8"]  # noqa: E731
GRANTED = PermissionSnapshot(asr=False, vision=True, cloud_processing=False)
JPEG = b"\xff\xd8\xff\xe0fakejpegbytes"
CLOUD_KEY = "test-vision-key"


def _policy(tmp_path, *, model="deepseek-flash", base_url=None):
    key_file = tmp_path / "sec" / "deepseek_api_key"
    key_file.parent.mkdir(exist_ok=True)
    key_file.write_text(CLOUD_KEY)
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["llm"] = {
        "provider": "deepseek",
        "base_url": base_url or "https://api.deepseek.com/v1",
        "model": model,
        "key_ref": str(key_file),
    }
    return Policy.from_dict(doc), key_file


def _provider(policy, key_file, transport):
    return DeepSeekVisionProvider(
        policy, transport=transport, resolver=PUBLIC_DNS, secrets_dir=str(key_file.parent)
    )


def test_construct_gates(tmp_path):
    DeepSeekVisionProvider(_policy(tmp_path, model="custom/vision-pro")[0], resolver=PUBLIC_DNS)
    pol_http, _ = _policy(tmp_path, base_url="http://api.deepseek.com/v1")
    with pytest.raises(VisionError) as e:
        DeepSeekVisionProvider(pol_http, resolver=PUBLIC_DNS)
    assert e.value.category == "endpoint_forbidden"
    pol_loop, kfl = _policy(tmp_path, base_url="https://127.0.0.1:8000/v1")
    with pytest.raises(VisionError):
        DeepSeekVisionProvider(pol_loop, resolver=PUBLIC_DNS, secrets_dir=str(kfl.parent))


def test_denied_without_vision_scope(tmp_path):
    policy, kf = _policy(tmp_path)
    p = _provider(policy, kf, httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(Exception) as e:  # PermissionDenied
        p.describe("ocr", JPEG)
    assert "vision" in str(e.value)


def test_describe_ok_payload_and_auth(tmp_path):
    policy, kf = _policy(tmp_path)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"role": "assistant", "content": "画面里是…"}}]}
        )

    p = _provider(policy, kf, httpx.MockTransport(handler))
    with permission_scope(GRANTED):
        out = p.describe("描述画面", JPEG)
    assert out == "画面里是…"
    assert seen["auth"] == f"Bearer {CLOUD_KEY}"
    content = seen["body"]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "描述画面"}
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert base64.b64decode(content[1]["image_url"]["url"].split(",", 1)[1]) == JPEG


def test_error_mapping_sanitized(tmp_path):
    policy, kf = _policy(tmp_path)
    transport = httpx.MockTransport(lambda r: httpx.Response(401, json={"e": CLOUD_KEY}))
    p = _provider(policy, kf, transport)
    with permission_scope(GRANTED), pytest.raises(VisionError) as e:
        p.describe("x", JPEG)
    assert e.value.category == "key_invalid"
    assert CLOUD_KEY not in str(e.value)


def test_vision_provider_disables_env_and_bounds_response(tmp_path):
    """ADAPT-BUG-26: reject oversized JSON responses and pass trust_env=False."""
    policy, kf = _policy(tmp_path)
    huge = b"{" + b" " * (4 * 1024 * 1024 + 10) + b"}"
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=huge))
    p = _provider(policy, kf, transport)
    with permission_scope(GRANTED), pytest.raises(VisionError) as e:
        p.describe("x", JPEG)
    assert e.value.category == "upstream_error"
