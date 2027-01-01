"""tests/asr 共用常量与构造器（模块名唯一，避免 conftest 名字冲突）。

全离线：RecordingTransport = httpx.MockTransport + 出站计数留档。
"""

from __future__ import annotations

import copy
from collections.abc import Callable

import httpx

from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy

#: 测试 key 值：断言它「只出现在请求头」、绝不进异常/返回/打印的哨兵
TEST_KEY = "test-omlx-key-MUST-NOT-LEAK"

ENDPOINT = "http://127.0.0.1:8000/v1/audio/transcriptions"
MODELS_URL = "http://127.0.0.1:8000/v1/models"
ALLOWLIST = ("http://127.0.0.1:8000",)


class RecordingTransport(httpx.MockTransport):
    """MockTransport + 出站请求计数与留档（gate 断言「0 次调用」用）。"""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.sent: list[httpx.Request] = []
        outer = self

        def counted(request: httpx.Request) -> httpx.Response:
            outer.sent.append(request)
            return handler(request)

        super().__init__(counted)

    @property
    def call_count(self) -> int:
        return len(self.sent)


def make_policy(
    *,
    endpoint: str = ENDPOINT,
    allowlist: tuple[str, ...] = ALLOWLIST,
    key_ref: str | None = None,
) -> Policy:
    """离线假 Policy（默认 policy 深拷贝改写；key_ref 缺省指真实不存在的路径）。"""
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["asr"]["endpoint"] = endpoint
    doc["network"]["local_service_allowlist"] = list(allowlist)
    if key_ref is not None:
        doc["asr"]["key_ref"] = key_ref
    return Policy.from_dict(doc)


def transcription_json(payload: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)
