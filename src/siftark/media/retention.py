"""媒体保留（R02-T11，契约 §2.7）：选择持久化 + 已取得媒体资产化 + 旧 cache dry-run。

三条职责（全部字面 SQL + 参数绑定；短事务；不碰真实库——测试显式 tmp 库根）：

1. **选择持久化** ``persist_media_choice``：``jobs.permissions`` JSON 快照
   读-改-写增键 ``keep_media:{keep_audio,keep_video}``（契约 §1.1）。不经
   PermissionSnapshot dataclass 往返——反序列化会拒未知键，往返会把
   keep_media 丢掉（R01-12 的根因形态）。既有未知键原样保留（防未来新键
   在本次写入中蒸发）。
2. **执行期资产化** ``settle_media_retention``：按快照把**已取得**媒体
   （cache 中的视频/音频文件、ASR 提取的临时 WAV）原子迁入
   ``objects/<rid>/captures/<cid>/``（流式复制到同目录 ``.tmp-*`` 后
   os.replace），登记 artifacts(kind=audio|video, mime/bytes/sha256)，
   manifest 同步声明；cache 源文件与指向 cache 的旧 artifacts 行随之
   消解（同一事务）。来源记入返回值 KeptMediaRecord.source_path——
   artifacts DDL 冻结无来源列，登记面=kind/MIME/保留原文件名。
   未选保留=无迁入无删除（本次临时 WAV 清理属 deep_read 执行期）；
   用户导入源文件（库外原件）永不触碰。磁盘不足/复制失败 →
   MediaRetentionError(internal_error)（jobs.states.ERROR_CATEGORIES
   封闭集；manifest 结构坏 → schema_mismatch）。
3. **旧 cache 清单** ``dry_run_long_lived_cache_media``：只列盘上仍存在
   的 cache 媒体 artifacts 行，不猜用户意图、不自动资产化、零写入。

保留资产落 objects/（非 cache）即自动进备份（drill/backup 排除顶层
cache/ 的既有语义，本模块不改 drill）。
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from siftark.contracts.import_formats import VIDEO_MIME_BY_SUFFIX
from siftark.file_hash import sha256_and_size
from siftark.jobs.queue import JobNotFound
from siftark.jobs.states import ERROR_CATEGORIES
from siftark.jobs.ulid import new_ulid
from siftark.objects.layout import (
    UnsafePathError,
    artifact_path,
    reject_symlinked_ancestors,
    require_safe_id,
    resource_dir,
    validate_filename,
)
from siftark.objects.layout import (
    capture_dir as layout_capture_dir,
)
from siftark.objects.manifest import ManifestInvalid
from siftark.objects.writer import CaptureWriter, atomic_write_bytes

__all__ = [
    "CACHE_PATH_PREFIX",
    "KIND_AUDIO",
    "KIND_VIDEO",
    "KIND_VIDEO_CACHE",
    "KEEP_MEDIA_KEY",
    "CacheMediaItem",
    "KeptMediaRecord",
    "MediaChoice",
    "MediaRetentionError",
    "PendingRetentionPlan",
    "capture_has_conflicted_cache_audio",
    "complete_pending_retention_for_job",
    "dry_run_long_lived_cache_media",
    "has_active_capture_or_asr_job",
    "inspect_job_temp_audio",
    "is_audio_file",
    "job_temp_audio_conflicts",
    "legacy_digest_conflicts_with_job_temp",
    "persist_media_choice",
    "read_media_choice",
    "reconcile_pending_retention",
    "resolve_pending_retention_plan",
    "settle_media_retention",
    "strip_keep_media",
    "transcript_raw_source_audio_shas",
    "unique_transcript_source_audio_sha",
    "verify_registered_media_file",
]

#: 保留结算挂起标记目录（原子写盘前落盘，提交或干净回滚后清除，供重启对账）
_PENDING_RETENTION_DIR = Path("cache") / "media" / ".pending-retention"

_ACTIVE_ASR_STATES = (
    "queued",
    "probing",
    "metadata_saved",
    "content_saved",
    "processing",
)

#: jobs.permissions 快照中的媒体保留键（契约 §1.1）
KEEP_MEDIA_KEY = "keep_media"

#: 保留资产的 artifacts kind（契约 §1.2：audio 在 DDL 注释已列、video 沿用注释外先例）
KIND_AUDIO = "audio"
KIND_VIDEO = "video"

#: cache 域旧媒体行的 kind（video_cache 是历史登记口径）
KIND_VIDEO_CACHE = "video_cache"

#: cache 域的库根相对前缀（旧媒体行的路径语义）
CACHE_PATH_PREFIX = "cache/"

#: 保留的媒体还可能来自抓取，额外支持 WebM。
MIME_BY_SUFFIX = {**VIDEO_MIME_BY_SUFFIX, ".webm": "video/webm"}

#: 流式复制保留媒体的缓冲区大小
_COPY_CHUNK = 4 * 1024 * 1024

#: 与 DDL 默认一致的 UTC 时间戳表达式
_TIMESTAMP_SQL = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


class MediaRetentionError(Exception):
    """媒体保留结算失败。消息只含脱敏类别（jobs.states.ERROR_CATEGORIES）。

    由执行层（deep_read）把 category 映射到任务旁路态；磁盘不足/复制
    失败如实落 internal_error，绝不把失败包装成成功（铁律 6）。
    """

    def __init__(self, category: str) -> None:
        if category not in ERROR_CATEGORIES:
            raise ValueError(f"unknown error category (not in closed set): {category!r}")
        self.category = category
        super().__init__(f"media retention error: {category}")


@dataclass(frozen=True)
class MediaChoice:
    """一次任务的媒体保留选择（快照键 keep_media 的值）。"""

    keep_audio: bool
    keep_video: bool


@dataclass(frozen=True)
class KeptMediaRecord:
    """一个已迁入保留资产的登记记录。

    path 相对 resource 目录（``captures/<cid>/<name>``，manifest/catalog 双
    登记同值）；source_path 为迁入来源（库根相对 cache 路径；artifacts DDL
    冻结无来源列，来源由 kind/MIME/保留的原文件名承载，此字段供执行层
    结果展示与日志）。
    """

    kind: str
    path: str
    mime: str
    bytes: int
    sha256: str
    source_path: str


@dataclass(frozen=True)
class CacheMediaItem:
    """旧 cache 疑似长期媒体清单条目（dry-run，只列不动）。"""

    resource_id: str
    capture_id: str
    kind: str
    path: str
    mime: str | None
    bytes: int | None
    sha256: str | None
    age_days: float


# ------------------------------------------------------------------ 选择持久化


def persist_media_choice(
    conn: sqlite3.Connection, job_id: str, keep_audio: bool, keep_video: bool
) -> dict:
    """把媒体保留选择写进 jobs.permissions 快照（读-改-写增键 keep_media）。

    - 不经 dataclass 往返：原 JSON 的全部既有键（含未来新键）原样保留，
      只设置/覆盖 ``keep_media``（R01-12：approve 的选择曾被旁注丢弃）；
    - 快照损坏（非 JSON / 非对象）→ ValueError（fail-closed，绝不静默重置）；
    - job 不存在 → JobNotFound；单事务（与 JobQueue.set_permissions 同纪律）。

    :return: 更新后的完整快照 dict（供调用方显示，与落库值一致）。
    """
    if not isinstance(keep_audio, bool) or not isinstance(keep_video, bool):
        raise TypeError("keep_audio/keep_video must be bool")
    if conn.in_transaction:
        raise RuntimeError("连接已有未决事务；先 COMMIT/ROLLBACK 再持久化媒体选择")
    conn.execute("BEGIN")
    try:
        row = conn.execute("SELECT permissions FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise JobNotFound(job_id)
        doc = _parse_permissions_object(row["permissions"])
        doc[KEEP_MEDIA_KEY] = {"keep_audio": keep_audio, "keep_video": keep_video}
        conn.execute(
            f"UPDATE jobs SET permissions=?, updated_at={_TIMESTAMP_SQL} WHERE job_id=?",
            (json.dumps(doc, ensure_ascii=False), job_id),
        )
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return dict(doc)


def read_media_choice(permissions_json: str) -> MediaChoice | None:
    """从 jobs.permissions 原始 JSON 读媒体保留选择。

    无 keep_media 键 → None（调用方回退全局 policy.media_retention）；
    键存在但形状非法（非对象 / 缺键 / 多键 / 非布尔）→ ValueError
    （快照损坏如实失败，绝不猜）。
    """
    doc = _parse_permissions_object(permissions_json)
    if KEEP_MEDIA_KEY not in doc:
        return None
    raw = doc[KEEP_MEDIA_KEY]
    if not isinstance(raw, dict) or set(raw) != {"keep_audio", "keep_video"}:
        raise ValueError(f"permission snapshot key {KEEP_MEDIA_KEY!r} has invalid shape")
    if not isinstance(raw["keep_audio"], bool) or not isinstance(raw["keep_video"], bool):
        raise ValueError(f"permission snapshot key {KEEP_MEDIA_KEY!r} values must be boolean")
    return MediaChoice(keep_audio=raw["keep_audio"], keep_video=raw["keep_video"])


def strip_keep_media(doc: Mapping) -> dict:
    """剥掉 keep_media 键，返回纯 scope dict（PermissionSnapshot.from_json 入参）。

    PermissionSnapshot.from_json 严格拒未知键——深读等消费方必须先经本
    函数拆分，快照才能同时携带 scopes 与媒体选择。
    """
    return {key: value for key, value in doc.items() if key != KEEP_MEDIA_KEY}


def _parse_permissions_object(permissions_json: object) -> dict:
    if not isinstance(permissions_json, str):
        raise ValueError("jobs.permissions is not a JSON string")
    try:
        doc = json.loads(permissions_json)
    except json.JSONDecodeError as exc:
        raise ValueError("jobs.permissions 快照损坏（非合法 JSON）") from exc
    if not isinstance(doc, dict):
        raise ValueError("jobs.permissions 快照损坏（非 JSON 对象）")
    return doc


# ------------------------------------------------------------------ 保留资产化


def settle_media_retention(
    conn: sqlite3.Connection,
    *,
    library_root: str | Path,
    resource_id: str,
    capture_id: str,
    media_path: Path | None,
    media_kind: str,
    extracted_wav: Path | None,
    choice: MediaChoice,
    job_id: str | None = None,
    expected_audio_sha: str | None = None,
    expected_audio_bytes: int | None = None,
) -> tuple[KeptMediaRecord, ...]:
    """按选择把已取得媒体原子迁入 capture 资料包并登记（执行期结算）。

    :param media_path: 本次深读定位到的媒体文件（cache 或已迁入的资产路径）；
        ``media_kind`` ∈ {audio, video}（调用方按后缀判定，避免模块间
        VIDEO_SUFFIXES 常量循环依赖）。
    :param extracted_wav: 本次深读从视频提取的临时 WAV（无则 None）——
        与原媒体分开处理：keep_audio=True 时它独立资产化为 kind=audio。
    :param choice: 生效的保留选择（快照优先，缺省回退全局 policy）。
    :return: 本次新迁入的资产记录（幂等重跑已迁入的源 → 跳过，返回空）。

    规则（任务卡 T11 逐条）：

    - 视频媒体：keep_video → 迁入视频（kind=video）；keep_audio → 迁入
      提取 WAV（kind=audio）。二者独立；
    - 音频媒体：keep_audio → 迁入音频（kind=audio）；keep_video 不猜、
      不触发新下载（保留选择不额外下载尚未取得的视频）；
    - 全不选 → 无迁入无删除（本次临时文件清理属调用方执行期纪律）；
    - 源已在目标 capture 目录内（前次迁入的重跑）→ 幂等跳过；
    - 同名不同内容 → 追加内容哈希后缀的新安全名，绝不覆盖既有资产；
    - 迁入=流式复制到目标目录 ``.tmp-*`` + os.replace（原子）+ fsync，
      cache 源文件随后删除；指向 cache 源路径的旧 artifacts 行与新行
      登记在同一事务（失败一起回滚）；
    - 磁盘不足/复制失败 → MediaRetentionError("internal_error")；
      manifest 缺失/损坏 → 同 internal_error（无挂靠点/不可写）；
      manifest schema 校验失败 → MediaRetentionError("schema_mismatch")。
    """
    root = Path(library_root)
    rid = require_safe_id(resource_id, field="resource_id")
    cid = require_safe_id(capture_id, field="capture_id")
    if media_kind not in (KIND_AUDIO, KIND_VIDEO):
        raise ValueError(f"media_kind must be {KIND_AUDIO!r} or {KIND_VIDEO!r}")

    cap_dir = layout_capture_dir(root, rid, cid)
    jobs: list[tuple[Path, str]] = []
    if media_path is not None and media_kind == KIND_VIDEO and choice.keep_video:
        jobs.append((Path(media_path), KIND_VIDEO))
    if extracted_wav is not None and choice.keep_audio:
        jobs.append((Path(extracted_wav), KIND_AUDIO))
    if media_path is not None and media_kind == KIND_AUDIO and choice.keep_audio:
        jobs.append((Path(media_path), KIND_AUDIO))

    records: list[KeptMediaRecord] = []
    for src, kind in jobs:
        record = _retain_one(
            conn,
            root,
            rid,
            cid,
            cap_dir,
            src,
            kind,
            job_id=job_id,
            expected_sha=expected_audio_sha if kind == KIND_AUDIO else None,
            expected_bytes=expected_audio_bytes if kind == KIND_AUDIO else None,
        )
        if record is not None:
            records.append(record)
    return tuple(records)


def _artifact_meta_matches(
    entry_kind: object,
    entry_bytes: object,
    entry_sha: object,
    kind: str,
    nbytes: int,
    sha: str,
) -> bool:
    try:
        return (
            entry_kind == kind
            and not isinstance(entry_bytes, bool)
            and entry_bytes is not None
            and int(entry_bytes) == nbytes
            and entry_sha == sha
        )
    except (TypeError, ValueError):
        return False


def _manifest_artifacts_for_capture(root: Path, rid: str, cid: str) -> list[dict]:
    manifest_path = resource_dir(root, rid) / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    if not isinstance(manifest, dict) or manifest.get("capture_id") != cid:
        return []
    artifacts = manifest.get("artifacts")
    return [a for a in artifacts if isinstance(a, dict)] if isinstance(artifacts, list) else []


def _has_path_conflict(
    conn: sqlite3.Connection,
    manifest_artifacts: list[dict],
    cid: str,
    rel: str,
    kind: str,
    nbytes: int,
    sha: str,
) -> bool:
    db_rows = conn.execute(
        "SELECT kind, bytes, sha256 FROM artifacts WHERE capture_id = ? AND path = ?",
        (cid, rel),
    ).fetchall()
    for row in db_rows:
        if not _artifact_meta_matches(row["kind"], row["bytes"], row["sha256"], kind, nbytes, sha):
            return True
    return any(
        art.get("path") == rel
        and not _artifact_meta_matches(
            art.get("kind"), art.get("bytes"), art.get("sha256"), kind, nbytes, sha
        )
        for art in manifest_artifacts
    )


def _dest_has_conflict(dest: Path, sha: str, nbytes: int) -> bool:
    if dest.is_symlink():
        return True
    if not dest.exists():
        return False
    if not dest.is_file():
        return True
    try:
        dest_sha, dest_bytes = sha256_and_size(dest)
    except OSError as exc:
        raise MediaRetentionError("internal_error") from exc
    return dest_sha != sha or dest_bytes != nbytes


def _retain_one(
    conn: sqlite3.Connection,
    root: Path,
    rid: str,
    cid: str,
    cap_dir: Path,
    src: Path,
    kind: str,
    *,
    job_id: str | None = None,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
) -> KeptMediaRecord | None:
    """迁入单个媒体文件（复制+登记+消解源）。已是库内资产 → None。"""
    if not src.is_file():
        return None  # 源不在盘上：如实跳过，不编造资产
    src_abs = src.resolve()
    cap_abs = cap_dir.resolve()
    if src_abs.parent == cap_abs:
        return None  # 前次迁入的本 capture 资产：幂等跳过
    src_rel_early = _library_relative(root, src)
    if src_rel_early is not None and src_rel_early.startswith("objects/"):
        # 已是本资源（_locate_media 按资源限定）旧 capture 的保留资产：
        # 媒体已在库内长期保留，迁入只在 cache→objects 方向发生，
        # 不跨 capture 复制出重复资产
        return None

    if kind == KIND_AUDIO and not _is_audio_file(src):
        raise MediaRetentionError("schema_mismatch")
    if (
        kind == KIND_AUDIO
        and src_rel_early is not None
        and src_rel_early.startswith(CACHE_PATH_PREFIX)
    ):
        reg_rows = conn.execute(
            "SELECT kind, mime, sha256 FROM artifacts WHERE capture_id = ? AND path = ?",
            (cid, src_rel_early),
        ).fetchall()
        if any(_cache_row_is_explicit_video(r) for r in reg_rows):
            raise MediaRetentionError("schema_mismatch")
    try:
        sha, nbytes = sha256_and_size(src)
    except OSError as exc:
        raise MediaRetentionError("internal_error") from exc
    if nbytes <= 0 or not sha:
        raise MediaRetentionError("internal_error")  # 0 字节源：铁律禁占位空文件
    if expected_sha is not None and (
        sha != expected_sha or (expected_bytes is not None and nbytes != expected_bytes)
    ):
        raise MediaRetentionError("schema_mismatch")

    name = _target_name(src, sha)
    dest = artifact_path(root, rid, cid, name)
    reject_symlinked_ancestors(root, dest)
    rel = f"captures/{cid}/{name}"
    manifest_artifacts = _manifest_artifacts_for_capture(root, rid, cid)
    if _dest_has_conflict(dest, sha, nbytes) or _has_path_conflict(
        conn, manifest_artifacts, cid, rel, kind, nbytes, sha
    ):
        # 同名不同内容/摘要或登记冲突：内容哈希后缀新名，绝不覆盖既有资产或复用陈旧行（铁律 4）
        suffix = _safe_suffix(src)
        name = validate_filename(f"{Path(name).stem}-{sha[:8]}{suffix}")
        dest = artifact_path(root, rid, cid, name)
        reject_symlinked_ancestors(root, dest)
        rel = f"captures/{cid}/{name}"
        if _dest_has_conflict(dest, sha, nbytes) or _has_path_conflict(
            conn, manifest_artifacts, cid, rel, kind, nbytes, sha
        ):
            raise MediaRetentionError("schema_mismatch")
    created_dest = not dest.exists()
    mime = MIME_BY_SUFFIX.get(_safe_suffix(src), "application/octet-stream")
    manifest_path = resource_dir(root, rid) / "manifest.json"
    orig_manifest_bytes: bytes | None = None
    manifest_modified = False
    dest_copied = False
    src_rel = _library_relative(root, src)
    marker_stem = f"{rid}__{cid}__{sha[:16]}"
    if job_id:
        marker_stem = f"{marker_stem}__{validate_filename(job_id)}"
    marker_path = root / _PENDING_RETENTION_DIR / f"{marker_stem}.json"
    marker_payload = json.dumps(
        {
            "job_id": job_id,
            "resource_id": rid,
            "capture_id": cid,
            "name": name,
            "rel": rel,
            "kind": kind,
            "mime": mime,
            "bytes": nbytes,
            "sha256": sha,
            "src_rel": src_rel,
            "created_dest": created_dest,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    try:
        atomic_write_bytes(marker_path, marker_payload)
    except OSError as exc:
        raise MediaRetentionError("internal_error") from exc

    try:
        if created_dest:
            try:
                _atomic_stream_copy(src, dest)
            except OSError as exc:
                raise MediaRetentionError("internal_error") from exc
            dest_copied = True
        orig_manifest_bytes, manifest_modified = _append_manifest_artifact(
            root, rid, cid, rel, kind, mime, nbytes, sha
        )
        conn.execute("BEGIN")
        existing_rows = conn.execute(
            "SELECT kind, bytes, sha256 FROM artifacts WHERE capture_id = ? AND path = ?",
            (cid, rel),
        ).fetchall()
        if existing_rows:
            if not all(
                _artifact_meta_matches(r["kind"], r["bytes"], r["sha256"], kind, nbytes, sha)
                for r in existing_rows
            ):
                raise MediaRetentionError("schema_mismatch")
        else:
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, "
                "mime, bytes, sha256) VALUES (?,?,?,?,?,?,?)",
                (new_ulid(), cid, kind, rel, mime, nbytes, sha),
            )
        still_referenced = False
        if src_rel is not None and src_rel.startswith(CACHE_PATH_PREFIX):
            conn.execute(
                "DELETE FROM artifacts WHERE capture_id = ? AND path = ?",
                (cid, src_rel),
            )
            still_referenced = (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE path = ? LIMIT 1",
                    (src_rel,),
                ).fetchone()
                is not None
            )
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        manifest_ok = True
        if manifest_modified and orig_manifest_bytes is not None:
            manifest_ok = _atomic_restore_bytes(manifest_path, orig_manifest_bytes)
        dest_cleaned = True
        # 仅当旧清单已原子恢复（或未改写）时才删除本次新建文件，避免清单悬空。
        if created_dest and dest_copied and manifest_ok:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                dest_cleaned = False
        if manifest_ok and dest_cleaned:
            with contextlib.suppress(OSError):
                marker_path.unlink(missing_ok=True)
        raise

    with contextlib.suppress(OSError):
        marker_path.unlink(missing_ok=True)
    if src_rel is not None and src_rel.startswith(CACHE_PATH_PREFIX) and not still_referenced:
        src.unlink(missing_ok=True)  # 迁入=移动：仅当无其他版本引用时消解 cache 源
    return KeptMediaRecord(
        kind=kind,
        path=rel,
        mime=mime,
        bytes=nbytes,
        sha256=sha,
        source_path=src_rel if src_rel is not None else src.name,
    )


def _append_manifest_artifact(
    root: Path,
    rid: str,
    cid: str,
    rel: str,
    kind: str,
    mime: str,
    nbytes: int,
    sha: str,
) -> tuple[bytes, bool]:
    """resource 级 manifest 读-改-写追加保留资产声明（返回原字节与是否改写）。"""
    manifest_path = resource_dir(root, rid) / "manifest.json"
    if not manifest_path.is_file():
        raise MediaRetentionError("internal_error")  # 无 manifest 无挂靠（同深读纪律）
    try:
        orig_bytes = manifest_path.read_bytes()
        manifest = json.loads(orig_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise MediaRetentionError("internal_error") from exc
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list):
        raise MediaRetentionError("schema_mismatch")
    if manifest.get("capture_id") != cid:
        # 旧 capture 的存量资产（R02-T21 维护迁移形态）：resource manifest
        # 只描述最新 capture（writer 模型），旧 capture 资产以盘上文件 +
        # artifacts 行为真相，不写进新 capture 的 manifest（防串包校验
        # 拒绝的正是这种写入——这里是如实的跳过，不是绕过）
        return orig_bytes, False
    matching = [a for a in artifacts if isinstance(a, dict) and a.get("path") == rel]
    if matching:
        if all(
            _artifact_meta_matches(
                a.get("kind"), a.get("bytes"), a.get("sha256"), kind, nbytes, sha
            )
            for a in matching
        ):
            return orig_bytes, False  # 已声明且四元组一致（幂等重跑）
        raise MediaRetentionError("schema_mismatch")
    artifacts.append(
        {
            "kind": kind,
            "path": rel,
            "mime": mime,
            "bytes": nbytes,
            "sha256": sha,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    writer = CaptureWriter(root, rid, cid)
    try:
        writer.write_manifest(manifest)
    except ManifestInvalid as exc:
        raise MediaRetentionError("schema_mismatch") from exc
    except OSError as exc:
        raise MediaRetentionError("internal_error") from exc
    return orig_bytes, True


def _atomic_stream_copy(src: Path, dest: Path) -> None:
    """流式复制到目标目录 ``.tmp-*`` 后 os.replace（大文件不进内存）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".tmp-{dest.name}-{new_ulid()}"
    try:
        with src.open("rb") as reader, tmp.open("wb") as writer:
            while chunk := reader.read(_COPY_CHUNK):
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _safe_suffix(path: Path) -> str:
    """小写后缀；非安全形态（空/超长/怪字符）返回空串。"""
    suffix = path.suffix.lower()
    if suffix and len(suffix) <= 11 and suffix[1:].isalnum():
        return suffix
    return ""


