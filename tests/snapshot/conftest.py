"""tests/snapshot 公共夹具：全部离线——零网络、零真实库根、零真实 Chrome/cwebp。

- subprocess.run / shutil.which 全局 monkeypatch（假 Chrome 产假 PNG、
  假 cwebp 产假 webp 字节；失败模式可按测试注入）；
- NetworkGuard 的 DNS 解析器注入假实现（任何 host → 公网 TEST-NET-3），
  渲染 URL 不触发真实 DNS；
- 库根一律 tmp_path（LibraryConfig 显式传入，绝不依赖默认值）。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from siftark.policy import NetworkGuard, Policy
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.service import LibraryConfig

#: 假 DNS 解析结果：TEST-NET-3（203.0.113.0/24，公网保留段，绝不命中内网清单）
_PUBLIC_ADDR = ["203.0.113.10"]


def public_guard(policy: Policy) -> NetworkGuard:
    """带假 DNS resolver 的 NetworkGuard（离线放行公网域名）。"""
    return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)


class FakeBins:
    """假 Chrome + 假 cwebp：按命令形态产文件，失败模式可注入。

    - 含 ``--screenshot=`` 的命令 → Chrome 渲染（写 png_bytes 到输出路径）；
    - 含 ``-o`` 的命令 → cwebp 编码（写 webp_bytes；带 ``-resize`` 写
      webp_resized_bytes）；
    - chrome_rc / cwebp_rc 非零 → 对应工具退出非零；
    - chrome_timeout=True → Chrome 命令抛 TimeoutExpired；
    - chrome_writes / cwebp_writes=False → 退出 0 但不产文件（no_output 路径）。
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.chrome_rc = 0
        self.chrome_writes = True
        self.chrome_timeout = False
        self.cwebp_rc = 0
        self.cwebp_writes = True
        self.png_bytes = b"PNG-FAKE-BYTES"
        self.webp_bytes = b"WEBP-LOSSLESS-BYTES" * 2  # 40 字节
        self.webp_resized_bytes = b"WEBP-RESIZED"  # 13 字节

    @staticmethod
    def _is_chrome(args: list[str]) -> bool:
        return any(a.startswith("--screenshot=") for a in args)

    def run(self, cmd, **_kwargs):  # noqa: ANN001, ANN202 —— subprocess.run 签名兼容即可
        args = [str(a) for a in cmd]
        self.calls.append(args)
        if self._is_chrome(args):
            if self.chrome_timeout:
                raise subprocess.TimeoutExpired(cmd=args[0], timeout=1)
            if self.chrome_rc == 0 and self.chrome_writes:
                out = next(a.split("=", 1)[1] for a in args if a.startswith("--screenshot="))
                Path(out).write_bytes(self.png_bytes)
            return subprocess.CompletedProcess(args, self.chrome_rc)
        if "-o" in args and self.cwebp_rc == 0 and self.cwebp_writes:
            out = Path(args[args.index("-o") + 1])
            out.write_bytes(self.webp_resized_bytes if "-resize" in args else self.webp_bytes)
        return subprocess.CompletedProcess(args, self.cwebp_rc)

    @property
    def chrome_calls(self) -> list[list[str]]:
        return [c for c in self.calls if self._is_chrome(c)]

    @property
    def cwebp_calls(self) -> list[list[str]]:
        return [c for c in self.calls if not self._is_chrome(c)]


@pytest.fixture
def fake_bins(monkeypatch) -> FakeBins:
    """全局 mock subprocess.run + shutil.which（离线；零真实 Chrome/cwebp）。"""
    fb = FakeBins()
    monkeypatch.setattr(subprocess, "run", fb.run)
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/bin/{name}")
    return fb


@pytest.fixture
def policy() -> Policy:
    """默认政策（§3.4 默认 policy.json：500KB 红线 / 允许降采样 / 长边 1600）。"""
    return Policy.from_dict(DEFAULT_POLICY_DICT)


@pytest.fixture
def guard(policy: Policy) -> NetworkGuard:
    """假 resolver 的网络守卫（测试传假 resolver 版，service 层才用真实 policy）。"""
    return public_guard(policy)


@pytest.fixture
def fake_chrome(tmp_path: Path) -> Path:
    """存在的假 Chrome 可执行文件路径（绕过 chrome_missing 检查）。"""
    p = tmp_path / "fake-chrome"
    p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return p


@pytest.fixture
def cfg(tmp_path: Path) -> LibraryConfig:
    """tmp_path 假库根配置（显式传入，零真实库根）。"""
    return LibraryConfig(library_root=tmp_path / "libroot")
