"""无头 Chrome 截图渲染：网页快照截图的程序化封装。

快照截图规则：
无头 Chrome（``--headless=new``）渲染 → PNG 落盘。参数不硬编码：窗口 /
虚拟时间预算 / 超时 / Chrome 路径都可传（默认 Chrome 路径为 macOS 官方
位置，他机或测试用 ``chrome_bin`` 覆盖）。

安全纪律（铁律 5）：渲染前**必须**先过 ``NetworkGuard.check_url(url,
"fetch_external")``（内网 / 回环 / 云元数据一律拒绝）。guard 由调用方
传入——service 层用真实 policy 构造，测试注入假 resolver 版。检查先于
任何 subprocess 调用（被拒时连 Chrome 都不启动）。

失败纪律（铁律 6）：非零退出 / 超时 / 文件未生成 →
:class:`SnapshotError`（脱敏类别），绝不把失败包装成成功；异常消息不含
URL、Chrome stderr 或路径内容。渲染产物是数据不是代码（Q14）：本模块
只落盘 PNG 字节，不执行、不解析其中的内容。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from siftark.policy.network import FETCH_EXTERNAL, NetworkGuard

__all__ = [
    "DEFAULT_CHROME_BIN",
    "SNAPSHOT_CATEGORIES",
    "SnapshotError",
    "render_screenshot",
]

#: 默认 Chrome 可执行文件（macOS 官方安装位置；参数可覆盖供他机/测试）
DEFAULT_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

#: SnapshotError.category 的全部合法值（固定脱敏类别，见各模块 docstring）：
#: - chrome_missing / render_failed / timeout / no_output：渲染失败（本模块）
#: - encode_failed：cwebp 编码失败（webp.py）
#: - policy_refused：网络闸门拒绝（service 层包装）
#: - already_exists：同名快照已存在，拒绝覆盖（pipeline.py，铁律「不覆盖旧快照」）
SNAPSHOT_CATEGORIES: frozenset[str] = frozenset(
    {
        "chrome_missing",
        "render_failed",
        "timeout",
        "no_output",
        "encode_failed",
        "policy_refused",
        "already_exists",
    }
)


class SnapshotError(Exception):
    """快照管道失败：category 为 SNAPSHOT_CATEGORIES 内的脱敏类别串。

    消息只含类别，绝不回显 URL、子进程 stderr、文件路径内容或渲染产物。
    """

    def __init__(self, category: str) -> None:
        if category not in SNAPSHOT_CATEGORIES:
            msg = f"unknown snapshot error category: {category!r}"
            raise ValueError(msg)
        self.category = category
        super().__init__(f"snapshot pipeline failed ({category})")


def render_screenshot(
    url: str,
    out_png: str | Path,
    *,
    guard: NetworkGuard,
    chrome_bin: str | None = None,
    window: str = "1440,2400",
    virtual_time_budget_ms: int = 10000,
    timeout_s: int = 60,
) -> None:
    """用无头 Chrome 把 url 渲染成 PNG 写到 out_png（成功返回 None）。

    :param url: 待渲染的页面 URL（渲染前先过网络闸门，内网/回环拒绝）
    :param out_png: 输出 PNG 路径（建议绝对路径；相对路径按当前工作目录解析）
    :param guard: 网络守卫（调用方传入；service 层用真实 policy 建）
    :param chrome_bin: Chrome 可执行文件路径（默认 :data:`DEFAULT_CHROME_BIN`）
    :param window: ``--window-size`` 值（宽,高）
    :param virtual_time_budget_ms: ``--virtual-time-budget`` 毫秒数
    :param timeout_s: 子进程超时秒数
    :raises siftark.policy.NetworkForbidden: 目标被网络闸门拒绝（内网/回环）
        ——在任何 subprocess 调用之前抛出
    :raises SnapshotError: chrome_missing / render_failed / timeout / no_output
    """
    # 闸门先行（铁律 5）：被拒时绝不启动 Chrome
    guard.check_url(url, FETCH_EXTERNAL)

    chrome = Path(chrome_bin if chrome_bin is not None else DEFAULT_CHROME_BIN)
    if not chrome.exists():
        raise SnapshotError("chrome_missing")

    target = Path(out_png)
    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(chrome),
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        f"--screenshot={target}",
        f"--window-size={window}",
        f"--virtual-time-budget={int(virtual_time_budget_ms)}",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise SnapshotError("timeout") from exc
    if proc.returncode != 0:
        # stderr 可能含 URL/用户路径等，不进异常消息（脱敏）
        raise SnapshotError("render_failed")
    if not target.is_file():
        raise SnapshotError("no_output")
