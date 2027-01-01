"""资料包写入器：原子落盘 + resource 级 manifest 双向一致 + 终检（P1-T6）。

CaptureWriter 是资料包唯一写入口（库根由构造参数给定）。本卡只写库根
文件系统，**不写 catalog.sqlite**——登记由 P1-T7/T8 编排层调用
siftark.catalog 完成。

manifest 位置（§3.1 目录树，修复后）：``objects/<resource_id>/manifest.json``
（resource 级，与 ``captures/`` 同级）。resource 级 manifest 语义 =
始终描述最新 capture：新 capture 的 write_manifest 直接原子覆盖旧
manifest.json。**capture 级产物文件永不覆盖；历史清单权威在
catalog.sqlite artifacts 表，manifest 只是资源当前状态登记。**

- ``atomic_write_bytes``：同目录 ``.tmp-<name>-<ulid>`` 写入 + os.replace
  原子替换，任何失败（含 KeyboardInterrupt）清理临时文件；
- ``write_artifact``：0 字节一律拒绝（§3.1 铁律「不创建占位空文件」），
  目录 ID/文件名/子目录全走 layout 安全校验，symlink 组件拒绝，
  sha256 在写入时计算，str 按 UTF-8 编码；同名 artifact 一律拒绝重写
  （快照不覆盖）；ArtifactRecord.path 为相对 **resource 目录** 的安全
  相对路径（形如 ``captures/<capture_id>/source.html``）；
- ``write_manifest``：先 validate_manifest（schema + 时间 + 相对路径 +
  禁式扫描），再与盘上文件双向核对（声明路径相对 resource 目录解析后
  必须存在且 bytes/sha256 一致；「存在但未进 manifest」的检查范围 =
  当前 capture 目录内），最后原子写 resource 级 manifest.json；
- ``finish``：终检当前 capture 目录内无孤儿文件/目录（含中断残留的
  ``.tmp-*``），声明的文件仍在盘上，返回 CaptureResult。resource 目录
  下旧 capture 的文件不在检查范围（manifest 只描述最新 capture）。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from siftark.file_hash import sha256_and_size
from siftark.jobs.ulid import new_ulid
from siftark.objects.layout import (
    ALLOWED_SUBDIRS,
    artifact_path,
    capture_dir,
    reject_symlinked_ancestors,
    require_safe_id,
    resource_dir,
    validate_filename,
    validate_subdir,
)
from siftark.objects.manifest import validate_manifest


class EmptyArtifactError(Exception):
    """artifact 内容为空（0 字节）：铁律禁止创建占位空文件。"""


class CaptureIntegrityError(Exception):
    """资料包完整性失败（manifest 未写、声明文件缺失、孤儿文件等）。"""


class ArtifactExistsError(CaptureIntegrityError):
    """同名 artifact 已存在（本会话或盘上）：快照永不覆盖。"""


class ManifestMismatchError(CaptureIntegrityError):
    """manifest 与盘上文件双向不一致（多报/漏报/哈希不符/身份不符/重复声明）。"""


class OrphanFileError(CaptureIntegrityError):
    """capture 目录内存在 manifest 未声明的孤儿文件/目录（含 .tmp 残留）。"""


@dataclass(frozen=True, slots=True)
class ArtifactRecord:
    """一个已落盘 artifact 的登记记录（字段与 §3.2 artifacts 元素一一对应）。

    path 相对 **resource 目录**（``objects/<resource_id>/``，POSIX 风格，
    形如 ``captures/<capture_id>/source.html``）；sha256 为写入时计算的
    小写 hex。
    """

    kind: str
    path: str
    mime: str | None
    bytes: int
    sha256: str
    model_revision: str | None = None
    prompt_version: str | None = None


@dataclass(frozen=True, slots=True)
class CaptureResult:
    """finish() 的终检通过结果：capture 目录、resource 级 manifest 路径与全部 artifact 记录。"""

    capture_dir: Path
    manifest_path: Path
    artifacts: tuple[ArtifactRecord, ...]


def atomic_write_bytes(path: str | Path, data: bytes) -> None:
    """原子写：同目录临时文件写入（含 fsync）后 os.replace 到目标。

    任何失败（替换失败、写盘中断、KeyboardInterrupt）都清理临时文件再抛出，
    目标文件要么不存在、要么是旧内容，绝不留下半成品。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".tmp-{target.name}-{new_ulid()}"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class CaptureWriter:
    """单个 capture 资料包的写入口（artifacts 落 ``objects/<rid>/captures/<cid>/``）。

    manifest.json 写在 **resource 级**（``objects/<rid>/manifest.json``，
    §3.1）：始终描述最新 capture，新 capture 的 write_manifest 直接覆盖旧
    manifest.json——**capture 级产物文件永不覆盖；历史清单权威在
    catalog.sqlite artifacts 表，manifest 只是资源当前状态登记**。

    用法：write_artifact × N → 组装 manifest（artifacts 字段直接引用
    ArtifactRecord，path 为 ``captures/<cid>/...`` 形式）→ write_manifest →
    finish。目录按需创建：没有任何 artifact 就只有 resource 级
    manifest.json（metadata_only 资料包，capture 目录不建）。
    """

    def __init__(self, library_root: str | Path, resource_id: str, capture_id: str) -> None:
        self._library_root = Path(library_root)
        self._resource_id = require_safe_id(resource_id, field="resource_id")
        self._capture_id = require_safe_id(capture_id, field="capture_id")
        self._records: dict[str, ArtifactRecord] = {}
        self._written_stats: dict[str, tuple[int, str, int, int, int, int]] = {}
        self._manifest_written: Path | None = None
        self._declared_paths: frozenset[str] = frozenset()

    @property
    def resource_dir(self) -> Path:
        """resource 目录（``objects/<resource_id>/``，manifest.json 所在层级）。"""
        return resource_dir(self._library_root, self._resource_id)

    @property
    def capture_dir(self) -> Path:
        return capture_dir(self._library_root, self._resource_id, self._capture_id)

    @property
    def manifest_path(self) -> Path:
        """resource 级 manifest 路径（§3.1：``objects/<rid>/manifest.json``）。"""
        return self.resource_dir / "manifest.json"

    @property
    def artifacts(self) -> tuple[ArtifactRecord, ...]:
        """已写 artifact 的记录（按写入顺序），供编排层组装 manifest。"""
        return tuple(self._records.values())

    def write_artifact(
        self,
        kind: str,
        filename: str,
        data: bytes | str,
        *,
        mime: str | None = None,
        subdir: str = "",
    ) -> ArtifactRecord:
        """写入一个 artifact 并返回登记记录（frozen ArtifactRecord）。

        - data 为空（0 字节 bytes / 空串）一律 raise EmptyArtifactError，
          且不创建任何目录或文件（禁占位空文件）；
        - str 按 UTF-8 编码；
        - filename/subdir/目录 ID 全部先过 layout 安全校验，路径上任何
          symlink 组件（含同名既有 symlink 文件）拒绝；
        - 目标已存在（本会话写过或盘上已有）raise ArtifactExistsError，
          快照不覆盖；
        - record.path 相对 resource 目录：``captures/<capture_id>/<name>``
          （有子目录再插一段 assets/screenshots）。
        """
        if not isinstance(kind, str) or not kind:
            raise ValueError("artifact kind must be a non-empty string")
        if mime is not None and not isinstance(mime, str):
            raise TypeError("mime must be a string or None")
        if isinstance(data, str):
            payload = data.encode("utf-8")
        elif isinstance(data, (bytes, bytearray, memoryview)):
            payload = bytes(data)
        else:
            raise TypeError("data must be bytes or str")
        if not payload:
            raise EmptyArtifactError("empty artifact rejected: no placeholder files allowed")

        name = validate_filename(filename)
        sub = validate_subdir(subdir)
        target = artifact_path(
            self._library_root, self._resource_id, self._capture_id, name, subdir=sub
        )
        reject_symlinked_ancestors(self._library_root, target)
        tail = f"{sub}/{name}" if sub else name
        rel_path = f"captures/{self._capture_id}/{tail}"
        if rel_path in self._records or target.exists():
            raise ArtifactExistsError(
                f"artifact already exists, refusing to overwrite: {rel_path!r}"
            )

        digest = hashlib.sha256(payload).hexdigest()
        atomic_write_bytes(target, payload)
        try:
            st = os.stat(target)
        except OSError:
            pass
        else:
            self._written_stats[rel_path] = (
                len(payload),
                digest,
                st.st_dev,
                st.st_ino,
                st.st_mtime_ns,
                st.st_ctime_ns,
            )
        record = ArtifactRecord(
            kind=kind, path=rel_path, mime=mime, bytes=len(payload), sha256=digest
        )
        self._records[rel_path] = record
        return record

    def write_manifest(self, manifest: Mapping) -> Path:
        """校验 → 与盘上文件双向核对 → 原子写 resource 级 manifest.json。

        manifest.json 落在 ``objects/<resource_id>/manifest.json``（§3.1），
        语义 = 资源当前状态登记，始终描述最新 capture：新 capture 的
        write_manifest **直接原子覆盖**旧 manifest.json（capture 级产物
        文件永不覆盖；历史清单权威在 catalog.sqlite artifacts 表）。

        一致性要求（双向）：manifest 声称的每个 artifact path（相对
        resource 目录）必须位于本 capture 目录（``captures/<本cid>/`` 前缀）
        内、真实存在且 bytes/sha256 与盘上重算一致；当前 capture 目录内
        除声明文件外不得有未进 manifest 的文件——resource 目录下旧 capture
        的文件不算违规（manifest 只描述最新 capture）。manifest 的
        resource_id/capture_id 必须与本 writer 一致（防串包）。校验失败时
        manifest.json 不落盘（但不回滚此前已被覆盖的旧 manifest）。
        """
        validate_manifest(manifest)
        m = dict(manifest)
        if m["resource_id"] != self._resource_id or m["capture_id"] != self._capture_id:
            raise ManifestMismatchError(
                "manifest identity fields do not match this CaptureWriter (ids suppressed)"
            )
        prefix = f"captures/{self._capture_id}/"
        declared: dict[str, Mapping] = {}
        for i, artifact in enumerate(m["artifacts"]):
            path = artifact["path"]
            if not path.startswith(prefix) or len(path) <= len(prefix):
                raise ManifestMismatchError(
                    f"manifest declares artifact outside this capture at "
                    f"$.artifacts[{i}] (expected prefix captures/<this capture>/)"
                )
            if path in declared:
                raise ManifestMismatchError(
                    f"manifest declares duplicate artifact path at $.artifacts[{i}]: {path!r}"
                )
            declared[path] = artifact

        missing = sorted(
            path for path in declared if not (self.resource_dir / path).is_file()
        )
        if missing:
            raise ManifestMismatchError(
                f"manifest declares artifacts not on disk ({len(missing)}): {missing[:5]!r}"
            )
        on_disk = self._scan_capture_entries()
        declared_in_capture = {path[len(prefix) :]: path for path in declared}
        undeclared = sorted(on_disk - set(declared_in_capture))
        if undeclared:
            raise ManifestMismatchError(
                f"capture dir has files not declared in manifest ({len(undeclared)}): "
                f"{undeclared[:5]!r}"
            )
        for path, artifact in declared.items():
            target = self.resource_dir / path
            reject_symlinked_ancestors(self._library_root, target)
            cached = self._written_stats.get(path)
            digest: str | None = None
            size = -1
            if cached is not None:
                c_size, c_sha, c_dev, c_ino, c_mtime_ns, c_ctime_ns = cached
                try:
                    st = os.stat(target)
                except OSError:
                    st = None
                if st is not None and (
                    st.st_size == c_size
                    and st.st_dev == c_dev
                    and st.st_ino == c_ino
                    and st.st_mtime_ns == c_mtime_ns
                    and st.st_ctime_ns == c_ctime_ns
                ):
                    digest, size = c_sha, c_size
            if digest is None:
                digest, size = sha256_and_size(target)
            if size != artifact["bytes"] or digest != artifact["sha256"]:
                raise ManifestMismatchError(
                    f"declared bytes/sha256 mismatch for artifact: {path!r}"
                )

        path_out = self.manifest_path
        reject_symlinked_ancestors(self._library_root, path_out)
        text = json.dumps(m, ensure_ascii=False, indent=2) + "\n"
        atomic_write_bytes(path_out, text.encode("utf-8"))
        self._manifest_written = path_out
        self._declared_paths = frozenset(declared)
        return path_out

    def finish(self) -> CaptureResult:
        """终检并返回 CaptureResult。

        终检内容：必须已写 manifest；**当前 capture 目录**内除 manifest
        声明的文件（及其父目录、白名单子目录 assets/screenshots）外无孤儿
        文件/目录（含中断残留的 ``.tmp-*``）；声明的文件仍存在。resource
        目录下旧 capture 的文件不在检查范围（manifest 只描述最新 capture）。
        本方法不写数据库。
        """
        if self._manifest_written is None:
            raise CaptureIntegrityError("finish() called before write_manifest()")
        root = self.capture_dir

        file_entries, dir_entries = self._scan_capture_tree()
        prefix = f"captures/{self._capture_id}/"
        allowed_files = {path[len(prefix) :] for path in self._declared_paths}
        orphans = sorted(file_entries - allowed_files)
        if orphans:
            raise OrphanFileError(
                f"orphan files in capture dir (not declared in manifest): {orphans[:5]!r}"
            )

        allowed_dirs: set[str] = set(ALLOWED_SUBDIRS)
        for path in allowed_files:
            segments = path.split("/")
            for i in range(1, len(segments)):
                allowed_dirs.add("/".join(segments[:i]))
        orphan_dirs = sorted(dir_entries - allowed_dirs)
        if orphan_dirs:
            raise OrphanFileError(f"orphan directory in capture dir: {orphan_dirs[0]!r}")

        for path in sorted(self._declared_paths):
            if not (self.resource_dir / path).is_file():
                raise CaptureIntegrityError(f"declared artifact missing at finish(): {path!r}")

        return CaptureResult(
            capture_dir=root,
            manifest_path=self._manifest_written,
            artifacts=tuple(self._records.values()),
        )

    def _scan_capture_tree(self) -> tuple[set[str], set[str]]:
        """Single-pass scan returning (non-dir/symlink entries, real dirs) relative to capture."""
        root = self.capture_dir
        if not root.exists():
            return set(), set()
        files: set[str] = set()
        dirs: set[str] = set()
        for entry in root.rglob("*"):
            rel = entry.relative_to(root).as_posix()
            if entry.is_dir() and not entry.is_symlink():
                dirs.add(rel)
            else:
                files.add(rel)
        return files, dirs

    def _scan_capture_entries(self) -> set[str]:
        """当前 capture 目录内所有非目录条目的相对 POSIX 路径（含 symlink 条目）。

        目录不存在返回空集（资料包尚未写任何文件时）。只扫当前 capture
        目录——resource 目录下其他（旧）capture 不在 manifest 检查范围。
        """
        files, _dirs = self._scan_capture_tree()
        return files
