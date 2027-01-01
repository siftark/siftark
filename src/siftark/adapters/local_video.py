"""视频号文件导入兜底（任务卡 P2-WX-3）：手动取得的视频/音频文件入库登记。

背景（D6 / P2-WX-0）：视频号自动路线（wx_channels_download，P2-WX-1/2）
需用户当面批准本地根证书/代理才可安装，未获批前不动。本模块是**无条件
交付的兜底路线**：用户在客户端侧手动保存的视频/音频文件 → 登记身份 →
**复制**（非移动，绝不触碰用户原文件）入库根 cache → 停靠
awaiting_deep_read（D4：无字幕视频默认停授权门，深读转写属 P2-A 管道——
本模块零语音转写调用路径，测试 grep 断言为程序化证据）。

与 G2（service.import_manual_file，HTML/MD 人工导入）的差异：媒体文件
不进资料包——manifest.artifacts 恒为空（D2 决策：cache 不进 manifest，
manifest 双向一致校验只认资料包内文件），文件引用只登记 catalog
artifacts 行（kind='video_cache'，path 相对库根，同 douyin 适配器模式，
供 P2-A 深读管道按路径查找媒体）。

身份手动覆盖：identity 模块不认识视频号分享形态（无 weixin_channels
解析器）。显式给 ``platform='weixin_channels'`` 且 URL 解析出的平台不符
时，本模块手动构造 CanonicalIdentity：native_id 优先取 URL 最后一个非空
路径段；提不出则用文件内容 sha256 前 16 位（内容哈希兜底——调用方在
输出与任务报告中如实注明）。提取规则刻意通用（视频号真实分享形态未经
本机实测核验，不凭记忆预设，铁律 8）；已知局限与收紧方向见任务报告。

平台枚举：identity.types.PLATFORMS 已收录 weixin_channels（P2-WX-3
主控决策，向后兼容扩充），_manual_identity() 走正常构造。
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from siftark.contracts.import_formats import VIDEO_MIME_BY_SUFFIX as MIME_BY_SUFFIX
from siftark.file_hash import sha256_and_size, sha256_file
from siftark.identity import parse as parse_identity
from siftark.identity.types import CanonicalIdentity, UrlIdentity, known_platforms
from siftark.jobs import JobNotFound
from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.plugins import get_platform_plugin

__all__ = [
    "ACCESS_STATE_CLIENT_REQUIRED",
    "ADAPTER_MANUAL_IMPORT",
    "KIND_VIDEO_CACHE",
    "METHOD_FILE_IMPORT",
    "MISSING_TRANSCRIPT",
    "MIME_BY_SUFFIX",
    "PLATFORM_WEIXIN_CHANNELS",
    "VIDEO_IMPORT_MAX_BYTES",
    "VIDEO_IMPORT_SUFFIXES",
    "MediaImportResult",
    "register_media_import",
    "resolve_import_identity",
    "sha256_file",
    "validate_media_file",
]

#: 手动覆盖的目标平台名（identity 模块尚无该平台解析器）
PLATFORM_WEIXIN_CHANNELS = "weixin_channels"

#: 收下的后缀（视频/音频都收——用户可能只拿到音频）；大小写不敏感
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


def validate_media_file(path: Path) -> str | None:
    """导入前校验；返回拒绝原因（None=通过）。

    原因串即脱敏类别（file_not_found / unsupported_format / empty_file /
    too_large），不含路径与内容信息。大小走 stat（稀疏大文件也不占内存）。
    """
    if not path.is_file():
        return "file_not_found"
    if path.suffix.lower() not in VIDEO_IMPORT_SUFFIXES:
        return "unsupported_format"
    try:
        size = path.stat().st_size
    except OSError:
        return "file_not_found"
    if size == 0:
        return "empty_file"
    if size > VIDEO_IMPORT_MAX_BYTES:
        return "too_large"
    return None


def _last_path_segment(url: str) -> str | None:
    """URL 最后一个非空路径段（native_id 候选）；无路径段 → None。"""
    try:
        split = urlsplit(url)
    except ValueError:
        return None
    segments = [segment for segment in split.path.split("/") if segment]
    return segments[-1] if segments else None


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
    plugin = get_platform_plugin(platform)
    if plugin is None and platform != "youtube":
        raise ValueError(f"platform {platform!r} is not registered")
    native_id = _last_path_segment(identity.submitted_url)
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

    # ---- 复制（非移动：绝不触碰用户原文件）
    dest_dir = Path(library_root) / "cache" / "media" / resource_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / file_path.name
    if dest.exists():
        same_content = (
            dest.stat().st_size == file_path.stat().st_size
            and sha256_file(dest) == sha256_file(file_path)
        )
        if not same_content:
            dest = dest_dir / f"{file_path.stem}-{capture_id}{file_path.suffix}"
    shutil.copyfile(file_path, dest)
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