def _target_name(src: Path, sha: str) -> str:
    """目标文件名：原文件名安全则保留（来源身份），否则按内容哈希生成。"""
    try:
        return validate_filename(src.name)
    except UnsafePathError:
        return validate_filename(f"kept-{sha[:16]}{_safe_suffix(src)}")


def _atomic_restore_bytes(path: Path, payload: bytes) -> bool:
    """原子恢复旧清单字节；失败返回 False，不覆盖也不截断原文件。"""
    try:
        atomic_write_bytes(path, payload)
        return True
    except OSError:
        return False


def _cleanup_tmp_files_in_dir(cap_dir: Path) -> None:
    if not cap_dir.is_dir() or cap_dir.is_symlink():
        return
    for entry in cap_dir.iterdir():
        if entry.name.startswith(".tmp-") and entry.is_file() and not entry.is_symlink():
            with contextlib.suppress(OSError):
                entry.unlink(missing_ok=True)


def _safe_cache_file(root: Path, src_rel: str | None) -> Path | None:
    if not src_rel or not src_rel.startswith(CACHE_PATH_PREFIX):
        return None
    cache_root = (root / "cache").resolve()
    candidate = root / src_rel
    if candidate.is_symlink():
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved.is_relative_to(cache_root) and resolved.is_file():
        return candidate
    return None


