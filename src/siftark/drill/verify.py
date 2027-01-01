"""离线打开验证与派生索引重建（任务卡 P1-T12，核验报告 §11.4）。

对**恢复出来的库根**（不在原库上跑）做两件事：

- :func:`rebuild_index`：模拟「删除派生索引后重建」——docs_fts 是
  content='documents' 的外部内容 FTS5 表，``INSERT ... VALUES('rebuild')``
  从 documents 全量重建；随后校验 integrity / user_version / 行数一致
  / trigram 匹配探针（探针词 ≥3 字：trigram 对 <3 字词静默 0 行）。
- :func:`verify_offline`：离线打开恢复库并核对——四表计数、LIKE 检索
  探针（G1-4 同源逻辑，裸 SQL 更独立）、resource 级 manifest 抽检
  （schema 复用 objects.manifest.validate_manifest + 文件存在性 +
  sha256 抽验前 10 个）、artifacts 全量 path 文件存在性。

artifacts.path 两种语义（读 backfill/register.py 与 objects/writer.py
确认）：以 ``captures/`` 开头 = 资料包型，相对 ``objects/<rid>/``；
否则 = 回填型，相对库根。files_present_ok 按此分别解析。

错误脱敏：errors 只进失败类别与内部相对路径（ULID/文件名，非凭证）；
ManifestInvalid 的消息本身由 objects.manifest 保证只含字段路径与类别。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from siftark.catalog import connect, current_version
from siftark.catalog import schema as catalog_schema
from siftark.file_hash import sha256_and_size
from siftark.objects.manifest import ManifestInvalid, validate_manifest

__all__ = [
    "DrillError",
    "ManifestCheck",
    "RebuildReport",
    "VerifyReport",
    "rebuild_index",
    "verify_offline",
]

#: 代码已知最新 user_version（schema.MIGRATIONS 注册表顶格版本）
_KNOWN_LATEST_VERSION = max(catalog_schema.MIGRATIONS)

#: manifest 抽检上限：sha256 逐字节重算，大库只抽前 N 个 artifact
_MANIFEST_SPOT_CHECK_LIMIT = 10

#: files_present 检查中记入 errors 的缺失路径上限（防错误串无限膨胀）
_MAX_MISSING_IN_ERRORS = 5

#: trigram 探针词长度（<3 字 trigram 静默 0 行，探针无意义）
_FTS_PROBE_CHARS = 3


class DrillError(RuntimeError):
    """演练硬校验失败（rebuild 行数不符、FTS 探针未命中、user_version 越界）。"""


@dataclass(frozen=True, slots=True)
class RebuildReport:
    """一次索引重建的结果（docs_fts 外部内容表行数前后对比）。"""

    fts_rows_before: int
    fts_rows_after: int
    integrity_ok: bool


@dataclass(frozen=True, slots=True)
class ManifestCheck:
    """单个 ``objects/<rid>/manifest.json`` 的抽检结果（errors 为脱敏类别）。"""

    resource_id: str
    ok: bool
    artifacts_checked: int
    errors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VerifyReport:
    """离线打开验证结果（零资源空库 = 各计数 0 + catalog_ok=True，不算失败）。"""

    catalog_ok: bool
    resources_n: int
    captures_n: int
    artifacts_n: int
    documents_n: int
    search_probe_ok: bool
    manifest_checks: tuple[ManifestCheck, ...]
    files_present_ok: bool
    errors: tuple[str, ...]
    notes: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# rebuild_index
# ---------------------------------------------------------------------------


def _fts_match_probe(conn: sqlite3.Connection) -> None:
    """rebuild 后必须真能查到：任取一行文本的 ≥3 字子串做 trigram MATCH。

    documents 为空（或可用文本不足 3 字）时无探针意义，直接通过。
    未命中 → DrillError（索引重建失败的最直接证据；COUNT 对外部内容表
    读的是 content 行，无法单独证明索引已填充，必须靠 MATCH 探针）。
    """
    row = conn.execute("SELECT text FROM documents LIMIT 1").fetchone()
    if row is None:
        return
    text = row["text"]
    if len(text) < _FTS_PROBE_CHARS:
        return
    phrase = '"' + text[:_FTS_PROBE_CHARS].replace('"', '""') + '"'
    hit = conn.execute(
        "SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?", (phrase,)
    ).fetchone()[0]
    if hit < 1:
        raise DrillError("rebuild 后 trigram 匹配探针未命中（索引可能未真正重建）")


def rebuild_index(root: Path) -> RebuildReport:
    """在恢复库上重建 docs_fts 并做硬校验，失败如实 raise/记 False。

    步骤：connect → ``PRAGMA integrity_check``（须 'ok'）→ user_version
    校验（0 空库，或 1..代码已知最新）→ 行数前后对比（rebuild 后应 =
    documents 行数）→ trigram 匹配探针。integrity 不过时跳过 rebuild、
    integrity_ok=False 返回（run_drill 记失败步骤）；行数不符 / 探针未
    命中 / user_version 越界 raise DrillError。
    """
    root = Path(root)
    catalog = root / "catalog.sqlite"
    if not catalog.is_file():
        raise DrillError(f"catalog.sqlite 不存在: {root}")

    conn = connect(catalog)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        integrity_ok = integrity == "ok"

        version = current_version(conn)
        if not (version == 0 or 1 <= version <= _KNOWN_LATEST_VERSION):
            raise DrillError(
                f"user_version={version} 越界（合法：0 空库或 1..{_KNOWN_LATEST_VERSION}）"
            )

        before = conn.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0]
        after = before
        if integrity_ok:
            conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
            # rebuild 是普通写语句：必须提交，否则连接关闭时整体回滚（测试抓出）
            conn.commit()
            documents_n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            after = conn.execute("SELECT COUNT(*) FROM docs_fts").fetchone()[0]
            if after != documents_n:
                raise DrillError(
                    f"rebuild 后 docs_fts 行数 {after} != documents 行数 {documents_n}"
                )
            _fts_match_probe(conn)
        return RebuildReport(
            fts_rows_before=before, fts_rows_after=after, integrity_ok=integrity_ok
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# verify_offline
# ---------------------------------------------------------------------------


def _like_probe(conn: sqlite3.Connection) -> bool:
    """documents 任取一行文本的 ≥2 字子串，裸 SQL LIKE 应命中（G1-4 同源）。

    documents 为空 → True（零资源空库不算失败）。
    """
    row = conn.execute("SELECT text FROM documents LIMIT 1").fetchone()
    if row is None:
        return True
    text = row["text"]
    probe = text[:3]
    escaped = probe.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    hit = conn.execute(
        "SELECT COUNT(*) FROM documents WHERE text LIKE ? ESCAPE '\\'", (f"%{escaped}%",)
    ).fetchone()[0]
    return hit >= 1


def _resolve_artifact_path(root: Path, path: str, resource_id: str) -> Path:
    """artifacts.path 两种语义的分别解析（T6/T7 资料包型 vs T8 回填型）。

    ``captures/`` 开头 → 相对 ``objects/<rid>/``；否则 → 相对库根
    （backfill/register.py 写 articles/… 与 assets/…，objects/writer.py
    写 captures/<cid>/…，二者即全部现存写入口）。
    """
    if path.startswith("captures/"):
        return root / "objects" / resource_id / path
    return root / path


_CACHE_KIND = "video_cache"


def _missing_artifact_files(conn: sqlite3.Connection, root: Path) -> tuple[list[str], list[str]]:
    """artifacts 表 path 文件在位检查，返回 (硬缺失, 临时区缺失注记)。

    cache 域降级（2026-10-05 全量演练发现）：kind='video_cache' 的行指向
    cache/media/ 临时区——备份按政策排除 cache（T12 设计），media_retention
    本就允许清理，该域缺失属预期而非库损坏，只注记不计硬缺失。
    objects/ 与回填型仍严格（硬缺失 → files_present_ok=False）。
    """
    rows = conn.execute(
        "SELECT a.path AS path, a.kind AS kind, c.resource_id AS resource_id FROM artifacts a JOIN captures c ON a.capture_id = c.capture_id"  # noqa: E501 — 内联字面量（安全扫描器要求，语句为纯常量）
    ).fetchall()
    missing: list[str] = []
    cache_note: list[str] = []
    for row in rows:
        candidate = _resolve_artifact_path(root, row["path"], row["resource_id"])
        if row["kind"] == _CACHE_KIND:
            # video_cache 指向 cache 临时域：缺失只注记，不计硬缺失
            if not candidate.is_file():
                cache_note.append(row["path"])
            continue
        if not candidate.is_file():
            missing.append(row["path"])
    return missing, cache_note


def _check_manifests(root: Path) -> list[ManifestCheck]:
    """对每个 ``objects/<rid>/manifest.json``（若有）抽检并汇总结果。"""
    objects_root = root / "objects"
    if not objects_root.is_dir():
        return []
    results: list[ManifestCheck] = []
    for rdir in sorted(objects_root.iterdir(), key=lambda p: p.name):
        mpath = rdir / "manifest.json"
        if not (rdir.is_dir() and not rdir.is_symlink() and mpath.is_file()):
            continue
        try:
            obj = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            results.append(
                ManifestCheck(rdir.name, False, 0, ("manifest_unreadable",))
            )
            continue
        errors: list[str] = []
        schema_ok = False
        try:
            validate_manifest(obj)
            schema_ok = True
        except ManifestInvalid as exc:
            # objects.manifest 保证消息只含字段路径与失败类别，不含字段值
            errors.append(f"manifest_invalid: {exc}")
        checked = 0
        if schema_ok and isinstance(obj, dict):
            artifacts = obj.get("artifacts") or []
            for artifact in artifacts[:_MANIFEST_SPOT_CHECK_LIMIT]:
                target = rdir / str(artifact["path"])
                if not target.is_file():
                    errors.append(f"artifact_missing: {artifact['path']}")
                    continue
                digest, size = sha256_and_size(target)
                checked += 1
                if size != artifact["bytes"] or digest != artifact["sha256"]:
                    errors.append(f"sha256_mismatch: {artifact['path']}")
        results.append(
            ManifestCheck(rdir.name, not errors, checked, tuple(errors))
        )
    return results


def verify_offline(root: Path) -> VerifyReport:
    """离线打开恢复库验证（打开 catalog → 计数 → 检索探针 → 文件/manifest 核对）。

    任何阶段失败都收进 errors（脱敏类别）如实返回，绝不包装成成功；
    catalog 打不开时四计数 0、全部 False。
    """
    root = Path(root)
    catalog = root / "catalog.sqlite"
    if not catalog.is_file():
        return VerifyReport(
            catalog_ok=False,
            resources_n=0,
            captures_n=0,
            artifacts_n=0,
            documents_n=0,
            search_probe_ok=False,
            manifest_checks=(),
            files_present_ok=False,
            errors=("catalog_missing",),
        )

    errors: list[str] = []
    notes: tuple[str, ...] = ()
    catalog_ok = False
    resources_n = captures_n = artifacts_n = documents_n = 0
    search_probe_ok = False
    files_present_ok = False
    manifest_checks: tuple[ManifestCheck, ...] = ()

    try:
        conn = connect(catalog)
    except sqlite3.Error as exc:
        return VerifyReport(
            False, 0, 0, 0, 0, False, (), False, (f"catalog_open_failed:{type(exc).__name__}",)
        )

    try:
        resources_n = conn.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
        captures_n = conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0]
        artifacts_n = conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
        documents_n = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        catalog_ok = True

        search_probe_ok = _like_probe(conn)

        missing, cache_note = _missing_artifact_files(conn, root)
        files_present_ok = not missing
        errors.extend(f"artifact_file_missing:{path}" for path in missing[:_MAX_MISSING_IN_ERRORS])
        if len(missing) > _MAX_MISSING_IN_ERRORS:
            errors.append(f"artifact_file_missing:+{len(missing) - _MAX_MISSING_IN_ERRORS} more")
        # cache 临时域缺失：如实注记进 notes（不计失败、不进 errors）
        # ——备份按政策不含 cache（T12），video_cache 属可清理临时域
        notes = tuple(
            f"cache_media_not_in_backup:{path}" for path in cache_note[:_MAX_MISSING_IN_ERRORS]
        )

        manifest_checks = tuple(_check_manifests(root))
    except sqlite3.DatabaseError as exc:
        errors.append(f"catalog_query_failed:{type(exc).__name__}")
    finally:
        conn.close()

    return VerifyReport(
        catalog_ok=catalog_ok,
        resources_n=resources_n,
        captures_n=captures_n,
        artifacts_n=artifacts_n,
        documents_n=documents_n,
        search_probe_ok=search_probe_ok,
        manifest_checks=manifest_checks,
        files_present_ok=files_present_ok,
        errors=tuple(errors),
        notes=notes,
    )
