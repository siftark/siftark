"""快照截图管道：网页快照截图与 WebP 压缩，参数接政策。

快照截图规则：
无头 Chrome 渲染 → ``cwebp -lossless`` 无损压缩 → 政策红线执行
（**纯无损 > max_lossless_bytes（默认 512000 = 500KB）才允许等比缩放**，
长边 long_edge_px（默认 1600px），条目注明「已降采样」）。阈值全部从
policy.json 的 snapshot 节读（§3.4），不再硬编码。

模块分工：

- :mod:`siftark.snapshot.render`：无头 Chrome 截图；渲染前强制
  ``NetworkGuard.check_url``（铁律 5：内网/回环/云元数据拒绝，先于任何
  subprocess 调用）；
- :mod:`siftark.snapshot.webp`：cwebp 无损编码 + 政策红线（超限且
  允许 → 二次 ``-resize 0 N``；政策禁止 → 原样保留；降采样后仍超限 →
  保留降采样版 + downsampled=True，不再无限缩）；
- :mod:`siftark.snapshot.pipeline`：串全链 → ``os.replace`` 到最终名
  ``YYYY-MM-DD-snapshot.webp`` → sha256；任何异常清理全部临时文件。

失败纪律（铁律 6）：SnapshotError(category)，category 为脱敏固定类别
（见 :data:`SNAPSHOT_CATEGORIES`），消息不含 URL、stderr、路径内容。
渲染产物是数据不是代码（Q14）：只作为字节入库，不执行、不解析其中脚本。
"""

from siftark.snapshot.pipeline import SnapshotResult, snapshot_filename, take_snapshot
from siftark.snapshot.render import (
    DEFAULT_CHROME_BIN,
    SNAPSHOT_CATEGORIES,
    SnapshotError,
    render_screenshot,
)
from siftark.snapshot.webp import (
    ENCODE_TIMEOUT_S,
    SnapshotOutcome,
    enforce_policy,
    to_lossless_webp,
)

__all__ = [
    "DEFAULT_CHROME_BIN",
    "ENCODE_TIMEOUT_S",
    "SNAPSHOT_CATEGORIES",
    "SnapshotError",
    "SnapshotOutcome",
    "SnapshotResult",
    "enforce_policy",
    "render_screenshot",
    "snapshot_filename",
    "take_snapshot",
    "to_lossless_webp",
]
