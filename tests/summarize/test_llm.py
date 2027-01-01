"""OmlxLlmProvider 单元测试：探测式选模 / key 脱敏 / 5 类错误映射 / 白名单闸门。

全离线（httpx.MockTransport）；零真实 oMLX。凡调用 complete 的用例都带
假 key 文件（provider 语义：无 key = key_missing，进不了请求阶段）。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from smlib import (
    ALLOWLIST,
    ASR_ENDPOINT,
    CHAT_ENDPOINT,
    MODELS_URL,
    TEST_KEY,
    make_policy,
)

from siftark.summarize.llm import (
    LLM_ERROR_CATEGORIES,
    LlmCaps,
    LlmError,
    OmlxLlmProvider,
)


def chat_json(content: str, model: str = "qwen3-llm") -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "model": model,
    }


def ok_transport(
    *,
    models_ids: list[str] | None = None,
    chat_content: str = "摘要内容",
    chat_check: Callable[[dict], None] | None = None,
) -> httpx.MockTransport:
    """models + chat 都成功的默认 transport（默认含一个 ASR 模型供探测排除）。"""
    ids = models_ids if models_ids is not None else ["whisper-asr", "qwen3-llm"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": i} for i in ids]})
        if request.url.path == "/v1/chat/completions":
            assert request.headers.get("authorization") == f"Bearer {TEST_KEY}"
            if chat_check is not None:
                chat_check(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=chat_json(chat_content))
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def make_provider(
    transport: httpx.BaseTransport,
    *,
    key_file: Path | None = None,
    model_id: str | None = None,
) -> OmlxLlmProvider:
    """带真 key 文件的 provider（complete 语义要求 key 可读才发请求）。"""
    policy = make_policy(key_ref=str(key_file)) if key_file is not None else make_policy()
    return OmlxLlmProvider(
        policy,
        transport=transport,
        secrets_dir=str(key_file.parent) if key_file is not None else None,
        model_id=model_id,
    )


class TestConstructionGate:
    def test_endpoint_derived_from_asr_endpoint(self) -> None:
        provider = OmlxLlmProvider(make_policy(), transport=ok_transport())
        assert provider.endpoint == CHAT_ENDPOINT
        assert provider._models_url == MODELS_URL  # noqa: SLF001 — 白盒断言推导

    def test_non_allowlisted_endpoint_refused_without_http(self) -> None:
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200)

        transport = httpx.MockTransport(handler)
        # 端点 host:port 不在白名单 → 构造即拒（fail-closed），零出站请求
        with pytest.raises(LlmError) as excinfo:
            OmlxLlmProvider(
                make_policy(endpoint="http://127.0.0.1:9999/v1/audio/transcriptions"),
                transport=transport,
            )
        assert excinfo.value.category == "endpoint_forbidden"
        assert sent == []

    def test_public_origin_refused_even_if_allowlisted(self) -> None:
        """M2：公网 origin 即便进了白名单也构造拒——回环断言先于白名单闸门
        （「本地」从推导升级为校验，不是 policy 巧合）。"""
        with pytest.raises(LlmError) as excinfo:
            OmlxLlmProvider(
                make_policy(
                    endpoint="https://api.example.com/v1/audio/transcriptions",
                    allowlist=("https://api.example.com",),
                ),
                transport=ok_transport(),
            )
        assert excinfo.value.category == "endpoint_forbidden"
        assert excinfo.value.detail == "llm endpoint must be loopback"

    def test_ipv6_loopback_origin_accepted(self) -> None:
        """M2 对照：::1 属回环集，构造放行（推导端点正确）。"""
        provider = OmlxLlmProvider(
            make_policy(
                endpoint="http://[::1]:8000/v1/audio/transcriptions",
                allowlist=("http://[::1]:8000",),
            ),
            transport=ok_transport(),
        )
        assert provider.endpoint == "http://[::1]:8000/v1/chat/completions"

    def test_localhost_name_origin_accepted(self) -> None:
        """M2 对照：localhost 名字形态同样属回环集。"""
        provider = OmlxLlmProvider(
            make_policy(
                endpoint="http://localhost:8000/v1/audio/transcriptions",
                allowlist=("http://localhost:8000",),
            ),
            transport=ok_transport(),
        )
        assert provider.endpoint == "http://localhost:8000/v1/chat/completions"

    def test_allowlist_mismatch_same_host_different_port(self) -> None:
        with pytest.raises(LlmError) as excinfo:
            OmlxLlmProvider(
                make_policy(endpoint="http://127.0.0.1:8001/v1/audio/transcriptions"),
                transport=ok_transport(),
            )
        assert excinfo.value.category == "endpoint_forbidden"

    def test_caps_reports_unresolved_model_as_none(self) -> None:
        caps = OmlxLlmProvider(make_policy(), transport=ok_transport()).caps()
        assert isinstance(caps, LlmCaps)
        assert caps.provider_name == "omlx"
        assert caps.endpoint == CHAT_ENDPOINT
        assert caps.model_id is None  # 未探测 → None，不猜

    def test_fixed_model_id_not_probed(self) -> None:
        provider = OmlxLlmProvider(make_policy(), transport=ok_transport(), model_id="pinned-model")
        assert provider.caps().model_id == "pinned-model"


class TestModelProbe:
    def test_first_complete_probes_models_and_picks_non_asr(self, key_file) -> None:
        seen_models: list[str] = []

        def check(payload: dict) -> None:
            seen_models.append(payload["model"])

        provider = make_provider(ok_transport(chat_check=check), key_file=key_file)
        out = provider.complete("sys", "user", timeout_s=5)
        assert out == "摘要内容"
        assert seen_models == ["qwen3-llm"]  # whisper-asr 被探测式跳过
        assert provider.caps().model_id == "qwen3-llm"  # 解析结果缓存

    def test_probe_runs_once_across_completes(self, key_file) -> None:
        models_calls = {"models": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                models_calls["models"] += 1
                return httpx.Response(200, json={"data": [{"id": "m-asr"}, {"id": "m-llm"}]})
            return httpx.Response(200, json=chat_json("ok"))

        provider = make_provider(httpx.MockTransport(handler), key_file=key_file)
        provider.complete("s", "u", timeout_s=5)
        provider.complete("s", "u2", timeout_s=5)
        assert models_calls["models"] == 1  # 只探测一次（结果缓存于实例）

    def test_all_asr_models_falls_back_to_first(self, key_file) -> None:
        provider = make_provider(ok_transport(models_ids=["a-asr", "b-whisper"]), key_file=key_file)
        provider.complete("s", "u", timeout_s=5)
        assert provider.caps().model_id == "a-asr"

    def test_empty_models_list_fails_sanitized(self, key_file) -> None:
        provider = make_provider(ok_transport(models_ids=[]), key_file=key_file)
        with pytest.raises(LlmError) as excinfo:
            provider.complete("s", "u", timeout_s=5)
        assert excinfo.value.category == "model_unavailable"


class TestKeyHandling:
    def test_key_only_in_header_never_in_exceptions(self, key_file) -> None:
        captured: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "m"}]})
            return httpx.Response(500, json={"oops": TEST_KEY})

        provider = make_provider(httpx.MockTransport(handler), key_file=key_file, model_id="m")
        assert provider.key_available
        with pytest.raises(LlmError) as excinfo:
            provider.complete("s", "u", timeout_s=5)
        # 哨兵 key：只出现在 Authorization 头，绝不进异常文本
        assert excinfo.value.category == "upstream_error"
        assert TEST_KEY not in str(excinfo.value)
        assert TEST_KEY not in repr(excinfo.value)
        auth_headers = [r.headers.get("authorization") for r in captured]
        assert all(h == f"Bearer {TEST_KEY}" for h in auth_headers if h)

    def test_missing_key_file_sanitized(self, tmp_path: Path) -> None:
        provider = OmlxLlmProvider(
            make_policy(key_ref=str(tmp_path / "nonexistent-key")),
            transport=ok_transport(),
            model_id="m",
        )
        assert not provider.key_available
        with pytest.raises(LlmError) as excinfo:
            provider.complete("s", "u", timeout_s=5)
        assert excinfo.value.category == "key_missing"
        assert TEST_KEY not in str(excinfo.value)


class TestErrorMapping:
    """complete 的 5 类脱敏错误映射（任务卡固定）+ 解析宽容度。"""

    def test_key_invalid_401(self, key_file) -> None:
        provider = make_provider(
            httpx.MockTransport(lambda r: httpx.Response(401, json={})), key_file=key_file
        )
        with pytest.raises(LlmError) as e:
            provider.complete("s", "u", timeout_s=5)
        assert e.value.category == "key_invalid"
        assert e.value.status == 401

    def test_key_invalid_403(self, key_file) -> None:
        provider = make_provider(
            httpx.MockTransport(lambda r: httpx.Response(403, json={})), key_file=key_file
        )
        with pytest.raises(LlmError) as e:
            provider.complete("s", "u", timeout_s=5)
        assert e.value.category == "key_invalid"

    def test_model_unavailable_404(self, key_file) -> None:
        provider = make_provider(
            httpx.MockTransport(lambda r: httpx.Response(404, json={})), key_file=key_file
        )
        with pytest.raises(LlmError) as e:
            provider.complete("s", "u", timeout_s=5)
        assert e.value.category == "model_unavailable"

    def test_upstream_error_500(self, key_file) -> None:
        provider = make_provider(
            httpx.MockTransport(lambda r: httpx.Response(500, json={})), key_file=key_file
        )
        with pytest.raises(LlmError) as e:
            provider.complete("s", "u", timeout_s=5)
        assert e.value.category == "upstream_error"

    def test_timeout(self, key_file) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timed out")

        provider = make_provider(httpx.MockTransport(handler), key_file=key_file)
        with pytest.raises(LlmError) as e:
            provider.complete("s", "u", timeout_s=5)
        assert e.value.category == "timeout"

    def test_decode_error_non_json(self, key_file) -> None:
        provider = make_provider(
            httpx.MockTransport(lambda r: httpx.Response(200, text="not-json-at-all")),
            key_file=key_file,
        )
        with pytest.raises(LlmError) as e:
            provider.complete("s", "u", timeout_s=5)
        assert e.value.category == "decode_error"

    def test_decode_error_content_missing(self, key_file) -> None:
        provider = make_provider(
            httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": [{"message": {}}]})),
            key_file=key_file,
        )
        with pytest.raises(LlmError) as e:
            provider.complete("s", "u", timeout_s=5)
        assert e.value.category == "decode_error"

    def test_segmented_content_accepted(self, key_file) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "m"}]})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": [
                                    {"type": "text", "text": "分段一"},
                                    {"type": "text", "text": "分段二"},
                                ]
                            }
                        }
                    ]
                },
            )

        provider = make_provider(httpx.MockTransport(handler), key_file=key_file)
        assert provider.complete("s", "u", timeout_s=5) == "分段一分段二"


class TestCategorySet:
    def test_closed_category_set(self) -> None:
        assert (
            frozenset(
                {
                    "endpoint_forbidden",
                    "key_missing",
                    "key_invalid",
                    "model_unavailable",
                    "timeout",
                    "upstream_error",
                    "decode_error",
                    "model_forbidden",
                    "context_limit",
                    "input_limit",
                }
            )
            == LLM_ERROR_CATEGORIES
        )

    def test_unknown_category_rejected(self) -> None:
        with pytest.raises(ValueError):
            LlmError("not-a-category")

    def test_asr_endpoint_reused_for_origin(self) -> None:
        # oMLX 单服务：chat 端点与 ASR 端点同 host:port，白名单共用
        provider = OmlxLlmProvider(
            make_policy(endpoint=ASR_ENDPOINT, allowlist=ALLOWLIST),
            transport=ok_transport(),
        )
        assert provider.endpoint.startswith("http://127.0.0.1:8000/")
