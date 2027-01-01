"""既有 web-clips 文章回填登记器（任务卡 P1-T8 + 阶段门禁 G1-4）。

把 ``<library_root>/articles/`` 下的既有文章**登记**进 catalog.sqlite：
每篇一个 ``metadata_only`` + ``source_text`` capture（任务卡字面：
coverage_mode='metadata_only'、coverage_complete=1、missing='[]'），
标题与正文段落写入 documents 表（G1-4：``clipctl search`` LIKE 回退
必须能命中既有文章标题/正文；FTS 触发器是 P3-1，本卡不做）。

铁律（任务卡纪律）：**只登记，绝不写/改/移/删库根任何文件**——对文章
与快照只读并核算字节数及摘要，不复制、不落新文件。真实回填执行
发生在阶段出口门禁（G1-4）；本模块交付代码 + 离线单测。

事务口径：单事务每篇一提交——一篇失败只回滚本篇，已登记的前几篇不受
影响；失败如实进 BackfillReport.failures（脱敏类别），绝不包装成成功。
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from siftark.backfill.parse import ArticleMeta, ParseFailure, parse_article
from siftark.file_hash import sha256_and_size
from siftark.identity import IdentityError
from siftark.identity import parse as parse_url_identity
from siftark.jobs import new_ulid

__all__ = [
    "ADAPTER",
    "ADAPTER_REVISION",
    "COVERAGE_MODE",
    "BackfillReport",
    "RegisteredArticle",
    "backfill_articles",
]

ADAPTER = "backfill"
ADAPTER_REVISION = "p1-t8"
COVERAGE_MODE = "metadata_only"
#: 任务卡字面：既有文章一律按 article 登记
CONTENT_TYPE = "article"
#: 既有文章本体 artifact（kind=source_text）
SOURCE_MIME = "text/markdown"
#: 快照 webp artifact（真实管道是 cwebp 输出）
SNAPSHOT_MIME = "image/webp"

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


@dataclass(frozen=True)
class RegisteredArticle:
    """一篇成功登记的文章：文件名 + 新建的 resource/capture 主键。"""

    filename: str
    resource_id: str
    capture_id: str


@dataclass(frozen=True)
class BackfillReport:
    """整批回填结果（失败与跳过分开如实上报）。"""

    registered: tuple[RegisteredArticle, ...]
    failures: tuple[ParseFailure, ...]
    #: dedup_key 命中既有资源而被跳过的文章，每项为 ``文件名:已有 resource_id``
    skipped: tuple[str, ...]


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _leading_date(raw: str | None) -> str | None:
    """提取首个 YYYY-MM-DD（``2026-05-21（最后回复 2026-09-19）`` → ``2026-05-21``）。

    无日期头时返回原串（TEXT 列宽容收存，不丢弃用户注记；raw 为 None
    则 None）。
    """
    if not raw:
        return None
    matched = _DATE_RE.search(raw)
    return matched.group(0) if matched else raw


def _snapshot_rel_path(articles_dir: PurePosixPath, snapshot_path: str | None) -> str | None:
    """文章内快照路径（相对文章文件，如 ``../assets/<slug>/x.webp``）→ 库根相对 POSIX 路径。

    解析逃出库根（``..`` 打头）→ None（不可解析，不登记 screenshot）。
    """
    if not snapshot_path:
        return None
    joined = posixpath.normpath(posixpath.join(articles_dir.as_posix(), snapshot_path))
    return None if joined.startswith("..") else joined


def _insert_article(
    conn: sqlite3.Connection,
    *,
    filename: str,
    meta: ArticleMeta,
    rel_path: str,
    raw: bytes,
    platform: str,
    native_id: str,
    part_id: str | None,
    library_root: Path,
    section: PurePosixPath,
    manage_tx: bool = True,
) -> RegisteredArticle:
    """单事务写入一篇：resources + captures + artifacts + documents。

    任何异常整体回滚本篇并向上抛（已提交的其他篇不受影响）。快照只读
    现算（bytes/sha256），绝不复制文件；快照文件不存在 → 无 screenshot
    artifact 行（宽容，不是失败）。
    """
    snapshot_rel = _snapshot_rel_path(section, meta.snapshot_path)
    snapshot_file: Path | None = None
    if snapshot_rel is not None:
        candidate = library_root / PurePosixPath(snapshot_rel)
        snapshot_file = candidate if candidate.is_file() else None

    resource_id = new_ulid()
    capture_id = new_ulid()
    captured_at = _leading_date(meta.archived_date) or _utc_now_iso()
    published_at = _leading_date(meta.published_raw)

    if manage_tx:
        if conn.in_transaction:
            msg = "连接已有未决事务；先 COMMIT/ROLLBACK 再执行回填登记"
            raise RuntimeError(msg)
        conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title, author) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (resource_id, platform, native_id, part_id, CONTENT_TYPE, meta.title, meta.author),
        )
        conn.execute(
            "INSERT INTO captures "
            "(capture_id, resource_id, submitted_url, resolved_page_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, published_at, dir) "
            "VALUES (?, ?, ?, NULL, ?, 'public', ?, ?, ?, 1, '[]', ?, ?)",
            (
                capture_id,
                resource_id,
                meta.url,
                captured_at,
                ADAPTER,
                ADAPTER_REVISION,
                COVERAGE_MODE,
                published_at,
                rel_path,
            ),
        )
        source_digest = hashlib.sha256(raw).hexdigest()
        conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'source_text', ?, ?, ?, ?)",
            (new_ulid(), capture_id, rel_path, SOURCE_MIME, len(raw), source_digest),
        )
        if snapshot_file is not None:
            digest, nbytes = sha256_and_size(snapshot_file)
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, 'screenshot', ?, ?, ?, ?)",
                (
                    new_ulid(),
                    capture_id,
                    snapshot_rel,
                    SNAPSHOT_MIME,
                    nbytes,
                    digest,
                ),
            )
        # documents：标题一行 ord=0，之后每段落一行 ord 递增（LIKE 命中的
        # 检索单元；文章无时间轴，start_ms/end_ms 一律 NULL）
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES (?, ?, 0, NULL, NULL, ?)",
            (new_ulid(), capture_id, meta.title),
        )
        for order, paragraph in enumerate(meta.paragraphs, start=1):
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, ?, NULL, NULL, ?)",
                (new_ulid(), capture_id, order, paragraph),
            )
        if manage_tx:
            conn.commit()
    except BaseException:
        if manage_tx:
            conn.rollback()
        raise
    return RegisteredArticle(filename=filename, resource_id=resource_id, capture_id=capture_id)


def backfill_articles(
    conn: sqlite3.Connection,
    library_root: Path,
    *,
    articles_dir: str = "articles",
) -> BackfillReport:
    """把既有文章逐篇登记进 catalog（单事务每篇一提交，互不牵连）。

    - 只按文件名排序确定性处理 ``<library_root>/<articles_dir>/*.md``
      （不递归、不碰其他文件；目录不存在 → 空报告）；
    - 逐篇：只读文件 → parse → 无 URL 记 failure；有 URL →
      ``identity.parse``（短链/解析失败记 failure，不猜）；
    - dedup_key 查 resources：已存在 → skipped（文件名+已有 resource_id，
      幂等重跑零新增）；不存在 → resources + captures + artifacts +
      documents 四表登记；
    - 全程只读文章和快照文件。
    """
    root = Path(library_root)
    section = PurePosixPath(articles_dir)
    folder = root / section
    files = sorted(folder.glob("*.md")) if folder.is_dir() else []

    registered: list[RegisteredArticle] = []
    failures: list[ParseFailure] = []
    skipped: list[str] = []

    for path in files:
        filename = path.name
        rel_path = (section / filename).as_posix()
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            failures.append(ParseFailure(filename, "unparseable"))
            continue

        parsed = parse_article(text, filename)
        if isinstance(parsed, ParseFailure):
            failures.append(parsed)
            continue
        meta = parsed
        url = meta.url
        if url is None:
            # parse_article 已保证有 URL 才返回 ArticleMeta；此处防御
            # 外部直接构造的 ArticleMeta。
            failures.append(ParseFailure(filename, "no_url"))
            continue
        try:
            identity = parse_url_identity(url)
        except IdentityError:
            # 短链未展开/身份解析不出：如实记 failure，不猜（任务卡纪律）
            failures.append(ParseFailure(filename, "unparseable"))
            continue
        platform, native_id, part_id = identity.identity.dedup_key()

        owns_tx = not conn.in_transaction
        if owns_tx:
            conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT resource_id FROM resources "
                "WHERE platform=? AND native_id=? AND part_id IS ?",
                (platform, native_id, part_id),
            ).fetchone()
            if existing is not None:
                if owns_tx:
                    conn.rollback()
                skipped.append(f"{filename}:{existing['resource_id']}")
                continue

            item = _insert_article(
                conn,
                filename=filename,
                meta=meta,
                rel_path=rel_path,
                raw=raw,
                platform=platform,
                native_id=native_id,
                part_id=part_id,
                library_root=root,
                section=section,
                manage_tx=False,
            )
            if owns_tx:
                conn.commit()
        except sqlite3.IntegrityError:
            if owns_tx:
                conn.rollback()
            existing = conn.execute(
                "SELECT resource_id FROM resources "
                "WHERE platform=? AND native_id=? AND part_id IS ?",
                (platform, native_id, part_id),
            ).fetchone()
            if existing is not None:
                skipped.append(f"{filename}:{existing['resource_id']}")
                continue
            raise
        except BaseException:
            if owns_tx:
                conn.rollback()
            raise
        registered.append(item)
    return BackfillReport(
        registered=tuple(registered), failures=tuple(failures), skipped=tuple(skipped)
    )