def _has_committed_transcript_for_job(
    conn: sqlite3.Connection,
    job_id: object,
    capture_id: str,
    *,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
) -> bool:
    if isinstance(job_id, str) and job_id:
        row = conn.execute(
            "SELECT e.detail_json FROM action_requests a "
            "JOIN action_events e ON e.action_id = a.action_id "
            "JOIN captures c ON c.capture_id = ? "
            "WHERE a.execution_job_id = ? "
            "AND e.event_type = 'transcript_committed' "
            "AND c.coverage_mode = 'local_transcript' "
            "ORDER BY e.rowid DESC LIMIT 1",
            (capture_id, job_id),
        ).fetchone()
        if row is None:
            return False
        ev_sha, ev_bytes = _parse_expected_audio_from_detail(row["detail_json"])
        if ev_sha is not None and expected_sha is not None:
            if ev_sha != expected_sha:
                return False
            if ev_bytes is not None and expected_bytes is not None and ev_bytes != expected_bytes:
                return False
        return True
    # Legacy marker with job_id=None: match committed transcript on capture by digest/size.
    rows = conn.execute(
        "SELECT e.detail_json FROM action_requests a "
        "JOIN action_events e ON e.action_id = a.action_id "
        "JOIN captures c ON c.capture_id = ? "
        "WHERE a.capture_id = ? "
        "AND e.event_type = 'transcript_committed' "
        "AND c.coverage_mode = 'local_transcript' "
        "ORDER BY e.rowid DESC",
        (capture_id, capture_id),
    ).fetchall()
    for r in rows:
        raw = r["detail_json"]
        if not raw:
            return True
        try:
            detail = json.loads(raw)
        except (TypeError, ValueError):
            return True
        if not isinstance(detail, dict):
            return True
        exp = detail.get("expected_audio")
        if not isinstance(exp, dict) or not exp.get("sha256"):
            return True
        if (
            expected_sha is not None
            and exp.get("sha256") == expected_sha
            and (
                expected_bytes is None
                or (
                    not isinstance(exp.get("bytes"), bool)
                    and exp.get("bytes") is not None
                    and int(exp["bytes"]) == expected_bytes
                )
            )
        ):
            return True
    return False


def _verify_cache_source_if_present(
    root: Path,
    src_rel: str | None,
    expected_sha: str,
    expected_bytes: int | None,
) -> Path | None:
    """Verify existing cache source matches ``(expected_sha, expected_bytes)`` before cleanup."""
    if not src_rel or not src_rel.startswith(CACHE_PATH_PREFIX):
        return None
    raw_path = root / src_rel
    src_candidate = _safe_cache_file(root, src_rel)
    if src_candidate is None:
        if raw_path.exists() or raw_path.is_symlink():
            raise MediaRetentionError("schema_mismatch")
        return None
    try:
        src_sha, src_bytes = sha256_and_size(src_candidate)
    except OSError as exc:
        raise MediaRetentionError("internal_error") from exc
    if src_sha != expected_sha or (expected_bytes is not None and src_bytes != expected_bytes):
        raise MediaRetentionError("schema_mismatch")
    return src_candidate


def _src_rel_is_explicit_video(conn: sqlite3.Connection, cid: str, src_rel: str | None) -> bool:
    """Return True if ``src_rel`` points to a cache artifact registered with explicit video MIME."""
    if not src_rel or not src_rel.startswith(CACHE_PATH_PREFIX):
        return False
    reg_rows = conn.execute(
        "SELECT kind, mime, sha256 FROM artifacts WHERE capture_id = ? AND path = ?",
        (cid, src_rel),
    ).fetchall()
    return any(_cache_row_is_explicit_video(r) for r in reg_rows)


def _commit_retained_artifact_row(
    conn: sqlite3.Connection,
    root: Path,
    cid: str,
    rel: str,
    kind: str,
    mime: str,
    actual_bytes: int,
    actual_sha: str,
    src_rel: str | None,
) -> None:
    if kind == KIND_AUDIO and (
        not _is_valid_audio_artifact(rel, mime=mime, src_rel=src_rel)
        or capture_has_conflicted_cache_audio(conn, root, cid)
        or _src_rel_is_explicit_video(conn, cid, src_rel)
    ):
        raise MediaRetentionError("schema_mismatch")
    if _src_rel_temp_dir_conflicted(
        root, cid, src_rel, expected_sha=actual_sha, expected_bytes=actual_bytes
    ):
        raise MediaRetentionError("schema_mismatch")
    verified_src = _verify_cache_source_if_present(root, src_rel, actual_sha, actual_bytes)
    still_referenced = False
    conn.execute("BEGIN")
    try:
        existing_rows = conn.execute(
            "SELECT kind, bytes, sha256 FROM artifacts WHERE capture_id = ? AND path = ?",
            (cid, rel),
        ).fetchall()
        if existing_rows:
            if not all(
                _artifact_meta_matches(
                    r["kind"], r["bytes"], r["sha256"], kind, actual_bytes, actual_sha
                )
                for r in existing_rows
            ):
                raise MediaRetentionError("schema_mismatch")
        else:
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, "
                "mime, bytes, sha256) VALUES (?,?,?,?,?,?,?)",
                (new_ulid(), cid, kind, rel, mime, actual_bytes, actual_sha),
            )
        if src_rel is not None and src_rel.startswith(CACHE_PATH_PREFIX):
            conn.execute(
                "DELETE FROM artifacts WHERE capture_id = ? AND path = ?",
                (cid, src_rel),
            )
            still_referenced = (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE path = ? LIMIT 1",
                    (src_rel,),
                ).fetchone()
                is not None
            )
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    if not still_referenced and verified_src is not None:
        with contextlib.suppress(OSError):
            verified_src.unlink(missing_ok=True)


def _manifest_for_capture(root: Path, rid: str, cid: str) -> tuple[bool, list[dict]]:
    manifest_path = resource_dir(root, rid) / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return False, []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False, []
    if not isinstance(manifest, dict) or manifest.get("capture_id") != cid:
        return False, []
    artifacts = manifest.get("artifacts")
    return True, [a for a in artifacts if isinstance(a, dict)] if isinstance(
        artifacts, list
    ) else []


def _collect_job_temp_audio_files(root: Path, rid: str, cid: str, job_id: str) -> list[Path]:
    """Return audio files in ``tmp-asr-<job_id>`` (non-wav originals before extracted wav)."""
    temp_dir = root / "cache" / "media" / rid / f"tmp-asr-{job_id}"
    if not temp_dir.is_dir() or temp_dir.is_symlink():
        return []
    found_audio: list[Path] = []
    for entry in sorted(temp_dir.iterdir()):
        if (
            not entry.is_file()
            or entry.is_symlink()
            or entry.name.startswith(".tmp-")
            or entry.name.startswith("seg-")
        ):
            continue
        if entry.suffix.lower() in MIME_BY_SUFFIX:
            found_audio.append(entry)
    ordered = [p for p in found_audio if p.name != f"audio-{cid}.wav"]
    ordered.extend(p for p in found_audio if p.name == f"audio-{cid}.wav")
    return ordered


def inspect_job_temp_audio(
    root: str | Path, rid: str, cid: str, job_id: str
) -> tuple[set[tuple[str, int]], set[tuple[str, int]], bool]:
    """Return ``(all_digests, non_wav_digests, had_read_error)`` for ``tmp-asr-<job_id>``."""
    base = Path(root)
    all_digests: set[tuple[str, int]] = set()
    non_wav_digests: set[tuple[str, int]] = set()
    had_read_error = False
    for tp in _collect_job_temp_audio_files(base, rid, cid, job_id):
        try:
            digest = sha256_and_size(tp)
        except OSError:
            had_read_error = True
            continue
        all_digests.add(digest)
        if tp.name != f"audio-{cid}.wav":
            non_wav_digests.add(digest)
    return all_digests, non_wav_digests, had_read_error


def _tmp_asr_owner_from_rel(src_rel: str | None) -> tuple[str, str] | None:
    """If ``src_rel`` points into ``cache/media/<rid>/tmp-asr-<jid>/...``, return ``(rid, jid)``."""
    if not src_rel or not src_rel.startswith("cache/media/"):
        return None
    parts = src_rel.split("/")
    if len(parts) < 5 or parts[0] != "cache" or parts[1] != "media":
        return None
    src_rid, tmp_name = parts[2], parts[3]
    if not tmp_name.startswith("tmp-asr-"):
        return None
    try:
        safe_rid = require_safe_id(src_rid, field="resource_id")
        safe_tmp = validate_filename(tmp_name)
    except UnsafePathError:
        return None
    src_jid = safe_tmp.removeprefix("tmp-asr-")
    if not src_jid:
        return None
    return safe_rid, src_jid


def _marker_owned_by_other_job(doc: Mapping[str, object], job_id: str) -> bool:
    """Return True if a legacy ``job_id=None`` marker's ``src_rel`` belongs to another job."""
    if doc.get("job_id") is not None:
        return False
    src_rel = doc.get("src_rel")
    if not isinstance(src_rel, str):
        return False
    owner = _tmp_asr_owner_from_rel(src_rel)
    return owner is not None and owner[1] != job_id


def _is_audio_file(path: Path) -> bool:
    """Return True only for audio containers (excludes video containers like .mp4/.mov/.webm)."""
    return MIME_BY_SUFFIX.get(path.suffix.lower(), "").startswith("audio/")


is_audio_file = _is_audio_file


def _is_valid_audio_artifact(
    name_or_path: str | Path,
    *,
    mime: str | None = None,
    src_rel: str | None = None,
) -> bool:
    """Return True only when destination, MIME, and source are all audio (never video)."""
    if isinstance(mime, str) and mime.strip().lower().startswith("video/"):
        return False
    if not _is_audio_file(Path(name_or_path)):
        return False
    return not (src_rel and not _is_audio_file(Path(src_rel)))


