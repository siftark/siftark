"""快照管道编排（任务卡 P1-T10）：渲染 → 无损编码 → 政策红线 → 落最终名。

串起 :func:`render_screenshot` → :func:`to_lossless_webp` →
:func:`enforce_policy`，产出 web-clips 惯例的最终文件名
``YYYY-MM-DD-snapshot.webp``（日期取当日）。

临时文件纪律（任何路径都清理，异常也清理）：

- 中间 PNG 放系统 tempfile 目录（TemporaryDirectory 上下文，异常即清）；
- webp 先写 dest_dir 内 ``.tmp-`` 前缀名，红线执行后 ``os.replace`` 原子
  换到最终名；任何异常 finally 清掉 ``.tmp-`` 残留；
- 最终名已存在（同日重复快照）→ SnapshotError("already_exists")，绝不
  覆盖旧快照（铁律「每次抓取生成新 capture，不覆盖旧快照」；service 层
  的 CaptureWriter 另有一道同名 artifact 拒绝防线）。

Q14：webp 产物只作为数据字节入库（sha256 / 字节数），不解析不执行。
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from siftark.file_hash import sha256_file
from siftark.policy.engine import Policy
from siftark.policy.network import NetworkGuard
from siftark.snapshot.render import SnapshotError, render_screenshot
from siftark.snapshot.webp import enforce_policy, to_lossless_webp

__all__ = ["SnapshotResult", "snapshot_filename", "take_snapshot"]

#: 最终文件名后缀（web-clips 惯例：<YYYY-MM-DD>-snapshot.webp）
_SNAPSHOT_SUFFIX = "snapshot.webp"


@dataclass(frozen=True, slots=True)
class SnapshotResult:
    """一次 take_snapshot 的结果。

    - ``webp_path``：最终 webp 路径，**相对 dest_dir**（文件在 dest_dir
      根下，故即文件名，如 ``2026-10-04-snapshot.webp``）；
    - ``bytes`` / ``downsampled``：来自政策红线执行结果；
    - ``sha256``：最终文件的小写 hex（登记 catalog artifacts 用）。
    """

    webp_path: Path
    bytes: int
    downsampled: bool
    sha256: str


def snapshot_filename(day: datetime | None = None) -> str:
    """当日快照最终文件名（``YYYY-MM-DD-snapshot.webp``）。"""
    date = (day or datetime.now()).strftime("%Y-%m-%d")
    return f"{date}-{_SNAPSHOT_SUFFIX}"


def take_snapshot(
    url: str,
    dest_dir: str | Path,
    *,
    policy: Policy,
    guard: NetworkGuard,
    chrome_bin: str | None = None,
    cwebp_bin: str = "cwebp",
) -> SnapshotResult:
    """完整快照管道：渲染 → cwebp 无损 → 政策红线 → dest_dir 落最终名。

    :param url: 待渲染页面（渲染前过 guard 网络闸门）
    :param dest_dir: 最终 webp 落盘目录（按需创建）
    :param policy: 已加载 Policy（红线阈值取 policy.snapshot，不硬编码）
    :param guard: 网络守卫（调用方传入）
    :raises siftark.policy.NetworkForbidden: 网络闸门拒绝（透传，未起 Chrome）
    :raises SnapshotError: render/encode 各失败类别；already_exists（同名快照）
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    final_name = snapshot_filename()
    final_path = dest / final_name
    if final_path.exists():
        raise SnapshotError("already_exists")
    tmp_webp = dest / f".tmp-{final_name}"
    try:
        with tempfile.TemporaryDirectory(prefix="clip-snapshot-") as tmpdir:
            png = Path(tmpdir) / "render.png"
            render_screenshot(url, png, guard=guard, chrome_bin=chrome_bin)
            to_lossless_webp(png, tmp_webp, cwebp_bin=cwebp_bin)
        outcome = enforce_policy(tmp_webp, policy.snapshot, cwebp_bin=cwebp_bin)
        os.replace(tmp_webp, final_path)
    except BaseException:
        tmp_webp.unlink(missing_ok=True)
        raise
    return SnapshotResult(
        webp_path=Path(final_name),
        bytes=outcome.bytes,
        downsampled=outcome.downsampled,
        sha256=sha256_file(final_path),
    )
