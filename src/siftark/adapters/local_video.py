"""Local video/audio file import fallback for manually saved media files.

Copies (never moves) a user-provided media file into ``<library>/cache/media/<rid>/``
and parks the capture job at ``awaiting_deep_read`` without running transcription.
Platform overrides are driven dynamically by registered platforms / plugins.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from siftark.contracts.import_formats import VIDEO_MIME_BY_SUFFIX
from siftark.file_hash import sha256_and_size, sha256_file
from siftark.identity import parse as parse_identity
from siftark.identity.types import CanonicalIdentity, UrlIdentity, known_platforms
from siftark.jobs import JobNotFound
from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import CaptureWriter

__all__ = [
    "ACCESS_STATE_CLIENT_REQUIRED",
    "ADAPTER_MANUAL_IMPORT",
    "KIND_VIDEO_CACHE",
    "METHOD_FILE_IMPORT",
    "MISSING_TRANSCRIPT",
    "MIME_BY_SUFFIX",
    "VIDEO_IMPORT_MAX_BYTES",
    "VIDEO_IMPORT_SUFFIXES",
    "MediaImportResult",
    "register_media_import",
    "resolve_import_identity",
    "sha256_file",
    "validate_media_file",
]

#: Supported video/audio suffixes (case-insensitive), extending shared import contract.
MIME_BY_SUFFIX: dict[str, str] = {
    **VIDEO_MIME_BY_SUFFIX,
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
}

#: Supported import suffixes
VIDEO_IMPORT_SUFFIXES: frozenset[str] = frozenset(MIME_BY_SUFFIX)

#: 文件大小上限（2GB；校验走 stat，不整读进内存）
VIDEO_IMPORT_MAX_BYTES = 2 * 1024 * 1024 * 1024

#: catalog artifacts 的媒体引用 kind（同 douyin 模式：cache 路径永不进 manifest）
KIND_VIDEO_CACHE = "video_cache"

#: manifest coverage.missing：深读转写待授权（P2-A 接手）
MISSING_TRANSCRIPT = "transcript"

#: provenance（如实：文件来自用户客户端侧手动动作）
ADAPTER_MANUAL_IMPORT = "manual_import"
METHOD_FILE_IMPORT = "file_import"
ADAPTER_REVISION = "manual"

#: access_state（如实：文件需用户在客户端侧手动取得，自动路线未获批）
ACCESS_STATE_CLIENT_REQUIRED = "client_required"

#: 内容哈希兜底 native_id 的长度（sha256 hex 前 16 位）
HASH_NATIVE_ID_CHARS = 16


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_ISO_BMFF_BRANDS = (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot")
_EBML_MAGIC = b"\x1a\x45\xdf\xa3"


def _has_valid_container_header(path: Path, suffix: str) -> bool:
    """Fast container magic-byte check rejecting obvious non-media/corrupt files."""
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if len(head) < 4:
        return False
    if suffix in (".mp4", ".mov", ".m4a"):
        return len(head) >= 8 and head[4:8] in _ISO_BMFF_BRANDS
    if suffix in (".webm", ".mkv"):
        return head[:4] == _EBML_MAGIC
    if suffix in (".ogg", ".opus"):
        return head[:4] == b"OggS"
    if suffix == ".wav":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if suffix == ".flac":
        return head[:4] == b"fLaC"
    if suffix == ".mp3":
        return head[:3] == b"ID3" or (head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    if suffix == ".aac":
        if head[0] == 0xFF and (head[1] & 0xF6) == 0xF0:
            return True
        return len(head) >= 8 and head[4:8] == b"ftyp"
    return True


def validate_media_file(path: Path) -> str | None:
    """导入前校验；返回拒绝原因（None=通过）。

    原因串即脱敏类别（symlink_forbidden / file_not_found / unsupported_format /
    empty_file / too_large / corrupt_media），不含路径与内容信息。
    """
    if path.is_symlink():
        return "symlink_forbidden"
    if not path.is_file():
        return "file_not_found"
    suffix = path.suffix.lower()
    if suffix not in VIDEO_IMPORT_SUFFIXES:
        return "unsupported_format"
    try:
        size = path.stat().st_size
    except OSError:
        return "file_not_found"
    if size == 0:
        return "empty_file"
    if size > VIDEO_IMPORT_MAX_BYTES:
        return "too_large"
    if not _has_valid_container_header(path, suffix):
        return "corrupt_media"
    return None


def _derive_native_id_from_url(url: str) -> str | None:
    """Derive a collision-resistant native_id from URL path and normalized query."""
    try:
        split = urlsplit(url)
    except ValueError:
        return None
    segments = [segment for segment in split.path.split("/") if segment]
    if not segments:
        return None
    last = segments[-1]
    if split.query:
        norm_query = urlencode(sorted(parse_qsl(split.query, keep_blank_values=True)))
        digest = hashlib.sha256(norm_query.encode("utf-8")).hexdigest()[:8]
        return f"{last}-{digest}"
    return last


def _manual_identity(platform: str, native_id: str) -> CanonicalIdentity:
    """Build an explicit platform override identity."""
    if not native_id:
        raise ValueError("native_id must be a non-empty string")
    return CanonicalIdentity(
        platform=platform,
        native_id=native_id,
        part_id=None,
        extra={},
    )


def resolve_import_identity(
    url: str,
    *,
    platform: str | None = None,
    content_sha256_fn: Callable[[], str] | None = None,
) -> tuple[UrlIdentity, bool]:
    """Parse import URL identity, optionally overriding with a registered platform."""
    allowed_overrides = {p for p in known_platforms() if p not in ("web", "image")}
    if platform is not None and platform not in allowed_overrides:
        raise ValueError(
            f"unsupported platform override {platform!r}; registered: {sorted(allowed_overrides)}"
        )
    identity = parse_identity(url)
    if platform is None:
        return identity, False
    if identity.identity.platform == platform:
        return identity, False
    native_id = _derive_native_id_from_url(identity.submitted_url)
    if native_id is None:
        if content_sha256_fn is None:
            raise ValueError("URL 提不出路径段且未提供内容哈希函数（内容哈希兜底不可用）")
        native_id = content_sha256_fn()[:HASH_NATIVE_ID_CHARS]
        hash_fallback = True
    else:
        hash_fallback = False
    return (
        UrlIdentity(
            submitted_url=identity.submitted_url,
            resolved_page_url=identity.resolved_page_url,
            identity=_manual_identity(platform, native_id),
        ),
        hash_fallback,
    )


# ---------------------------------------------------------------------------
# 登记：复制入 cache + manifest（恒不含媒体） + catalog 单事务
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MediaImportResult:
    """一次媒体导入的登记结果（capture 与 cache 副本坐标）。"""

    capture_id: str
    resource_id: str
    cache_rel_path: str
    sha256: str
    bytes: int


def register_media_import(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    library_root: str | Path,
    file_path: Path,
    identity: UrlIdentity,
    title: str,
    permissions: Mapping[str, bool],
) -> MediaImportResult:
    """把已校验的媒体文件复制入 cache 并登记 capture（manifest 恒不含媒体）。

    调用前提（service 层已保证）：文件通过 validate_media_file；资源已
    submit；job 处于 probing。文件处理语义：

    - **复制非移动**：原文件不动，副本落 ``<库根>/cache/media/<rid>/<原名>``；
    - 目标已存在且内容相同 → 幂等复用（同文件重复导入不膨胀 cache）；
    - 同名但内容不同 → 落 ``<名>-<capture_id><后缀>`` 新文件（不覆盖旧
      capture 的媒体——铁律 4「不覆盖旧快照」精神）；
    - sha256/bytes 按**副本**计算（登记值与盘上文件自洽）。

    :raises JobNotFound: job_id 不存在或无 resource_id
    :raises OSError: 复制/落盘失败（调用方转 ImportFileError('copy_failed')）
    """
    row = conn.execute("SELECT resource_id FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    if row is None or row["resource_id"] is None:
        raise JobNotFound(job_id)
    resource_id: str = row["resource_id"]
    capture_id = new_ulid()

    # ---- Copy atomically without overwriting existing copies or self-copying.
    dest_dir = Path(library_root) / "cache" / "media" / resource_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / file_path.name
    needs_copy = True
    src_resolved = file_path.resolve()
    if dest.exists():
        if dest.resolve() == src_resolved:
            needs_copy = False
        else:
            same_content = (
                dest.stat().st_size == file_path.stat().st_size
                and sha256_file(dest) == sha256_file(file_path)
            )
            if same_content:
                needs_copy = False
            else:
                dest = dest_dir / f"{file_path.stem}-{capture_id}{file_path.suffix}"
    if needs_copy:
        fd, tmp_name = tempfile.mkstemp(prefix=".import-", suffix=".tmp", dir=dest_dir)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            shutil.copyfile(file_path, tmp_path)
            src_sha, src_bytes = sha256_and_size(file_path)
            tmp_sha, tmp_bytes = sha256_and_size(tmp_path)
            if tmp_sha != src_sha or tmp_bytes != src_bytes:
                raise OSError("copied media verification mismatch")
            os.replace(tmp_path, dest)
            sha, nbytes = tmp_sha, tmp_bytes
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    else:
        sha, nbytes = sha256_and_size(dest)
    try:
        cache_rel = dest.resolve().relative_to(Path(library_root).resolve()).as_posix()
    except ValueError:  # 防御：dest 必在库根下；不在则原样记录（如实）
        cache_rel = dest.as_posix()

    # ---- manifest（artifacts 恒空：cache 不进 manifest，D2 决策）
    captured_at = _utc_now_iso()
    writer = CaptureWriter(library_root, resource_id, capture_id)
    manifest = {
        "schema_version": 1,
        "resource_id": resource_id,
        "capture_id": capture_id,
        "submitted_url": identity.submitted_url,
        "resolved_page_url": identity.resolved_page_url,
        "canonical_identity": {
            "platform": identity.identity.platform,
            "native_id": identity.identity.native_id,
            "part_id": identity.identity.part_id,
        },
        "content_type": "video",
        "access_state": ACCESS_STATE_CLIENT_REQUIRED,
        "captured_at": captured_at,
        "published_at": None,
        "provenance": {
            "adapter": ADAPTER_MANUAL_IMPORT,
            "adapter_revision": ADAPTER_REVISION,
            "method": METHOD_FILE_IMPORT,
        },
        "coverage": {
            "mode": "metadata_only",
            "complete": False,  # 深读转写未做——覆盖度诚实标注
            "missing": [MISSING_TRANSCRIPT],
        },
        "permissions": dict(permissions),
        "artifacts": [],
        "relations": [],
    }
    writer.write_manifest(manifest)
    writer.finish()  # 空 artifacts 资料包：capture 目录不建，终检只过 manifest

    # ---- catalog 单事务登记（同 G2/douyin 模式：captures + artifacts + 回填）
    try:
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, "
            "resolved_page_url, captured_at, access_state, adapter, "
            "adapter_revision, coverage_mode, coverage_complete, missing, "
            "published_at, dir) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                capture_id,
                resource_id,
                identity.submitted_url,
                identity.resolved_page_url,
                captured_at,
                ACCESS_STATE_CLIENT_REQUIRED,
                ADAPTER_MANUAL_IMPORT,
                ADAPTER_REVISION,
                "metadata_only",
                0,
                '["transcript"]',
                None,
                f"objects/{resource_id}/captures/{capture_id}",
            ),
        )
        conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path, "
            "mime, bytes, sha256) VALUES (?,?,?,?,?,?,?)",
            (
                new_ulid(),
                capture_id,
                KIND_VIDEO_CACHE,
                cache_rel,
                MIME_BY_SUFFIX[file_path.suffix.lower()],
                nbytes,
                sha,
            ),
        )
        conn.execute(
            "UPDATE resources SET title=COALESCE(title, ?), "
            "content_type=CASE WHEN content_type='unknown' THEN 'video' "
            "ELSE content_type END WHERE resource_id=?",
            (title, resource_id),
        )
        conn.execute(
            "UPDATE jobs SET capture_id=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
            "WHERE job_id=?",
            (capture_id, job_id),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return MediaImportResult(
        capture_id=capture_id,
        resource_id=resource_id,
        cache_rel_path=cache_rel,
        sha256=sha,
        bytes=nbytes,
    )