def _positive_int_or_none(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return int(value)
    return None


def _cache_row_is_explicit_video(row: Mapping[str, object]) -> bool:
    """Return True for registered cache rows with explicit video/* MIME.

    Preserves the historical ``tests/asr/deeplib.py`` fixture that seeds
    ``kind='audio'``, ``.m4a``, ``mime='video/mp4'``, and dummy ``sha256='0'*64``.
    """
    row_mime = str(row["mime"] or "").strip().lower()
    if not row_mime.startswith("video/"):
        return False
    return not (row["kind"] == KIND_AUDIO and row["sha256"] == "0" * 64)


def verify_registered_media_file(
    library_root: str | Path,
    resource_id: str,
    rel_path: str,
    *,
    expected_bytes: object = None,
    expected_sha: object = None,
    strict_zero_sha: bool = False,
) -> Path | None:
    """Verify path containment, symlink safety, size, and SHA-256 for a registered media row.

    Returns the verified absolute ``Path`` when the regular file exists on disk, or ``None``
    when the file is absent on disk. Raises ``MediaRetentionError`` on symlink, path escape,
    read error, or integrity mismatch.
    """
    root = Path(library_root)
    if rel_path.startswith("captures/"):
        try:
            rid = require_safe_id(resource_id, field="resource_id")
            allowed_root = resource_dir(root, rid).resolve()
        except (UnsafePathError, OSError) as exc:
            raise MediaRetentionError("schema_mismatch") from exc
        candidate = root / "objects" / rid / rel_path
    elif rel_path.startswith(CACHE_PATH_PREFIX):
        allowed_root = (root / "cache").resolve()
        candidate = root / rel_path
    else:
        raise MediaRetentionError("schema_mismatch")
    if candidate.is_symlink():
        raise MediaRetentionError("schema_mismatch")
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise MediaRetentionError("internal_error") from exc
    if not resolved.is_relative_to(allowed_root):
        raise MediaRetentionError("schema_mismatch")
    if not resolved.is_file():
        return None
    try:
        actual_sha, actual_bytes = sha256_and_size(candidate)
    except OSError as exc:
        raise MediaRetentionError("internal_error") from exc
    reg_bytes = _positive_int_or_none(expected_bytes)
    if reg_bytes is not None and actual_bytes != reg_bytes:
        raise MediaRetentionError("schema_mismatch")
    if (
        isinstance(expected_sha, str)
        and expected_sha
        and (strict_zero_sha or expected_sha != "0" * 64)
        and actual_sha != expected_sha
    ):
        raise MediaRetentionError("schema_mismatch")
    return candidate


def transcript_raw_source_audio_shas(
    conn: sqlite3.Connection, library_root: str | Path, rid: str, cid: str
) -> tuple[set[str], bool]:
    """Return ``(valid_source_audio_shas, had_corrupt)`` from ``transcript_raw`` on ``cid``."""
    root = Path(library_root)
    rows = conn.execute(
        "SELECT path, bytes, sha256 FROM artifacts "
        "WHERE capture_id=? AND kind='transcript_raw' AND path LIKE 'captures/%' "
        "ORDER BY created_at DESC",
        (cid,),
    ).fetchall()
    if not rows:
        return set(), False
    try:
        safe_rid = require_safe_id(rid, field="resource_id")
        safe_cid = require_safe_id(cid, field="capture_id")
        res_dir = resource_dir(root, safe_rid)
        cap_resolved = layout_capture_dir(root, safe_rid, safe_cid).resolve()
    except (UnsafePathError, OSError):
        return set(), True
    shas: set[str] = set()
    had_corrupt = False
    for row in rows:
        rel_path = str(row["path"])
        cand = res_dir / rel_path
        if cand.is_symlink():
            had_corrupt = True
            continue
        try:
            resolved = cand.resolve()
            if not resolved.is_relative_to(cap_resolved) or not resolved.is_file():
                had_corrupt = True
                continue
            row_sha = row["sha256"]
            row_bytes = _positive_int_or_none(row["bytes"])
            if isinstance(row_sha, str) and row_sha:
                actual_sha, actual_bytes = sha256_and_size(cand)
                if actual_sha != row_sha or (row_bytes is not None and actual_bytes != row_bytes):
                    had_corrupt = True
                    continue
            elif row_bytes is not None:
                _actual_sha, actual_bytes = sha256_and_size(cand)
                if actual_bytes != row_bytes:
                    had_corrupt = True
                    continue
            doc = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            had_corrupt = True
            continue
        src_sha = doc.get("source_audio_sha256") if isinstance(doc, dict) else None
        if isinstance(src_sha, str) and len(src_sha) == 64:
            shas.add(src_sha.lower())
        else:
            had_corrupt = True
    return shas, had_corrupt


def unique_transcript_source_audio_sha(
    conn: sqlite3.Connection, library_root: str | Path, rid: str, cid: str
) -> tuple[str | None, bool]:
    """Return ``(unique_sha256, is_ambiguous)`` from ``transcript_raw`` artifacts on ``cid``."""
    shas, had_corrupt = transcript_raw_source_audio_shas(conn, library_root, rid, cid)
    if had_corrupt or len(shas) > 1:
        return None, True
    if len(shas) == 1:
        return next(iter(shas)), False
    return None, False


def capture_has_conflicted_cache_audio(
    conn: sqlite3.Connection, library_root: str | Path, cid: str
) -> bool:
    """Return True if any registered cache audio artifact on ``cid`` was mutated on disk."""
    root = Path(library_root)
    cache_rows = conn.execute(
        "SELECT kind, path, mime, bytes, sha256 FROM artifacts "
        "WHERE capture_id=? AND kind IN (?, 'video_cache') AND path LIKE ? "
        "ORDER BY created_at DESC",
        (cid, KIND_AUDIO, f"{CACHE_PATH_PREFIX}%"),
    ).fetchall()
    for row in cache_rows:
        reg_rel = str(row["path"])
        if _cache_row_is_explicit_video(row) or not _is_audio_file(Path(reg_rel)):
            continue
        row_sha = row["sha256"]
        row_bytes = _positive_int_or_none(row["bytes"])
        if isinstance(row_sha, str) and row_sha and row_sha != "0" * 64:
            try:
                _verify_cache_source_if_present(root, reg_rel, row_sha, row_bytes)
            except MediaRetentionError:
                return True
        elif row_bytes is not None:
            raw_path = root / reg_rel
            cand = _safe_cache_file(root, reg_rel)
            if cand is None:
                if raw_path.exists() or raw_path.is_symlink():
                    return True
                continue
            try:
                _s, actual_bytes = sha256_and_size(cand)
            except OSError:
                return True
            if actual_bytes != row_bytes:
                return True
    return False


def job_temp_audio_conflicts(
    root: str | Path,
    rid: str,
    cid: str,
    job_id: str,
    *,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
) -> bool:
    """Return True if ``tmp-asr-<job_id>`` has unreadable, ambiguous, or unexpected audio."""
    base = Path(root)
    non_wav_digests: set[tuple[str, int]] = set()
    for tp in _collect_job_temp_audio_files(base, rid, cid, job_id):
        try:
            digest = sha256_and_size(tp)
        except OSError:
            return True
        if tp.name != f"audio-{cid}.wav":
            non_wav_digests.add(digest)
            if len(non_wav_digests) > 1:
                return True
            if (
                expected_sha is not None
                and _is_audio_file(tp)
                and (
                    digest[0] != expected_sha
                    or (expected_bytes is not None and digest[1] != expected_bytes)
                )
            ):
                return True
    return False


def _src_rel_temp_dir_conflicted(
    root: Path,
    cid: str,
    src_rel: str | None,
    *,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
) -> bool:
    owner = _tmp_asr_owner_from_rel(src_rel)
    if owner is None:
        return False
    src_rid, src_jid = owner
    return job_temp_audio_conflicts(
        root,
        src_rid,
        cid,
        src_jid,
        expected_sha=expected_sha,
        expected_bytes=expected_bytes,
    )


def _parse_expected_audio_from_detail(raw_json: object) -> tuple[str | None, int | None]:
    if not raw_json or not isinstance(raw_json, str):
        return None, None
    try:
        ev_doc = json.loads(raw_json)
    except (TypeError, ValueError):
        return None, None
    exp = ev_doc.get("expected_audio") if isinstance(ev_doc, dict) else None
    if not isinstance(exp, dict):
        return None, None
    sha = exp.get("sha256")
    nbytes = exp.get("bytes")
    if (
        isinstance(sha, str)
        and sha
        and isinstance(nbytes, int)
        and not isinstance(nbytes, bool)
        and nbytes > 0
    ):
        return sha, nbytes
    return None, None


def _capture_has_conflicted_job_temp_audio(
    conn: sqlite3.Connection, root: Path, rid: str, cid: str
) -> bool:
    """Return True if any committed-transcript job on ``cid`` has conflicted temp audio."""
    rows = conn.execute(
        "SELECT a.execution_job_id, e.detail_json FROM action_requests a "
        "JOIN action_events e ON e.action_id = a.action_id "
        "WHERE a.capture_id = ? AND e.event_type = 'transcript_committed' "
        "ORDER BY e.rowid DESC",
        (cid,),
    ).fetchall()
    seen_jobs: set[str] = set()
    for row in rows:
        ev_jid = row["execution_job_id"]
        if not isinstance(ev_jid, str) or not ev_jid or ev_jid in seen_jobs:
            continue
        seen_jobs.add(ev_jid)
        ev_sha, ev_bytes = _parse_expected_audio_from_detail(row["detail_json"])
        if job_temp_audio_conflicts(
            root, rid, cid, ev_jid, expected_sha=ev_sha, expected_bytes=ev_bytes
        ):
            return True
    return False


def _shared_wav_digest(root: Path, rid: str, cid: str) -> tuple[tuple[str, int] | None, bool]:
    """Return ``(digest_or_none, had_error)`` for shared ``cache/media/<rid>/audio-<cid>.wav``."""
    shared_wav = root / "cache" / "media" / rid / f"audio-{cid}.wav"
    if shared_wav.is_symlink():
        return None, True
    if not shared_wav.is_file():
        return None, False
    try:
        sha, size = sha256_and_size(shared_wav)
    except OSError:
        return None, True
    if size <= 0:
        return None, True
    return (sha, size), False


def legacy_digest_conflicts_with_job_temp(
    legacy_digest: tuple[str, int] | None,
    all_digests: set[tuple[str, int]],
    non_wav_digests: set[tuple[str, int]],
    had_read_error: bool,
) -> bool:
    """Return True if ``tmp-asr-<job_id>`` cannot be safely attributed to ``legacy_digest``."""
    if had_read_error or len(non_wav_digests) > 1:
        return True
    return bool(legacy_digest is not None and all_digests and legacy_digest not in all_digests)


_inspect_job_temp_audio = inspect_job_temp_audio
_legacy_digest_conflicts_with_job_temp = legacy_digest_conflicts_with_job_temp


def _collect_temp_audio_candidates(
    conn: sqlite3.Connection,
    root: Path,
    rid: str,
    cid: str,
    job_id: str,
    *,
    expected_source_rel: str | None = None,
) -> list[Path]:
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path | None) -> None:
        if path is None or not path.is_file() or path.is_symlink() or not _is_audio_file(path):
            return
        try:
            resolved = path.resolve()
        except OSError:
            return
        if resolved in seen:
            return
        seen.add(resolved)
        candidates.append(path)

    cache_rows = conn.execute(
        "SELECT kind, path, mime, bytes, sha256 FROM artifacts "
        "WHERE capture_id=? AND kind IN (?, 'video_cache') AND path LIKE ? "
        "ORDER BY created_at DESC",
        (cid, KIND_AUDIO, f"{CACHE_PATH_PREFIX}%"),
    ).fetchall()
    explicit_video_rels = {
        str(row["path"]) for row in cache_rows if _cache_row_is_explicit_video(row)
    }

    for p in _collect_job_temp_audio_files(root, rid, cid, job_id):
        p_rel = _library_relative(root, p)
        if _is_audio_file(p) and (p_rel is None or p_rel not in explicit_video_rels):
            _add(p)

    if expected_source_rel not in explicit_video_rels and not _src_rel_temp_dir_conflicted(
        root, cid, expected_source_rel
    ):
        src_cand = _safe_cache_file(root, expected_source_rel)
        if src_cand is not None and _is_audio_file(src_cand):
            _add(src_cand)

    for row in cache_rows:
        reg_rel = str(row["path"])
        # Never retain video containers (.mp4/.mov/.webm) or explicit video/* rows as audio.
        if reg_rel in explicit_video_rels or not _is_audio_file(Path(reg_rel)):
            continue
        # Verify registered cache audio digest before accepting any candidate (R24-B01, R25-S01).
        row_sha = row["sha256"]
        row_bytes = _positive_int_or_none(row["bytes"])
        if isinstance(row_sha, str) and row_sha and row_sha != "0" * 64:
            _verify_cache_source_if_present(root, reg_rel, row_sha, row_bytes)
        elif row_bytes is not None:
            raw_path = root / reg_rel
            cand = _safe_cache_file(root, reg_rel)
            if cand is None:
                if raw_path.exists() or raw_path.is_symlink():
                    raise MediaRetentionError("schema_mismatch")
                continue
            try:
                _s, actual_bytes = sha256_and_size(cand)
            except OSError as exc:
                raise MediaRetentionError("internal_error") from exc
            if actual_bytes != row_bytes:
                raise MediaRetentionError("schema_mismatch")
        if _src_rel_temp_dir_conflicted(root, cid, reg_rel):
            continue
        reg_cand = _safe_cache_file(root, reg_rel)
        if reg_cand is not None and _is_audio_file(reg_cand):
            _add(reg_cand)

    shared_wav_rel = f"cache/media/{rid}/audio-{cid}.wav"
    if shared_wav_rel not in explicit_video_rels:
        _add(root / shared_wav_rel)
    return candidates


