"""敏感调用点闸门（铁律 1，G1-2）：执行层强制检查，不靠 AI 自觉。

用法：
    with permission_scope(snapshot):
        run_asr(client)          # @require_permission("asr") 包裹的函数

无快照上下文 = 默认拒绝；无权限 = PermissionDenied，且被装饰函数体
一次都不会执行。PermissionDenied 消息脱敏：只含 scope 与类别化 reason，
绝不携带配置值、路径或 URL。
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import ParamSpec, TypeVar

from siftark.policy.engine import KNOWN_SCOPES, PermissionSnapshot

P = ParamSpec("P")
R = TypeVar("R")

_REASON_NO_CONTEXT = "no active permission snapshot (default deny)"
_REASON_NOT_GRANTED = "scope not granted in current permission snapshot"


class PermissionDenied(Exception):
    """敏感操作被政策闸门拒绝。属性：scope（被拒 scope 名）、reason（脱敏说明）。"""

    def __init__(self, scope: str, reason: str) -> None:
        self.scope = scope
        self.reason = reason
        super().__init__(f"permission denied; scope={scope}; reason={reason}")


_current_snapshot: ContextVar[PermissionSnapshot | None] = ContextVar(
    "siftark_policy_snapshot", default=None
)


@contextmanager
def permission_scope(snapshot: PermissionSnapshot) -> Iterator[PermissionSnapshot]:
    """把任务权限快照放进 ContextVar（退出即恢复，天然线程/任务隔离）。"""
    token = _current_snapshot.set(snapshot)
    try:
        yield snapshot
    finally:
        _current_snapshot.reset(token)


def require_permission(scope: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """装饰器：进入被装饰函数前检查当前快照，未授权则根本不执行函数体。"""

    if scope not in KNOWN_SCOPES:
        raise ValueError(f"unknown permission scope: {scope}")

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            snapshot = _current_snapshot.get()
            if snapshot is None:
                raise PermissionDenied(scope, _REASON_NO_CONTEXT)
            if not getattr(snapshot, scope):
                raise PermissionDenied(scope, _REASON_NOT_GRANTED)
            return func(*args, **kwargs)

        return wrapper

    return decorator
