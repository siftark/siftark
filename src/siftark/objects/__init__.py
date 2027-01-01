"""资料包（objects/）落盘：安全布局、manifest 校验、原子写入（任务卡 P1-T6）。

对应执行计划 §3.1（库根目录树与「目录名只用安全 ID」铁律）和 §3.2
（manifest 最小字段与凭证禁令）。本包只写库根文件系统；catalog.sqlite
的登记由 P1-T7/P1-T8 编排层调用 siftark.catalog 完成。
测试一律用 tmp_path 假库根，绝不触碰真实库根 ~/Documents/Siftark Library/。
"""

from siftark.objects.layout import (
    ALLOWED_SUBDIRS,
    SAFE_FILENAME_RE,
    SAFE_ID_RE,
    UnsafePathError,
    artifact_path,
    capture_dir,
    reject_symlinked_ancestors,
    require_safe_id,
    resource_dir,
    validate_filename,
    validate_subdir,
)
from siftark.objects.manifest import (
    MANIFEST_FORBIDDEN_KEY_TERMS,
    MANIFEST_FORBIDDEN_PATTERNS,
    MANIFEST_SCHEMA,
    ManifestInvalid,
    check_forbidden_patterns,
    is_safe_artifact_relpath,
    validate_manifest,
)
from siftark.objects.writer import (
    ArtifactExistsError,
    ArtifactRecord,
    CaptureIntegrityError,
    CaptureResult,
    CaptureWriter,
    EmptyArtifactError,
    ManifestMismatchError,
    OrphanFileError,
    atomic_write_bytes,
)

__all__ = [
    "ALLOWED_SUBDIRS",
    "ArtifactExistsError",
    "ArtifactRecord",
    "CaptureIntegrityError",
    "CaptureResult",
    "CaptureWriter",
    "EmptyArtifactError",
    "MANIFEST_FORBIDDEN_KEY_TERMS",
    "MANIFEST_FORBIDDEN_PATTERNS",
    "MANIFEST_SCHEMA",
    "ManifestInvalid",
    "ManifestMismatchError",
    "OrphanFileError",
    "SAFE_FILENAME_RE",
    "SAFE_ID_RE",
    "UnsafePathError",
    "artifact_path",
    "atomic_write_bytes",
    "capture_dir",
    "check_forbidden_patterns",
    "is_safe_artifact_relpath",
    "reject_symlinked_ancestors",
    "require_safe_id",
    "resource_dir",
    "validate_filename",
    "validate_manifest",
    "validate_subdir",
]
