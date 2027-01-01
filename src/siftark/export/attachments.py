"""导出附件：默认描述+哈希；「复制本地已有媒体」选项（R03-T21，契约 §6）。

契约 §6 逐字约束的落点：

- **附件默认描述+哈希**：bundle 只携带登记形态（描述/mime/bytes/sha256/
  path 原样字符串），永不写内容；
- **用户明确选「复制本地已有媒体」才复制**（``copy_local=True``）：
  仅复制 ``objects/`` 下已在库文件——路径解析复用
  :func:`siftark.service.capture_select.resolve_artifact_path`
  （双语义 + 穿越/符号链接越界防护，R02 沉淀），**零网络调用**：发现
  登记路径是远端 URL（http/https/ftp）直接 ValueError——「不因导出
  下载远端文件」是硬边界，不是默认值；
- **目标名 sanitize**：白名单 ``[A-Za-z0-9._-]+``，``.``/``..``、绝对
  路径、控制字符一律拒绝（该附件不复制，原因如实回传进 missing_report）。

复制结果经 :class:`CopyOutcome` 回传，由 bundle 层登记进附件条目
（``copied_file`` 字段 + 实际字节数）——「复制结果登记进 manifest 描述」。
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from siftark.service.capture_select import resolve_artifact_path

__all__ = [
    "BundleAttachment",
    "CopyOutcome",
    "copy_local_media",
    "safe_target_name",
]

#: 目标文件名白名单：仅 ASCII 字母/数字/点/下划线/连字符（控制字符天然排除）
_SAFE_TARGET_RE = re.compile(r"^[A-Za-z0-9._-]+$")

#: 视为「需要网络获取」的登记路径协议（导出绝不下载远端文件——硬边界）
_REMOTE_SCHEMES = frozenset({"http", "https", "ftp", "ftps"})


@dataclass(frozen=True, slots=True)
class BundleAttachment:
    """bundle 的附件条目（契约 §6「描述+sha256」形态；**永不写内容**）。

    - ``path``：登记的相对路径**原样字符串**（数据形态；本模块不 resolve
      不拼接——解析只发生在显式 copy_local 分支）；
    - ``description``：kind 的人读标签（read_api 口径，未知 kind 回显）；
    - ``copied_file``：copy_local 分支复制成功后的目标文件名（默认 None
      = 未复制）；``bytes`` 在复制成功时为实际拷贝字节数。
    """

    artifact_id: str
    capture_id: str
    kind: str
    path: str
    mime: str | None
    bytes: int | None
    sha256: str | None
    description: str
    copied_file: str | None = None


@dataclass(frozen=True, slots=True)
class CopyOutcome:
    """一次附件复制的结论（成功 → copied_file；否则 note 为 missing 原因）。"""

    artifact_id: str
    copied_file: str | None
    bytes: int | None
    note: str | None


def safe_target_name(name: str) -> str | None:
    """目标名白名单校验：``[A-Za-z0-9._-]+`` 且非 ``.``/``..``；不合法 → None。"""
    if not isinstance(name, str) or not name:
        return None
    if name in (".", ".."):
        return None
    if _SAFE_TARGET_RE.fullmatch(name) is None:
        return None
    return name


def _looks_remote(path: str) -> bool:
    try:
        return urlsplit(path).scheme.lower() in _REMOTE_SCHEMES
    except ValueError:  # 防御：畸形 URL 形态按不可解析处理（走路径分支）
        return False


def copy_local_media(
    entries,
    *,
    library_root: str | Path,
    target_dir: str | Path,
) -> list[CopyOutcome]:
    """复制库内 objects/ 下已有文件到导出目录（零网络；硬边界见模块 docstring）。

    :param entries: ``(resource_id, BundleAttachment)`` 序列（bundle 层摊平
        items 传入——本函数不感知 BundleItem，避免循环依赖）
    :param target_dir: 导出目录（不存在则创建；已存在则幂等覆盖同名文件）
    :return: 每个 :class:`CopyOutcome`（失败原因在 ``note``，由 bundle 层
        落 missing_report——**不静默跳过**）
    :raises ValueError: 发现远端 URL 形态的登记路径（需要网络获取——
        「不因导出下载远端文件」硬边界，fail-closed），或 target_dir 解析
        后位于库根内（导出目录不能写进库）
    """
    root = Path(library_root)
    target = Path(target_dir)
    resolved_root = root.resolve()
    resolved_target = target.resolve()
    if resolved_target == resolved_root or resolved_root in resolved_target.parents:
        msg = "导出目录不能位于库根内（导出物不回写库目录）"
        raise ValueError(msg)
    if _looks_remote(str(target)):
        msg = "导出目录不能是远端 URL（零网络边界）"
        raise ValueError(msg)
    target.mkdir(parents=True, exist_ok=True)
    objects_root = (resolved_root / "objects").resolve()

    outcomes: list[CopyOutcome] = []
    for resource_id, att in entries:
        outcome = _copy_one(resource_id, att, root=root, objects_root=objects_root, target=target)
        outcomes.append(outcome)
    return outcomes


def _has_symlink_segment(base: Path, rel_path: str) -> bool:
    """Return True if any path segment below ``base`` along ``rel_path`` is a symlink."""
    cur = base
    for part in Path(rel_path).parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _copy_one(
    resource_id: str,
    att: BundleAttachment,
    *,
    root: Path,
    objects_root: Path,
    target: Path,
) -> CopyOutcome:
    """单附件复制（严格限定 objects/<resource_id>/ 且拒绝符号链接）。"""
    if _looks_remote(att.path):
        msg = (
            f"附件 {att.artifact_id[:8]}… 的登记路径是远端 URL："
            "导出不下载远端文件（如需内容请先入库再导出）"
        )
        raise ValueError(msg)
    if safe_target_name(resource_id) is None:
        return CopyOutcome(att.artifact_id, None, None, "附件登记路径非法（穿越/越界），未复制")
    resolved_root = root.resolve()
    raw_objects = resolved_root / "objects"
    if raw_objects.is_symlink():
        return CopyOutcome(att.artifact_id, None, None, "附件路径包含符号链接，未复制")
    raw_res_dir = raw_objects / resource_id
    if raw_res_dir.is_symlink():
        return CopyOutcome(att.artifact_id, None, None, "附件路径包含符号链接，未复制")
    expected_res_dir = (objects_root / resource_id).resolve()
    if not expected_res_dir.is_relative_to(objects_root) or expected_res_dir == objects_root:
        return CopyOutcome(att.artifact_id, None, None, "附件登记路径非法（穿越/越界），未复制")
    raw_base = raw_res_dir if att.path.startswith("captures/") else resolved_root
    if _has_symlink_segment(raw_base, att.path):
        return CopyOutcome(att.artifact_id, None, None, "附件路径包含符号链接，未复制")
    try:
        resolved = resolve_artifact_path(root, resource_id, att.path)
    except ValueError:
        return CopyOutcome(
            att.artifact_id, None, None, "附件登记路径非法（穿越/越界），未复制"
        )
    if not resolved.is_relative_to(expected_res_dir):
        return CopyOutcome(
            att.artifact_id, None, None, "附件不在所属资源 objects/<id>/ 目录内，未复制"
        )
    if resolved.is_symlink() or not resolved.is_file():
        return CopyOutcome(att.artifact_id, None, None, "附件文件在库内缺失，未复制")
    base = resolved.name
    kind_part = safe_target_name(att.kind) or "artifact"
    safe_base = safe_target_name(base)
    safe_id = safe_target_name(att.artifact_id)
    if safe_base is None or safe_id is None:
        return CopyOutcome(
            att.artifact_id,
            None,
            None,
            "附件文件名/ID 不在目标名白名单 [A-Za-z0-9._-]（拒绝以防穿越），未复制",
        )
    name = f"{safe_id}-{kind_part}-{safe_base}"
    if safe_target_name(name) is None:  # 防御：组合名超长或非法
        return CopyOutcome(att.artifact_id, None, None, "附件目标名组合非法，未复制")
    try:
        shutil.copyfile(resolved, target / name)
    except OSError as exc:
        return CopyOutcome(
            att.artifact_id, None, None, f"附件复制失败（type={type(exc).__name__}），未复制"
        )
    return CopyOutcome(att.artifact_id, name, resolved.stat().st_size, None)
