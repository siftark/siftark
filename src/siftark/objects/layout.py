"""资料包目录布局与安全路径规则（任务卡 P1-T6，执行计划 §3.1）。

§3.1 铁律逐字：「文件不存在就不创建占位空文件；目录名只用安全 ID，
外部标题只进 manifest 不进路径。」本模块把这条铁律落成程序防线：

- resource_id / capture_id 必须是 26 字符 Crockford Base32 ULID（字母表与
  siftark.jobs.ulid 一致；该模块只导出 new_ulid 没有校验函数，
  故此处本地维护同一字母表的正则）；
- 文件名必须是单段安全字符（禁路径分隔符、禁 ``..``、禁绝对路径、
  禁以点开头——点前缀留给本包的 ``.tmp-`` 临时文件命名空间）；
- 子目录只允许 assets / screenshots（§3.1 资料包结构）。

所有校验函数只拼路径、不创建目录（「有文件才建目录」由 writer 落实）。
异常消息只含字段名与原因类别，不回显调用方传入的原始值——外部标题或
恶意串不进异常文本，避免经日志二次扩散。
"""

from __future__ import annotations

import re
from pathlib import Path

#: 目录 ID：26 字符 Crockford Base32 ULID（去 I/L/O/U），与 jobs.ulid 字母表一致
SAFE_ID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")

#: 单段安全文件名：字母数字开头，仅字母数字/点/下划线/连字符，总长 ≤ 128
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

#: 资料包子目录白名单（§3.1：assets/ 与 screenshots/，按需创建）
ALLOWED_SUBDIRS = frozenset({"assets", "screenshots"})


class UnsafePathError(Exception):
    """目录 ID / 文件名 / 子目录 / 路径组件不安全（穿越、绝对路径、symlink）。

    消息只含字段名与原因类别，绝不回显传入值。
    """


def require_safe_id(value: object, *, field: str) -> str:
    """校验目录 ID 是 26 字符 Crockford ULID；不符 raise UnsafePathError。

    防路径穿越与「外部标题控制目录名」（标题里出现 ``/``、``..`` 一律拒绝）。
    """
    if not isinstance(value, str) or SAFE_ID_RE.fullmatch(value) is None:
        raise UnsafePathError(f"{field} is not a 26-char Crockford ULID; path rejected")
    return value


def validate_filename(filename: object) -> str:
    """校验文件名是单段安全字符；不符 raise UnsafePathError。"""
    if not isinstance(filename, str) or SAFE_FILENAME_RE.fullmatch(filename) is None:
        raise UnsafePathError(
            "filename must be a single safe path segment "
            "(alnum start, [A-Za-z0-9._-] only, no separators); path rejected"
        )
    return filename


def validate_subdir(subdir: object) -> str:
    """校验子目录在白名单内（空串 = capture 目录本身）；不符 raise UnsafePathError。"""
    if not isinstance(subdir, str):
        raise UnsafePathError("subdir must be a string; path rejected")
    if subdir == "":
        return subdir
    if subdir not in ALLOWED_SUBDIRS:
        raise UnsafePathError("subdir must be one of: assets, screenshots; path rejected")
    return subdir


def resource_dir(library_root: str | Path, resource_id: str) -> Path:
    """返回 ``objects/<resource_id>``（只拼路径，不建目录）。

    §3.1 目录树：resource 级 manifest.json（``objects/<rid>/manifest.json``）
    写在这一层，与 ``captures/`` 同级。
    """
    root = Path(library_root)
    rid = require_safe_id(resource_id, field="resource_id")
    return root / "objects" / rid


def capture_dir(library_root: str | Path, resource_id: str, capture_id: str) -> Path:
    """返回 ``objects/<resource_id>/captures/<capture_id>``（只拼路径，不建目录）。"""
    cid = require_safe_id(capture_id, field="capture_id")
    return resource_dir(library_root, resource_id) / "captures" / cid


def artifact_path(
    library_root: str | Path,
    resource_id: str,
    capture_id: str,
    filename: str,
    *,
    subdir: str = "",
) -> Path:
    """capture 目录下某个 artifact 的绝对路径（ID/文件名/子目录全部先过安全校验）。"""
    root = Path(library_root)
    rid = require_safe_id(resource_id, field="resource_id")
    cid = require_safe_id(capture_id, field="capture_id")
    name = validate_filename(filename)
    sub = validate_subdir(subdir)
    base = root / "objects" / rid / "captures" / cid
    return base / sub / name if sub else base / name


def reject_symlinked_ancestors(root: Path, target: Path) -> None:
    """root 到 target 之间（含 target 自身）任一路径组件是 symlink 即拒绝。

    防止预置软链把资料包写到库根之外或包内文件指向外部。root 自身是否在
    软链之后不查（库根路径由部署方决定，测试的 tmp 目录常位于
    /private/var 等真实路径下）；只查 root 以下的相对组件。
    """
    rel = target.relative_to(root)
    current = Path(root)
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise UnsafePathError("symlink component on package path; write rejected")
