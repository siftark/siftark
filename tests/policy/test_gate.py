"""敏感调用点闸门：无权限/无上下文时被装饰函数体一次都不执行（G1-2 直接对应）。"""

from __future__ import annotations

import pytest

from siftark.policy.engine import PermissionSnapshot
from siftark.policy.gate import PermissionDenied, permission_scope, require_permission


class FakeAsrClient:
    """ASR 客户端 mock：只数调用次数。"""

    def __init__(self) -> None:
        self.calls = 0

    def transcribe(self) -> str:
        self.calls += 1
        return "转写结果"


@require_permission("asr")
def run_asr(client: FakeAsrClient) -> str:
    return client.transcribe()


@require_permission("vision")
def run_vision(client: FakeAsrClient) -> int:
    client.calls += 1
    return client.calls


def test_no_context_is_default_deny_and_zero_calls():
    client = FakeAsrClient()
    with pytest.raises(PermissionDenied):
        run_asr(client)
    assert client.calls == 0


def test_no_permission_zero_calls():
    client = FakeAsrClient()
    denied = PermissionSnapshot(asr=False, vision=False, cloud_processing=False)
    with permission_scope(denied), pytest.raises(PermissionDenied):
        run_asr(client)
    assert client.calls == 0


def test_granted_calls_exactly_once():
    client = FakeAsrClient()
    with permission_scope(PermissionSnapshot(True, False, False)):
        assert run_asr(client) == "转写结果"
    assert client.calls == 1


def test_scope_isolation_asr_approval_does_not_grant_vision():
    client = FakeAsrClient()
    with (
        permission_scope(PermissionSnapshot(True, False, False)),
        pytest.raises(PermissionDenied) as excinfo,
    ):
        run_vision(client)
    assert excinfo.value.scope == "vision"
    assert client.calls == 0


def test_context_exit_restores_default_deny():
    client = FakeAsrClient()
    with permission_scope(PermissionSnapshot(True, False, False)):
        run_asr(client)
    with pytest.raises(PermissionDenied):
        run_asr(client)
    assert client.calls == 1


def test_denied_exception_attributes_and_sanitized_message():
    with pytest.raises(PermissionDenied) as excinfo:
        run_asr(FakeAsrClient())
    err = excinfo.value
    assert err.scope == "asr"
    assert err.reason  # 非空脱敏 reason
    msg = str(err)
    assert "asr" in msg
    for leak in ("/", "~", "http", "127."):
        assert leak not in msg


def test_unknown_scope_rejected_at_decoration_time():
    with pytest.raises(ValueError, match="unknown permission scope"):

        @require_permission("deepleep")
        def _broken() -> None: ...


def test_permission_scope_yields_the_snapshot():
    snap = PermissionSnapshot(False, True, False)
    with permission_scope(snap) as bound:
        assert bound is snap
