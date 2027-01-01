"""选定资料输出包（R03-T21，契约 §6）：bundle schema v1 + 序列化器 + Markdown 同源生成。

公共入口一览（CLI/UI 接线归主控 C2，本包不含入口）：

- :func:`~siftark.export.selection.ExportScope`：三形态选择范围
  （resource_ids / capture_ids / topic_id+注入 resolver），有界（≤200 资源）；
- :func:`~siftark.export.bundle.build_bundle`：装配
  :class:`~siftark.export.bundle.Bundle`（脱敏先行 + 泄漏扫描断言 +
  ``now`` 注入的确定性输出；``copy_local`` 显式复制库内 objects/ 已有文件）；
- :func:`~siftark.export.bundle.preview_size`：不写盘先算体量；
- :func:`~siftark.export.markdown.render_markdown`：同一 Bundle → 人可读
  Markdown（关 App 独立可读，引文可回溯 JSON 核对）；
- :func:`~siftark.export.schema.validate_bundle`：JSON Schema（草案
  2020-12，``bundle.schema.json`` 随包分发）校验 → 错误清单；
- :mod:`siftark.export.redact`：``~`` 私密路径占位 + 凭证形状脱敏 +
  输出后泄漏扫描（测试锁双重断言）。

硬边界（契约 §6 逐字）：零凭证、无私密绝对路径、无脚本可执行内容、原始
HTML 仅显式命名隔离附件、不因导出下载远端文件、附件默认描述+哈希。
"""

from siftark.export.attachments import (
    BundleAttachment,
    CopyOutcome,
    copy_local_media,
    safe_target_name,
)
from siftark.export.bundle import (
    EXPORT_CHAR_BUDGET,
    MAX_ORIGIN_BLOCKS_PER_RESOURCE,
    Bundle,
    BundleBlock,
    BundleCitation,
    BundleItem,
    BundleNote,
    BundleQuality,
    BundleScopeInfo,
    MissingEntry,
    SizePreview,
    build_bundle,
    preview_size,
)
from siftark.export.markdown import render_markdown
from siftark.export.redact import (
    find_leaks,
    redact_object,
    redact_string,
)
from siftark.export.schema import (
    BUNDLE_SCHEMA_VERSION,
    SchemaFileError,
    load_bundle_schema,
    validate_bundle,
)
from siftark.export.selection import (
    MAX_EXPORT_RESOURCES,
    ExportScope,
    ResolvedScope,
    UnknownRef,
)

__all__ = [
    "BUNDLE_SCHEMA_VERSION",
    "EXPORT_CHAR_BUDGET",
    "MAX_EXPORT_RESOURCES",
    "MAX_ORIGIN_BLOCKS_PER_RESOURCE",
    "Bundle",
    "BundleAttachment",
    "BundleBlock",
    "BundleCitation",
    "BundleItem",
    "BundleNote",
    "BundleQuality",
    "BundleScopeInfo",
    "CopyOutcome",
    "ExportScope",
    "MissingEntry",
    "ResolvedScope",
    "SchemaFileError",
    "SizePreview",
    "UnknownRef",
    "build_bundle",
    "copy_local_media",
    "find_leaks",
    "load_bundle_schema",
    "preview_size",
    "redact_object",
    "redact_string",
    "render_markdown",
    "safe_target_name",
    "validate_bundle",
]