def has_active_capture_or_asr_job(
    conn: sqlite3.Connection,
    resource_id: str,
    capture_id: str,
    *,
    exclude_job_id: str | None = None,
) -> bool:
    """Return True if an active capture/ASR job is using this capture or resource."""
    marks = ",".join("?" for _ in _ACTIVE_ASR_STATES)
    if exclude_job_id is not None:
        row = conn.execute(
            f"SELECT 1 FROM jobs WHERE ("
            f"(kind='asr' AND job_id != ? "
            f"AND (capture_id=? OR (capture_id IS NULL AND resource_id=?)) "
            f"AND state IN ({marks})) "
            "OR (kind='capture' "
            "AND (capture_id=? OR (capture_id IS NULL AND resource_id=?)) "
            "AND state IN ('probing','metadata_saved','content_saved','processing'))"
            ") LIMIT 1",
            (
                exclude_job_id,
                capture_id,
                resource_id,
                *_ACTIVE_ASR_STATES,
                capture_id,
                resource_id,
            ),
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT 1 FROM jobs WHERE ("
            f"(kind='asr' "
            f"AND (capture_id=? OR (capture_id IS NULL AND resource_id=?)) "
            f"AND state IN ({marks})) "
            "OR (kind='capture' "
            "AND (capture_id=? OR (capture_id IS NULL AND resource_id=?)) "
            "AND state IN ('probing','metadata_saved','content_saved','processing'))"
            ") LIMIT 1",
            (
                capture_id,
                resource_id,
                *_ACTIVE_ASR_STATES,
                capture_id,
                resource_id,
            ),
        ).fetchone()
    return row is not None


def _is_shared_capture_wav(root: Path, rid: str, cid: str, path: Path | None) -> bool:
    if path is None:
        return False
    try:
        return path.resolve() == (root / "cache" / "media" / rid / f"audio-{cid}.wav").resolve()
    except OSError:
        return False


def _collect_and_verify_job_markers(
    root: Path,
    marker_dir: Path,
    rid: str,
    cid: str,
    job_id: str,
    *,
    verified_sha: str,
    verified_bytes: int | None,
    target_sha: str | None = None,
    target_bytes: int | None = None,
    expected_source_rel: str | None = None,
    allow_legacy_markers: bool = True,
    conn: sqlite3.Connection | None = None,
) -> list[Path]:
    _verify_cache_source_if_present(root, expected_source_rel, verified_sha, verified_bytes)
    if not marker_dir.is_dir() or marker_dir.is_symlink():
        return []
    matched: list[Path] = []
    for mp in sorted(marker_dir.iterdir()):
        if not mp.is_file() or mp.is_symlink() or mp.suffix != ".json":
            continue
        try:
            doc = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        if doc.get("resource_id") != rid or doc.get("capture_id") != cid:
            continue
        marker_jid = doc.get("job_id")
        src_rel = doc.get("src_rel") if isinstance(doc.get("src_rel"), str) else None
        m_name = str(doc.get("name") or "")
        m_mime = doc.get("mime") if isinstance(doc.get("mime"), str) else None
        if doc.get("kind") == KIND_AUDIO and (
            not _is_valid_audio_artifact(m_name, mime=m_mime, src_rel=src_rel)
            or (conn is not None and _src_rel_is_explicit_video(conn, cid, src_rel))
        ):
            continue
        if marker_jid is None and _marker_owned_by_other_job(doc, job_id):
            continue
        if marker_jid == job_id or (
            marker_jid is None
            and (
                target_sha is None
                or (
                    doc.get("sha256") == target_sha
                    and (
                        target_bytes is None
                        or (
                            not isinstance(doc.get("bytes"), bool)
                            and doc.get("bytes") is not None
                            and int(doc.get("bytes")) == target_bytes
                        )
                    )
                )
            )
        ):
            _verify_cache_source_if_present(root, src_rel, verified_sha, verified_bytes)
            if marker_jid is None and (
                not allow_legacy_markers
                or _src_rel_temp_dir_conflicted(
                    root,
                    cid,
                    src_rel,
                    expected_sha=verified_sha,
                    expected_bytes=verified_bytes,
                )
            ):
                continue
            matched.append(mp)
    return matched


def _verify_and_cleanup_job_markers(
    root: Path,
    marker_dir: Path,
    rid: str,
    cid: str,
    job_id: str,
    *,
    verified_sha: str,
    verified_bytes: int,
    target_sha: str | None = None,
    target_bytes: int | None = None,
    expected_source_rel: str | None = None,
    allow_legacy_markers: bool = True,
    conn: sqlite3.Connection | None = None,
) -> None:
    to_unlink = _collect_and_verify_job_markers(
        root,
        marker_dir,
        rid,
        cid,
        job_id,
        verified_sha=verified_sha,
        verified_bytes=verified_bytes,
        target_sha=target_sha,
        target_bytes=target_bytes,
        expected_source_rel=expected_source_rel,
        allow_legacy_markers=allow_legacy_markers,
        conn=conn,
    )
    for mp in to_unlink:
        with contextlib.suppress(OSError):
            mp.unlink(missing_ok=True)


def has_pending_retention_marker_for_job(
    library_root: str | Path,
    *,
    resource_id: str,
    job_id: str,
    capture_id: str | None = None,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
) -> bool:
    """Return True if a pending retention marker still exists for ``job_id``."""
    root = Path(library_root)
    marker_dir = root / _PENDING_RETENTION_DIR
    if not marker_dir.is_dir() or marker_dir.is_symlink():
        return False
    for mp in sorted(marker_dir.iterdir()):
        if not mp.is_file() or mp.is_symlink() or mp.suffix != ".json":
            continue
        try:
            doc = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        if doc.get("resource_id") != resource_id:
            continue
        if capture_id is not None and doc.get("capture_id") != capture_id:
            continue
        marker_jid = doc.get("job_id")
        if marker_jid is None and _marker_owned_by_other_job(doc, job_id):
            continue
        if marker_jid == job_id or (
            marker_jid is None
            and (
                expected_sha is None
                or (
                    expected_bytes is not None
                    and doc.get("sha256") == expected_sha
                    and not isinstance(doc.get("bytes"), bool)
                    and doc.get("bytes") is not None
                    and int(doc.get("bytes")) == expected_bytes
                )
            )
        ):
            return True
    return False


def has_pending_or_conflicting_retention_for_job(
    library_root: str | Path,
    *,
    resource_id: str,
    capture_id: str,
    job_id: str,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
    expected_source_rel: str | None = None,
) -> bool:
    """Return True if ``job_id`` still has a pending marker or modified cache source."""
    root = Path(library_root)
    if has_pending_retention_marker_for_job(
        root,
        resource_id=resource_id,
        job_id=job_id,
        capture_id=capture_id,
        expected_sha=expected_sha,
        expected_bytes=expected_bytes,
    ):
        return True
    if expected_source_rel and expected_sha and expected_bytes is not None:
        try:
            _verify_cache_source_if_present(root, expected_source_rel, expected_sha, expected_bytes)
        except MediaRetentionError:
            return True
    return False


@dataclass(frozen=True)
class PendingRetentionPlan:
    """Read-only pending audio retention candidate & target-digest resolution."""

    resource_id: str
    capture_id: str
    job_id: str
    target_sha: str | None
    target_bytes: int | None
    candidates: tuple[Path, ...]
    matched_markers: tuple[Path, ...]
    capture_legacy_conflicted: bool


def resolve_pending_retention_plan(
    conn: sqlite3.Connection,
    library_root: str | Path,
    *,
    job_id: str,
    resource_id: str,
    capture_id: str,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
    expected_source_rel: str | None = None,
) -> PendingRetentionPlan:
    """Pure read-only candidate collection, digest inference, and conflict check.

    Shared by both ``complete_pending_retention_for_job`` (recovery) and
    ``service.backup._copy_pending_retained_audio`` (backup) so both sides
    evaluate temp dirs, shared ``audio-<cid>.wav``, registered cache audio,
    pending markers, and ``expected_source_rel`` with identical rules.
    """
    root = Path(library_root)
    rid = require_safe_id(resource_id, field="resource_id")
    cid = require_safe_id(capture_id, field="capture_id")
    marker_dir = root / _PENDING_RETENTION_DIR
    job_temp_digests, job_non_wav_digests, job_temp_read_err = _inspect_job_temp_audio(
        root, rid, cid, job_id
    )
    capture_legacy_conflicted = _capture_has_conflicted_job_temp_audio(conn, root, rid, cid)
    candidates = _collect_temp_audio_candidates(
        conn, root, rid, cid, job_id, expected_source_rel=expected_source_rel
    )
    target_sha: str | None = expected_sha if expected_sha else None
    target_bytes: int | None = expected_bytes if target_sha is not None else None
    tr_valid_shas, tr_had_corrupt = transcript_raw_source_audio_shas(conn, root, rid, cid)
    if tr_had_corrupt:
        raise MediaRetentionError("schema_mismatch")
    if target_sha is None:
        if len(tr_valid_shas) > 1:
            raise MediaRetentionError("schema_mismatch")
        if len(tr_valid_shas) == 1:
            target_sha = next(iter(tr_valid_shas))
            target_bytes = None
    elif tr_valid_shas and target_sha.lower() not in tr_valid_shas:
        raise MediaRetentionError("schema_mismatch")

    exact_targets: set[tuple[str, int]] = set()
    legacy_targets: set[tuple[str, int]] = set()
    if marker_dir.is_dir() and not marker_dir.is_symlink():
        for mp in sorted(marker_dir.iterdir()):
            if not mp.is_file() or mp.is_symlink() or mp.suffix != ".json":
                continue
            try:
                doc = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if (
                not isinstance(doc, dict)
                or doc.get("resource_id") != rid
                or doc.get("capture_id") != cid
                or doc.get("kind") != KIND_AUDIO
                or not isinstance(doc.get("sha256"), str)
                or not doc.get("sha256")
                or not isinstance(doc.get("bytes"), int)
                or isinstance(doc.get("bytes"), bool)
            ):
                continue
            m_jid = doc.get("job_id")
            m_sha = str(doc["sha256"])
            m_bytes = int(doc["bytes"])
            m_src_rel = doc.get("src_rel") if isinstance(doc.get("src_rel"), str) else None
            m_name = str(doc.get("name") or "")
            m_mime = doc.get("mime") if isinstance(doc.get("mime"), str) else None
            if not _is_valid_audio_artifact(
                m_name, mime=m_mime, src_rel=m_src_rel
            ) or _src_rel_is_explicit_video(conn, cid, m_src_rel):
                if m_jid == job_id:
                    raise MediaRetentionError("schema_mismatch")
                continue
            if m_jid == job_id:
                _verify_cache_source_if_present(root, m_src_rel, m_sha, m_bytes)
                if _src_rel_temp_dir_conflicted(
                    root, cid, m_src_rel, expected_sha=m_sha, expected_bytes=m_bytes
                ):
                    raise MediaRetentionError("schema_mismatch")
                if target_sha is not None and (
                    m_sha != target_sha or (target_bytes is not None and m_bytes != target_bytes)
                ):
                    raise MediaRetentionError("schema_mismatch")
                exact_targets.add((m_sha, m_bytes))
            elif m_jid is None and (
                target_sha is None
                or (m_sha == target_sha and (target_bytes is None or m_bytes == target_bytes))
            ):
                if _marker_owned_by_other_job(doc, job_id):
                    continue
                # Always verify legacy job_id=None markers BEFORE candidate-based target inference
                # so a mutated cache source cannot be mistaken for the expected audio!
                _verify_cache_source_if_present(root, m_src_rel, m_sha, m_bytes)
                if _src_rel_temp_dir_conflicted(
                    root, cid, m_src_rel, expected_sha=m_sha, expected_bytes=m_bytes
                ):
                    raise MediaRetentionError("schema_mismatch")
                if capture_legacy_conflicted:
                    continue
                legacy_targets.add((m_sha, m_bytes))

    if (
        job_temp_read_err
        or len(job_non_wav_digests) > 1
        or len(exact_targets) > 1
        or job_temp_audio_conflicts(
            root, rid, cid, job_id, expected_sha=target_sha, expected_bytes=target_bytes
        )
    ):
        raise MediaRetentionError("schema_mismatch")
    if target_sha is None:
        if len(exact_targets) == 1:
            target_sha, target_bytes = next(iter(exact_targets))
        elif len(legacy_targets) > 1:
            raise MediaRetentionError("schema_mismatch")
        elif len(legacy_targets) == 1:
            leg_digest = next(iter(legacy_targets))
            shared_digest, shared_err = _shared_wav_digest(root, rid, cid)
            if (
                _legacy_digest_conflicts_with_job_temp(
                    leg_digest, job_temp_digests, job_non_wav_digests, job_temp_read_err
                )
                or shared_err
                or (
                    shared_digest is not None
                    and not job_temp_digests
                    and shared_digest != leg_digest
                )
            ):
                raise MediaRetentionError("schema_mismatch")
            target_sha, target_bytes = leg_digest
        elif _legacy_digest_conflicts_with_job_temp(
            None, job_temp_digests, job_non_wav_digests, job_temp_read_err
        ):
            raise MediaRetentionError("schema_mismatch")
    elif target_bytes is None:
        if len(exact_targets) == 1:
            target_sha, target_bytes = next(iter(exact_targets))
        elif len(legacy_targets) == 1:
            target_sha, target_bytes = next(iter(legacy_targets))

    if target_sha is None and candidates:
        cand_digests: list[tuple[str, int]] = []
        for cand in candidates:
            try:
                c_sha, c_size = sha256_and_size(cand)
            except OSError as exc:
                raise MediaRetentionError("internal_error") from exc
            if c_size <= 0:
                raise MediaRetentionError("schema_mismatch")
            cand_digests.append((c_sha, c_size))
        if len(set(cand_digests)) > 1:
            raise MediaRetentionError("schema_mismatch")
        if cand_digests:
            target_sha, target_bytes = cand_digests[0]
    elif target_sha is not None and target_bytes is None and candidates:
        for cand in candidates:
            try:
                c_sha, c_size = sha256_and_size(cand)
            except OSError as exc:
                raise MediaRetentionError("internal_error") from exc
            if c_sha == target_sha and c_size <= 0:
                raise MediaRetentionError("schema_mismatch")

    if target_bytes is not None and target_bytes <= 0:
        raise MediaRetentionError("schema_mismatch")

    if target_sha is not None and tr_valid_shas and target_sha.lower() not in tr_valid_shas:
        raise MediaRetentionError("schema_mismatch")

    if job_temp_audio_conflicts(
        root, rid, cid, job_id, expected_sha=target_sha, expected_bytes=target_bytes
    ):
        raise MediaRetentionError("schema_mismatch")

    matched_markers: list[Path] = []
    # Verify any still-present expected cache/temp source and matching job markers
    # BEFORE every recovery/backup branch (including marker-less fallback candidate selection).
    if target_sha is not None:
        matched_markers = _collect_and_verify_job_markers(
            root,
            marker_dir,
            rid,
            cid,
            job_id,
            verified_sha=target_sha,
            verified_bytes=target_bytes,
            target_sha=target_sha,
            target_bytes=target_bytes,
            expected_source_rel=expected_source_rel,
            allow_legacy_markers=not capture_legacy_conflicted,
            conn=conn,
        )

    return PendingRetentionPlan(
        resource_id=rid,
        capture_id=cid,
        job_id=job_id,
        target_sha=target_sha,
        target_bytes=target_bytes,
        candidates=tuple(candidates),
        matched_markers=tuple(matched_markers),
        capture_legacy_conflicted=capture_legacy_conflicted,
    )


def complete_pending_retention_for_job(
    conn: sqlite3.Connection,
    library_root: str | Path,
    *,
    job_id: str,
    resource_id: str,
    capture_id: str,
    expected_sha: str | None = None,
    expected_bytes: int | None = None,
    source_in_objects: bool = False,
    expected_source_rel: str | None = None,
) -> bool:
    """在清理 ``tmp-asr-<job_id>`` 前按执行任务完成已提交转写的音频保留结算。"""
    root = Path(library_root)
    rid = require_safe_id(resource_id, field="resource_id")
    cid = require_safe_id(capture_id, field="capture_id")
    cap_dir = layout_capture_dir(root, rid, cid)
    _cleanup_tmp_files_in_dir(cap_dir)

    marker_dir = root / _PENDING_RETENTION_DIR
    plan = resolve_pending_retention_plan(
        conn,
        root,
        job_id=job_id,
        resource_id=rid,
        capture_id=cid,
        expected_sha=expected_sha,
        expected_bytes=expected_bytes,
        expected_source_rel=expected_source_rel,
    )
    target_sha = plan.target_sha
    target_bytes = plan.target_bytes
    candidates = list(plan.candidates)
    capture_legacy_conflicted = plan.capture_legacy_conflicted

    res_dir = resource_dir(root, rid)
    res_resolved = res_dir.resolve()
    if source_in_objects:
        existing_obj_rows = conn.execute(
            "SELECT a.path, a.mime, a.bytes, a.sha256 FROM artifacts a "
            "JOIN captures c ON c.capture_id = a.capture_id "
            "WHERE c.resource_id=? AND a.kind=? AND a.path LIKE 'captures/%'",
            (rid, KIND_AUDIO),
        ).fetchall()
        for existing_audio in existing_obj_rows:
            rel_path = str(existing_audio["path"])
            if not _is_valid_audio_artifact(rel_path, mime=str(existing_audio["mime"] or "")):
                continue
            row_bytes = _positive_int_or_none(existing_audio["bytes"])
            if target_sha is not None and (
                existing_audio["sha256"] != target_sha
                or (
                    target_bytes is not None and row_bytes is not None and row_bytes != target_bytes
                )
            ):
                continue
            candidate = res_dir / rel_path
            if candidate.is_symlink():
                continue
            try:
                resolved_cand = candidate.resolve()
                if not resolved_cand.is_relative_to(res_resolved) or not resolved_cand.is_file():
                    continue
                actual_sha, actual_bytes = sha256_and_size(candidate)
            except OSError:
                continue
            if (
                actual_bytes > 0
                and actual_sha == existing_audio["sha256"]
                and (row_bytes is None or actual_bytes == row_bytes)
                and (target_bytes is None or actual_bytes == target_bytes)
            ):
                _verify_and_cleanup_job_markers(
                    root,
                    marker_dir,
                    rid,
                    cid,
                    job_id,
                    verified_sha=actual_sha,
                    verified_bytes=actual_bytes,
                    target_sha=target_sha,
                    target_bytes=target_bytes,
                    expected_source_rel=expected_source_rel,
                    allow_legacy_markers=not capture_legacy_conflicted,
                    conn=conn,
                )
                return True
        return False

    existing_rows = conn.execute(
        "SELECT path, mime, bytes, sha256 FROM artifacts "
        "WHERE capture_id=? AND kind=? AND path LIKE 'captures/%'",
        (cid, KIND_AUDIO),
    ).fetchall()
    cap_resolved = cap_dir.resolve()
    manifest_matches_cid, manifest_artifacts = _manifest_for_capture(root, rid, cid)
    verified_existing = False
    verified_sha: str | None = None
    verified_bytes: int | None = None
    for existing_audio in existing_rows:
        rel_path = str(existing_audio["path"])
        if not _is_valid_audio_artifact(rel_path, mime=str(existing_audio["mime"] or "")):
            continue
        row_bytes = _positive_int_or_none(existing_audio["bytes"])
        if target_sha is not None and (
            existing_audio["sha256"] != target_sha
            or (target_bytes is not None and row_bytes is not None and row_bytes != target_bytes)
        ):
            continue
        candidate = res_dir / rel_path
        if candidate.is_symlink():
            continue
        try:
            resolved_cand = candidate.resolve()
            if not resolved_cand.is_relative_to(cap_resolved) or not resolved_cand.is_file():
                continue
            actual_sha, actual_bytes = sha256_and_size(candidate)
        except OSError:
            continue
        if (
            actual_bytes <= 0
            or actual_sha != existing_audio["sha256"]
            or (row_bytes is not None and actual_bytes != row_bytes)
            or (target_bytes is not None and actual_bytes != target_bytes)
        ):
            continue
        if manifest_matches_cid:
            declared = [a for a in manifest_artifacts if a.get("path") == rel_path]
            if declared:
                if not all(
                    _artifact_meta_matches(
                        a.get("kind"),
                        a.get("bytes"),
                        a.get("sha256"),
                        KIND_AUDIO,
                        actual_bytes,
                        actual_sha,
                    )
                    for a in declared
                ):
                    continue
            else:
                mime_val = str(
                    existing_audio["mime"]
                    or MIME_BY_SUFFIX.get(_safe_suffix(candidate), "application/octet-stream")
                )
                _append_manifest_artifact(
                    root, rid, cid, rel_path, KIND_AUDIO, mime_val, actual_bytes, actual_sha
                )
        verified_existing = True
        verified_sha = actual_sha
        verified_bytes = actual_bytes
        break
    if verified_existing and verified_sha is not None and verified_bytes is not None:
        _verify_and_cleanup_job_markers(
            root,
            marker_dir,
            rid,
            cid,
            job_id,
            verified_sha=verified_sha,
            verified_bytes=verified_bytes,
            target_sha=target_sha,
            target_bytes=target_bytes,
            expected_source_rel=expected_source_rel,
            allow_legacy_markers=not capture_legacy_conflicted,
            conn=conn,
        )
        return True

    if marker_dir.is_dir() and not marker_dir.is_symlink():
        for mp in sorted(marker_dir.iterdir()):
            if not mp.is_file() or mp.is_symlink() or mp.suffix != ".json":
                continue
            try:
                doc = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            if (
                doc.get("resource_id") != rid
                or doc.get("capture_id") != cid
                or doc.get("kind") != KIND_AUDIO
                or doc.get("job_id") not in (None, job_id)
            ):
                continue
            try:
                name = validate_filename(str(doc["name"]))
                rel = f"captures/{cid}/{name}"
                mime = str(doc["mime"])
                marker_bytes = int(doc["bytes"])
                marker_sha = str(doc["sha256"])
                src_rel = doc.get("src_rel") if isinstance(doc.get("src_rel"), str) else None
                if doc.get("rel") != rel:
                    continue
                if not _is_valid_audio_artifact(
                    name, mime=mime, src_rel=src_rel
                ) or _src_rel_is_explicit_video(conn, cid, src_rel):
                    if doc.get("job_id") == job_id:
                        raise MediaRetentionError("schema_mismatch")
                    continue
                if target_sha is not None and (
                    marker_sha != target_sha
                    or (target_bytes is not None and marker_bytes != target_bytes)
                ):
                    continue
                if doc.get("job_id") is None and (
                    capture_legacy_conflicted
                    or _marker_owned_by_other_job(doc, job_id)
                    or _src_rel_temp_dir_conflicted(
                        root, cid, src_rel, expected_sha=marker_sha, expected_bytes=marker_bytes
                    )
                ):
                    continue
                if _src_rel_temp_dir_conflicted(
                    root, cid, src_rel, expected_sha=marker_sha, expected_bytes=marker_bytes
                ):
                    raise MediaRetentionError("schema_mismatch")
                dest = artifact_path(root, rid, cid, name)
                reject_symlinked_ancestors(root, dest)
            except (KeyError, TypeError, ValueError, UnsafePathError):
                continue
            src_candidate = _safe_cache_file(root, src_rel)
            if _is_shared_capture_wav(
                root, rid, cid, src_candidate
            ) and has_active_capture_or_asr_job(conn, rid, cid, exclude_job_id=job_id):
                return False
            if dest.is_file() and not dest.is_symlink():
                try:
                    actual_sha, actual_bytes = sha256_and_size(dest)
                except OSError:
                    continue
                if actual_sha == marker_sha and actual_bytes == marker_bytes:
                    _verify_cache_source_if_present(root, src_rel, actual_sha, actual_bytes)
                    manifest_path = resource_dir(root, rid) / "manifest.json"
                    orig_manifest_bytes: bytes | None = None
                    manifest_modified = False
                    try:
                        orig_manifest_bytes, manifest_modified = _append_manifest_artifact(
                            root, rid, cid, rel, KIND_AUDIO, mime, actual_bytes, actual_sha
                        )
                        _commit_retained_artifact_row(
                            conn,
                            root,
                            cid,
                            rel,
                            KIND_AUDIO,
                            mime,
                            actual_bytes,
                            actual_sha,
                            src_rel,
                        )
                    except MediaRetentionError as exc:
                        if manifest_modified and orig_manifest_bytes is not None:
                            with contextlib.suppress(OSError):
                                atomic_write_bytes(manifest_path, orig_manifest_bytes)
                        if exc.category == "schema_mismatch" and src_candidate is not None:
                            rec = _retain_one(
                                conn,
                                root,
                                rid,
                                cid,
                                cap_dir,
                                src_candidate,
                                KIND_AUDIO,
                                job_id=job_id,
                                expected_sha=marker_sha,
                                expected_bytes=marker_bytes,
                            )
                            if rec is not None:
                                with contextlib.suppress(OSError):
                                    mp.unlink(missing_ok=True)
                                return True
                        raise
                    except BaseException:
                        if manifest_modified and orig_manifest_bytes is not None:
                            with contextlib.suppress(OSError):
                                atomic_write_bytes(manifest_path, orig_manifest_bytes)
                        raise
                    with contextlib.suppress(OSError):
                        mp.unlink(missing_ok=True)
                    return True
            if src_candidate is not None:
                rec = _retain_one(
                    conn,
                    root,
                    rid,
                    cid,
                    cap_dir,
                    src_candidate,
                    KIND_AUDIO,
                    job_id=job_id,
                    expected_sha=marker_sha,
                    expected_bytes=marker_bytes,
                )
                if rec is not None:
                    with contextlib.suppress(OSError):
                        mp.unlink(missing_ok=True)
                    return True

    # Fallback: crashed after transcript_committed before settle_media_retention wrote marker.
    eff_sha = target_sha if target_sha is not None else expected_sha
    eff_bytes = target_bytes if target_bytes is not None else expected_bytes
    if expected_source_rel and eff_sha is not None:
        _verify_cache_source_if_present(root, expected_source_rel, eff_sha, eff_bytes)
    matched_candidate: Path | None = None
    if eff_sha is not None:
        for cand in candidates:
            try:
                cand_sha, cand_bytes = sha256_and_size(cand)
            except OSError:
                continue
            if cand_sha == eff_sha and (eff_bytes is None or cand_bytes == eff_bytes):
                matched_candidate = cand
                if eff_bytes is None:
                    eff_bytes = cand_bytes
                break
    elif candidates:
        matched_candidate = candidates[0]

    if matched_candidate is not None:
        if _is_shared_capture_wav(
            root, rid, cid, matched_candidate
        ) and has_active_capture_or_asr_job(conn, rid, cid, exclude_job_id=job_id):
            return False
        kept = settle_media_retention(
            conn,
            library_root=root,
            resource_id=rid,
            capture_id=cid,
            media_path=matched_candidate,
            media_kind=KIND_AUDIO,
            extracted_wav=None,
            choice=MediaChoice(keep_audio=True, keep_video=False),
            job_id=job_id,
            expected_audio_sha=eff_sha,
            expected_audio_bytes=eff_bytes,
        )
        return bool(kept)
    return False


def reconcile_pending_retention(conn: sqlite3.Connection, library_root: str | Path) -> int:
    """对账中断遗留的媒体保留挂起记录与原件目录 ``.tmp-*`` 残留。

    跳过仍有活跃 ASR 任务的 capture；若清单已声明且盘上文件哈希/大小一致但
    DB 缺行则补写 artifacts；若未进清单且未入库且标记为本次新建则删除孤儿文件。
    """
    root = Path(library_root)
    marker_dir = root / _PENDING_RETENTION_DIR
    if not marker_dir.is_dir() or marker_dir.is_symlink():
        return 0
    reconciled = 0
    parsed_markers: list[
        tuple[Path, dict, str, str, str, str, str, str, int, str, bool, str | None]
    ] = []
    for marker_path in sorted(marker_dir.iterdir()):
        if not marker_path.is_file() or marker_path.is_symlink() or marker_path.suffix != ".json":
            continue
        try:
            doc = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        try:
            rid = require_safe_id(str(doc["resource_id"]), field="resource_id")
            cid = require_safe_id(str(doc["capture_id"]), field="capture_id")
            name = validate_filename(str(doc["name"]))
            rel = f"captures/{cid}/{name}"
            kind = str(doc["kind"])
            mime = str(doc["mime"])
            expected_bytes = int(doc["bytes"])
            expected_sha = str(doc["sha256"])
            created_dest = bool(doc.get("created_dest", False))
            src_rel = doc.get("src_rel") if isinstance(doc.get("src_rel"), str) else None
        except (KeyError, TypeError, ValueError, UnsafePathError):
            continue
        if doc.get("rel") != rel or kind not in (KIND_AUDIO, KIND_VIDEO):
            continue
        parsed_markers.append(
            (
                marker_path,
                doc,
                rid,
                cid,
                name,
                rel,
                kind,
                mime,
                expected_bytes,
                expected_sha,
                created_dest,
                src_rel,
            )
        )

    # Group-level source conflict detection: if ANY marker or committed transcript source
    # in a job or (rid, cid, sha, bytes) group conflicts, skip the entire group cleanly.
    conflicted_jobs: set[tuple[str, str, str]] = set()
    conflicted_legacy_captures: set[tuple[str, str]] = set()
    conflicted_digests: set[tuple[str, str, str, int]] = set()
    checked_job_events: set[tuple[str, str, str]] = set()
    checked_capture_events: set[tuple[str, str]] = set()
    job_event_expected_cache: dict[str, tuple[str | None, int | None]] = {}
    capture_cache_conflict_cache: dict[str, bool] = {}
    capture_tr_shas_cache: dict[tuple[str, str], tuple[set[str], bool]] = {}
    legacy_digests_by_capture_kind: dict[tuple[str, str, str], set[tuple[str, int]]] = {}

    def _record_event_conflict(rid_v: str, cid_v: str, jid_v: str | None, raw_json: object) -> None:
        if not raw_json:
            return
        try:
            ev_doc = json.loads(raw_json)
        except (TypeError, ValueError):
            return
        exp_audio = ev_doc.get("expected_audio") if isinstance(ev_doc, dict) else None
        if not isinstance(exp_audio, dict):
            return
        ev_src = exp_audio.get("source_rel")
        ev_sha = exp_audio.get("sha256")
        ev_bytes = exp_audio.get("bytes")
        if (
            isinstance(ev_src, str)
            and isinstance(ev_sha, str)
            and ev_sha
            and isinstance(ev_bytes, int)
            and not isinstance(ev_bytes, bool)
        ):
            try:
                _verify_cache_source_if_present(root, ev_src, ev_sha, ev_bytes)
            except MediaRetentionError:
                conflicted_digests.add((rid_v, cid_v, ev_sha, ev_bytes))
                if jid_v:
                    conflicted_jobs.add((rid_v, cid_v, jid_v))

    for (
        _mp,
        doc,
        rid,
        cid,
        _name,
        _rel,
        kind,
        _mime,
        expected_bytes,
        expected_sha,
        _created_dest,
        src_rel,
    ) in parsed_markers:
        marker_jid = doc.get("job_id") if isinstance(doc.get("job_id"), str) else None
        if kind == KIND_AUDIO:
            if not _is_valid_audio_artifact(
                _name, mime=_mime, src_rel=src_rel
            ) or _src_rel_is_explicit_video(conn, cid, src_rel):
                conflicted_digests.add((rid, cid, expected_sha, expected_bytes))
                if marker_jid:
                    conflicted_jobs.add((rid, cid, marker_jid))
                else:
                    conflicted_legacy_captures.add((rid, cid))
            if cid not in capture_cache_conflict_cache:
                capture_cache_conflict_cache[cid] = capture_has_conflicted_cache_audio(
                    conn, root, cid
                )
            if capture_cache_conflict_cache[cid]:
                conflicted_digests.add((rid, cid, expected_sha, expected_bytes))
                if marker_jid:
                    conflicted_jobs.add((rid, cid, marker_jid))
                else:
                    conflicted_legacy_captures.add((rid, cid))
            if (rid, cid) not in capture_tr_shas_cache:
                capture_tr_shas_cache[(rid, cid)] = transcript_raw_source_audio_shas(
                    conn, root, rid, cid
                )
            tr_shas, tr_corrupt = capture_tr_shas_cache[(rid, cid)]
            if (
                tr_corrupt
                or (marker_jid is None and len(tr_shas) > 1)
                or (tr_shas and expected_sha.lower() not in tr_shas)
            ):
                conflicted_digests.add((rid, cid, expected_sha, expected_bytes))
                if marker_jid:
                    conflicted_jobs.add((rid, cid, marker_jid))
                else:
                    conflicted_legacy_captures.add((rid, cid))
        if marker_jid is None:
            legacy_digests_by_capture_kind.setdefault((rid, cid, kind), set()).add(
                (expected_sha, expected_bytes)
            )
        try:
            _verify_cache_source_if_present(root, src_rel, expected_sha, expected_bytes)
        except MediaRetentionError:
            conflicted_digests.add((rid, cid, expected_sha, expected_bytes))
            if marker_jid:
                conflicted_jobs.add((rid, cid, marker_jid))
        if _src_rel_temp_dir_conflicted(
            root, cid, src_rel, expected_sha=expected_sha, expected_bytes=expected_bytes
        ):
            conflicted_digests.add((rid, cid, expected_sha, expected_bytes))
            if marker_jid:
                conflicted_jobs.add((rid, cid, marker_jid))
            else:
                conflicted_legacy_captures.add((rid, cid))
        if marker_jid and (rid, cid, marker_jid) not in checked_job_events:
            checked_job_events.add((rid, cid, marker_jid))
            ev_row = conn.execute(
                "SELECT e.detail_json FROM action_requests a "
                "JOIN action_events e ON e.action_id = a.action_id "
                "WHERE a.execution_job_id = ? AND e.event_type = 'transcript_committed' "
                "ORDER BY e.rowid DESC LIMIT 1",
                (marker_jid,),
            ).fetchone()
            ev_sha, ev_bytes = (
                _parse_expected_audio_from_detail(ev_row["detail_json"])
                if ev_row is not None
                else (None, None)
            )
            job_event_expected_cache[marker_jid] = (ev_sha, ev_bytes)
            if job_temp_audio_conflicts(
                root, rid, cid, marker_jid, expected_sha=ev_sha, expected_bytes=ev_bytes
            ):
                conflicted_jobs.add((rid, cid, marker_jid))
            if ev_row is not None:
                _record_event_conflict(rid, cid, marker_jid, ev_row["detail_json"])
        if marker_jid and kind == KIND_AUDIO:
            ev_sha, ev_bytes = job_event_expected_cache.get(marker_jid, (None, None))
            if ev_sha is not None and (
                expected_sha != ev_sha or (ev_bytes is not None and expected_bytes != ev_bytes)
            ):
                conflicted_jobs.add((rid, cid, marker_jid))
                conflicted_digests.add((rid, cid, expected_sha, expected_bytes))
        elif marker_jid is None and (rid, cid) not in checked_capture_events:
            checked_capture_events.add((rid, cid))
            for ev_row in conn.execute(
                "SELECT a.execution_job_id, e.detail_json FROM action_requests a "
                "JOIN action_events e ON e.action_id = a.action_id "
                "WHERE a.capture_id = ? AND e.event_type = 'transcript_committed' "
                "ORDER BY e.rowid DESC",
                (cid,),
            ).fetchall():
                ev_jid = ev_row["execution_job_id"]
                ev_sha, ev_bytes = _parse_expected_audio_from_detail(ev_row["detail_json"])
                if (
                    isinstance(ev_jid, str)
                    and ev_jid
                    and job_temp_audio_conflicts(
                        root, rid, cid, ev_jid, expected_sha=ev_sha, expected_bytes=ev_bytes
                    )
                ):
                    conflicted_jobs.add((rid, cid, ev_jid))
                    conflicted_legacy_captures.add((rid, cid))
                _record_event_conflict(rid, cid, ev_jid, ev_row["detail_json"])

    # Legacy job_id=None markers cannot be safely attributed when a committed transcript lacks
    # explicit expected_audio and either (a) multiple legacy digests disagree, or (b) an
    # unsettled job's tmp-asr-<job_id> dir holds a different unmarked audio candidate.
    for (rid, cid, kind), digests in legacy_digests_by_capture_kind.items():
        ev_rows = conn.execute(
            "SELECT a.execution_job_id, e.detail_json FROM action_requests a "
            "JOIN action_events e ON e.action_id = a.action_id "
            "JOIN captures c ON c.capture_id = ? "
            "WHERE a.capture_id = ? AND e.event_type = 'transcript_committed' "
            "AND c.coverage_mode = 'local_transcript'",
            (cid, cid),
        ).fetchall()
        if not ev_rows:
            continue
        explicit_digests: set[tuple[str, int]] = set()
        unspecified_job_ids: list[str] = []
        has_unspecified = False
        for ev_row in ev_rows:
            raw = ev_row["detail_json"]
            ev_jid = ev_row["execution_job_id"]
            if not raw:
                has_unspecified = True
                if isinstance(ev_jid, str) and ev_jid:
                    unspecified_job_ids.append(ev_jid)
                continue
            try:
                ev_doc = json.loads(raw)
            except (TypeError, ValueError):
                has_unspecified = True
                if isinstance(ev_jid, str) and ev_jid:
                    unspecified_job_ids.append(ev_jid)
                continue
            exp = ev_doc.get("expected_audio") if isinstance(ev_doc, dict) else None
            if (
                isinstance(exp, dict)
                and isinstance(exp.get("sha256"), str)
                and exp.get("sha256")
                and isinstance(exp.get("bytes"), int)
                and not isinstance(exp.get("bytes"), bool)
            ):
                explicit_digests.add((str(exp["sha256"]), int(exp["bytes"])))
            else:
                has_unspecified = True
                if isinstance(ev_jid, str) and ev_jid:
                    unspecified_job_ids.append(ev_jid)
        if not has_unspecified:
            for d_sha, d_bytes in digests:
                if (d_sha, d_bytes) not in explicit_digests:
                    conflicted_digests.add((rid, cid, d_sha, d_bytes))
            continue
        if len(digests) > 1:
            for d_sha, d_bytes in digests:
                if (d_sha, d_bytes) not in explicit_digests:
                    conflicted_digests.add((rid, cid, d_sha, d_bytes))
            continue
        if kind == KIND_AUDIO and unspecified_job_ids:
            shared_digest, shared_err = _shared_wav_digest(root, rid, cid)
            for unspec_jid in unspecified_job_ids:
                temp_digests, non_wav_digests, read_err = _inspect_job_temp_audio(
                    root, rid, cid, unspec_jid
                )
                for d_sha, d_bytes in digests:
                    if (d_sha, d_bytes) not in explicit_digests and (
                        _legacy_digest_conflicts_with_job_temp(
                            (d_sha, d_bytes), temp_digests, non_wav_digests, read_err
                        )
                        or shared_err
                        or (
                            shared_digest is not None
                            and not temp_digests
                            and shared_digest != (d_sha, d_bytes)
                        )
                    ):
                        conflicted_digests.add((rid, cid, d_sha, d_bytes))

    for (
        marker_path,
        doc,
        rid,
        cid,
        name,
        rel,
        kind,
        mime,
        expected_bytes,
        expected_sha,
        created_dest,
        src_rel,
    ) in parsed_markers:
        marker_jid = doc.get("job_id") if isinstance(doc.get("job_id"), str) else None
        if (
            (marker_jid and (rid, cid, marker_jid) in conflicted_jobs)
            or (
                marker_jid is None
                and kind == KIND_AUDIO
                and (rid, cid) in conflicted_legacy_captures
            )
            or (rid, cid, expected_sha, expected_bytes) in conflicted_digests
        ):
            continue
        if has_active_capture_or_asr_job(conn, rid, cid):
            continue
        cap_dir = layout_capture_dir(root, rid, cid)
        _cleanup_tmp_files_in_dir(cap_dir)
        dest = artifact_path(root, rid, cid, name)
        try:
            reject_symlinked_ancestors(root, dest)
        except UnsafePathError:
            continue
        manifest_path = resource_dir(root, rid) / "manifest.json"
        if not manifest_path.is_file() or manifest_path.is_symlink():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(manifest, dict) or not isinstance(manifest.get("artifacts"), list):
            continue
        declared_entries = [
            a for a in manifest["artifacts"] if isinstance(a, dict) and a.get("path") == rel
        ]
        declared = (
            manifest.get("capture_id") == cid
            and bool(declared_entries)
            and all(
                _artifact_meta_matches(
                    a.get("kind"),
                    a.get("bytes"),
                    a.get("sha256"),
                    kind,
                    expected_bytes,
                    expected_sha,
                )
                for a in declared_entries
            )
        )
        if manifest.get("capture_id") == cid and declared_entries and not declared:
            continue
        db_rows = conn.execute(
            "SELECT kind, bytes, sha256 FROM artifacts WHERE capture_id = ? AND path = ?",
            (cid, rel),
        ).fetchall()
        if db_rows:
            if not all(
                _artifact_meta_matches(
                    r["kind"], r["bytes"], r["sha256"], kind, expected_bytes, expected_sha
                )
                for r in db_rows
            ):
                continue
            if not dest.is_file() or dest.is_symlink():
                continue
            try:
                actual_sha, actual_bytes = sha256_and_size(dest)
            except OSError:
                continue
            if actual_sha != expected_sha or actual_bytes != expected_bytes:
                continue
            try:
                _verify_cache_source_if_present(root, src_rel, actual_sha, actual_bytes)
            except MediaRetentionError:
                continue
            with contextlib.suppress(OSError):
                marker_path.unlink(missing_ok=True)
            reconciled += 1
            continue
        if declared:
            if not dest.is_file() or dest.is_symlink():
                continue
            try:
                actual_sha, actual_bytes = sha256_and_size(dest)
            except OSError:
                continue
            if actual_sha != expected_sha or actual_bytes != expected_bytes:
                continue
            try:
                _commit_retained_artifact_row(
                    conn, root, cid, rel, kind, mime, actual_bytes, actual_sha, src_rel
                )
            except MediaRetentionError:
                continue
            with contextlib.suppress(OSError):
                marker_path.unlink(missing_ok=True)
            reconciled += 1
        elif created_dest:
            if dest.is_file() and not dest.is_symlink():
                try:
                    actual_sha, actual_bytes = sha256_and_size(dest)
                except OSError:
                    continue
                if actual_sha != expected_sha or actual_bytes != expected_bytes:
                    continue
                if _has_committed_transcript_for_job(
                    conn,
                    doc.get("job_id"),
                    cid,
                    expected_sha=expected_sha,
                    expected_bytes=expected_bytes,
                ):
                    orig_manifest_bytes: bytes | None = None
                    manifest_modified = False
                    try:
                        _verify_cache_source_if_present(root, src_rel, actual_sha, actual_bytes)
                        if kind == KIND_AUDIO and _src_rel_is_explicit_video(conn, cid, src_rel):
                            raise MediaRetentionError("schema_mismatch")
                        orig_manifest_bytes, manifest_modified = _append_manifest_artifact(
                            root, rid, cid, rel, kind, mime, actual_bytes, actual_sha
                        )
                        _commit_retained_artifact_row(
                            conn, root, cid, rel, kind, mime, actual_bytes, actual_sha, src_rel
                        )
                    except MediaRetentionError:
                        if manifest_modified and orig_manifest_bytes is not None:
                            with contextlib.suppress(OSError):
                                atomic_write_bytes(manifest_path, orig_manifest_bytes)
                        continue
                    except BaseException:
                        if manifest_modified and orig_manifest_bytes is not None:
                            with contextlib.suppress(OSError):
                                atomic_write_bytes(manifest_path, orig_manifest_bytes)
                        raise
                    with contextlib.suppress(OSError):
                        marker_path.unlink(missing_ok=True)
                    reconciled += 1
                    continue
                try:
                    dest.unlink(missing_ok=True)
                except OSError:
                    continue
            elif _has_committed_transcript_for_job(
                conn,
                doc.get("job_id"),
                cid,
                expected_sha=expected_sha,
                expected_bytes=expected_bytes,
            ):
                continue
            with contextlib.suppress(OSError):
                marker_path.unlink(missing_ok=True)
            reconciled += 1
        else:
            if _has_committed_transcript_for_job(
                conn,
                doc.get("job_id"),
                cid,
                expected_sha=expected_sha,
                expected_bytes=expected_bytes,
            ):
                continue
            with contextlib.suppress(OSError):
                marker_path.unlink(missing_ok=True)
            reconciled += 1
    return reconciled


def _library_relative(root: Path, path: Path) -> str | None:
    """库根相对 POSIX 路径；不在库根内 → None（库外文件无行可消解）。"""
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None


# ------------------------------------------------- 旧 cache 疑似长期媒体清单


def dry_run_long_lived_cache_media(
    conn: sqlite3.Connection, library_root: str | Path
) -> list[CacheMediaItem]:
    """列出仍滞留在 cache 域的媒体 artifacts（只读，dry-run）。

    「疑似长期」判据：artifacts 行 kind ∈ {video_cache, audio} 且 path
    指向 ``cache/`` 域且盘上文件仍存在（cache 本应是临时区）。**不猜
    用户意图、不自动资产化、零写入**——明确选择后的资产化走
    settle_media_retention / 维护入口（T17）。按 resource_id、path 排序
    保证输出确定。
    """
    root = Path(library_root)
    now = time.time()
    rows = conn.execute(
        "SELECT a.path AS path, a.kind AS kind, a.mime AS mime, a.bytes AS nbytes, "
        "a.sha256 AS sha256, c.resource_id AS resource_id, a.capture_id AS capture_id "
        "FROM artifacts a JOIN captures c ON c.capture_id = a.capture_id "
        "WHERE a.kind IN (?, ?) AND a.path LIKE ? "
        "ORDER BY c.resource_id, a.path",
        (KIND_VIDEO_CACHE, KIND_AUDIO, f"{CACHE_PATH_PREFIX}%"),
    ).fetchall()
    items: list[CacheMediaItem] = []
    for row in rows:
        candidate = root / row["path"]
        try:
            stat = candidate.stat()
        except OSError:
            continue  # 盘上不存在 → 无可决策实体，不列
        items.append(
            CacheMediaItem(
                resource_id=row["resource_id"],
                capture_id=row["capture_id"],
                kind=row["kind"],
                path=row["path"],
                mime=row["mime"],
                bytes=row["nbytes"],
                sha256=row["sha256"],
                age_days=max(0.0, (now - stat.st_mtime) / 86400.0),
            )
        )
    return items
