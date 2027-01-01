"""cwebp 无损编码与政策红线执行（任务卡 P1-T10）。

web-clips 现行规则（README「快照截图规则」）：``cwebp -lossless`` 无损
压缩；**纯无损压缩后 > max_lossless_bytes（默认 512000 = 500KB）才允许
等比缩放**（长边 long_edge_px，默认 1600px），条目注明「已降采样」。
阈值全部从 policy.json 的 snapshot 节读（SnapshotConfig），不硬编码。

不引入 Pillow：降采样由 cwebp 自带的 ``-resize 0 <long_edge_px>`` 完成
（0 = 按比例保持宽高比）。降采样二次编码的输入是已产出的无损 webp
（cwebp 支持 webp 输入），不要求 png 仍在。

政策红线语义（宁如实不冒充）：

- 未超限 → 原样保留，downsampled=False；
- 超限且 allow_downscale=True → 二次编码 ``-resize 0 N`` 后原子替换；
  **降采样后仍超限 → 保留降采样版 + downsampled=True**（不再无限缩，
  由上层按 SnapshotOutcome.downsampled 如实提示）；
- 超限且 allow_downscale=False → 原样保留 + downsampled=False（政策
  禁止就不动，由上层提示）。

失败纪律（铁律 6）：cwebp 缺失 / 非零退出 / 超时 / 无输出 →
``SnapshotError("encode_failed")``；二次编码失败时**不替换**原无损版。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from siftark.policy.engine import SnapshotConfig
from siftark.snapshot.render import SnapshotError

__all__ = [
    "DEFAULT_WEBP_METHOD",
    "DEFAULT_WEBP_QUALITY",
    "ENCODE_TIMEOUT_S",
    "SnapshotOutcome",
    "enforce_policy",
    "to_lossless_webp",
    "to_webp",
]

#: 单次 cwebp 编码的子进程超时秒数（截图单图编码远低于此值）
ENCODE_TIMEOUT_S = 120

#: 默认有损编码参数（快速多线程 WebP：-q 85 -m 2 -mt）
DEFAULT_WEBP_QUALITY = 85
DEFAULT_WEBP_METHOD = 2


@dataclass(frozen=True, slots=True)
class SnapshotOutcome:
    """政策红线执行后的最终产物状态。

    - ``final_path``：最终 webp 路径（与入参同路径；降采样是原地原子替换）；
    - ``bytes``：最终字节数；
    - ``downsampled``：是否经过降采样（供条目注明「已降采样」）。
    """

    final_path: Path
    bytes: int
    downsampled: bool


def _run_cwebp(
    src: Path,
    dst: Path,
    *,
    cwebp_bin: str,
    lossless: bool = False,
    quality: int = DEFAULT_WEBP_QUALITY,
    method: int = DEFAULT_WEBP_METHOD,
    extra_args: tuple[str, ...] = (),
) -> None:
    """跑一次 cwebp 编码（默认 ``-q 85 -m 2 -mt``；``lossless=True`` 用 ``-lossless``）。

    一切失败（缺二进制/非零退出/超时/无输出）一律 SnapshotError("encode_failed")
    （脱敏，不回显 stderr）。
    """
    if shutil.which(cwebp_bin) is None:
        raise SnapshotError("encode_failed")
    mode_args = (
        ("-lossless",)
        if lossless
        else ("-q", str(quality), "-m", str(method), "-mt")
    )
    cmd = [cwebp_bin, *mode_args, "-quiet", *extra_args, str(src), "-o", str(dst)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=ENCODE_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SnapshotError("encode_failed") from exc
    if proc.returncode != 0 or not dst.is_file():
        raise SnapshotError("encode_failed")


def to_webp(
    png: str | Path,
    webp: str | Path,
    *,
    lossless: bool = False,
    quality: int = DEFAULT_WEBP_QUALITY,
    method: int = DEFAULT_WEBP_METHOD,
    cwebp_bin: str = "cwebp",
) -> int:
    """PNG → WebP（默认 ``cwebp -q 85 -m 2 -mt -quiet``；支持 ``lossless=True``）。

    :raises SnapshotError: encode_failed（cwebp 缺失 / 非零退出 / 超时 / 无输出）
    """
    src, dst = Path(png), Path(webp)
    _run_cwebp(src, dst, cwebp_bin=cwebp_bin, lossless=lossless, quality=quality, method=method)
    return dst.stat().st_size


def to_lossless_webp(png: str | Path, webp: str | Path, *, cwebp_bin: str = "cwebp") -> int:
    """PNG → 无损 webp（``cwebp -lossless -quiet``），返回 webp 字节数。

    :raises SnapshotError: encode_failed（cwebp 缺失 / 非零退出 / 超时 / 无输出）
    """
    return to_webp(png, webp, lossless=True, cwebp_bin=cwebp_bin)


def enforce_policy(
    webp: str | Path,
    policy_snapshot: SnapshotConfig,
    *,
    lossless: bool = False,
    quality: int = DEFAULT_WEBP_QUALITY,
    method: int = DEFAULT_WEBP_METHOD,
    cwebp_bin: str = "cwebp",
) -> SnapshotOutcome:
    """按 policy 的 snapshot 节执行体积红线，返回最终产物状态。

    见模块 docstring 的三分支语义；降采样输出写同目录 ``.tmp-`` 临时名后
    ``os.replace`` 原地替换，二次编码失败则保留原版（不产生半成品）。
    默认使用 ``-q 85 -m 2 -mt``；显式传 ``lossless=True`` 时保持无损编码。
    """
    target = Path(webp)
    size = target.stat().st_size
    if size <= policy_snapshot.max_lossless_bytes:
        return SnapshotOutcome(final_path=target, bytes=size, downsampled=False)
    if not policy_snapshot.allow_downscale:
        return SnapshotOutcome(final_path=target, bytes=size, downsampled=False)

    resized = target.parent / f".tmp-{target.name}-ds.webp"
    try:
        _run_cwebp(
            target,
            resized,
            cwebp_bin=cwebp_bin,
            lossless=lossless,
            quality=quality,
            method=method,
            extra_args=("-resize", "0", str(policy_snapshot.long_edge_px)),
        )
        new_size = resized.stat().st_size
        os.replace(resized, target)
    except BaseException:
        resized.unlink(missing_ok=True)
        raise
    # 政策允许但降采样后仍超限：保留降采样版，如实标记（不再无限缩）
    return SnapshotOutcome(final_path=target, bytes=new_size, downsampled=True)
