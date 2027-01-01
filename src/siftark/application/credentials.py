"""凭证存取纯函数层（P08）：平台登录规格、cookie 标记检测、原子写、状态口径。

铁律 3 收口：cookie 值只出现在本模块的入参与写入文件——不进日志、不进
SSE/API 载荷（broadcast 只带平台名）、不进异常文案。写入路径必须落在
secrets 根（默认 ~/.secrets，测试经 secrets_root 参数注入 tmp 根，与
policy/secrets.py read_secret 的 secrets_dir 注入口径同构）内，防 policy
配置逃逸。
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from siftark.policy import Policy, default_secrets_dir

__all__ = [
    "PLATFORMS",
    "CredentialSaver",
    "PlatformSpec",
    "broadcast_credential",
    "credential_status",
    "detect",
    "save_credential",
]

#: 平台登录规格类型（T2/T3/T4 冻结接口）：login_url / markers / build_value / note
PlatformSpec = SimpleNamespace

#: saver 回调类型：(platform, cookies) -> 是否写盘成功
CredentialSaver = Callable[[str, list[SimpleCookie]], bool]

#: Platform -> secrets_refs key mapping (extensible by plugins).
_REF_KEYS: dict[str, str] = {}

PLATFORMS: dict[str, PlatformSpec] = {}


def detect(platform: str, cookies: list[SimpleCookie]) -> str | None:
    """命中登录标记 → 返回待写入值；未命中 None。未知平台 KeyError。"""
    return PLATFORMS[platform].build_value(cookies)


def _target_path(
    policy: Policy, platform: str, secrets_root: Path | None = None
) -> Path | None:
    """解析平台凭证目标路径；缺失 / 相对路径 / 越出 secrets 根一律 None。"""
    ref = policy.secrets_refs.get(_REF_KEYS[platform])
    if not ref:
        return None
    path = Path(ref).expanduser()
    if not path.is_absolute():
        return None
    resolved = path.resolve()
    root = (secrets_root if secrets_root is not None else default_secrets_dir()).resolve()
    if not resolved.is_relative_to(root):
        return None  # 与 read_secret 同口径：必须落在 secrets 根内
    return resolved


def save_credential(
    policy: Policy,
    platform: str,
    cookies: list[SimpleCookie],
    secrets_root: Path | None = None,
) -> bool:
    """detect → 路径校验 → tempfile+replace 原子写 0600。失败返回 False（不抛、不落残留）。"""
    value = detect(platform, cookies)
    if value is None:
        return False
    target = _target_path(policy, platform, secrets_root)
    if target is None:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".cred-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(value)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False
    return True


def credential_status(
    policy: Policy, secrets_root: Path | None = None
) -> list[dict[str, Any]]:
    """状态口径：非空白文件 = saved，mtime = updated_at（stat 口径）。

    saved 的"非空白"判断需本地读一次文件做布尔检查（与 read_secret 的
    strip 同口径），读到的值只用于该布尔判断、绝不离开本函数（铁律 3）；
    updated_at 一律取 mtime，不解析内容。
    """
    items = []
    for platform in PLATFORMS:
        path = _target_path(policy, platform, secrets_root)
        saved = False
        updated_at = None
        if path is not None and path.is_file():
            try:
                nonblank = bool(path.read_text(encoding="utf-8").strip())
            except OSError:
                nonblank = False
            if nonblank:
                saved = True
                updated_at = datetime.fromtimestamp(
                    path.stat().st_mtime, tz=UTC
                ).strftime("%Y-%m-%d %H:%M")
        items.append(
            {"platform": platform, "saved": saved, "updated_at": updated_at,
             "note": PLATFORMS[platform].note}
        )
    return items


def broadcast_credential(runner: Any, platform: str) -> None:
    """借 runner 广播 credential 事件（载荷不含 cookie 值——铁律 3）。"""
    runner.submit(
        lambda: None,
        event={"type": "credential", "platform": platform, "saved": True},
    )
