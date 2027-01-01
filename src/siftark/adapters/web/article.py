"""Store a full-text web article and its extraction, including Weixin articles."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

from siftark.adapters.web.extract import ExtractedArticle
from siftark.adapters.web.images import ImageOutcome
from siftark.extract.result import ExtractResult
from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import CaptureWriter

COVERAGE_FULL_TEXT = "full_text"


def sanitize_submitted_url(url: str) -> str:
    """Strip URL userinfo and sensitive query parameters before persisting submitted_url."""
    from urllib.parse import parse_qsl, unquote, urlencode

    from siftark.export.public_text import contains_credentials
    from siftark.identity.normalize import is_tracking_param

    sensitive_keys = frozenset(
        {
            "xsec_token",
            "token",
            "access_token",
            "access-token",
            "refresh_token",
            "refresh-token",
            "api_key",
            "api-key",
            "apikey",
            "access_key",
            "access-key",
            "private_key",
            "private-key",
            "secret",
            "password",
            "passwd",
            "cookie",
            "sessdata",
            "pass_ticket",
            "__biz",
            "chksm",
            "signature",
            "session_id",
            "sessionid",
            "authorization",
        }
    )
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = parts.netloc
    changed = False
    if parts.username is not None or parts.password is not None:
        netloc = f"{host}:{port}" if port is not None else host
        changed = True
    query = parts.query
    if query:
        kept: list[tuple[str, str]] = []
        q_changed = False
        for k, v in parse_qsl(query, keep_blank_values=True):
            dk = unquote(k)
            dk2 = unquote(dk)
            dv = unquote(v)
            dv2 = unquote(dv)
            if (
                is_tracking_param(k)
                or k.strip().lower() in sensitive_keys
                or dk.strip().lower() in sensitive_keys
                or dk2.strip().lower() in sensitive_keys
                or contains_credentials(f"{k}={v}")
                or contains_credentials(f"{dk}={dv}")
                or contains_credentials(f"{dk2}={dv2}")
            ):
                q_changed = True
                continue
            kept.append((k, v))
        if q_changed:
            query = urlencode(kept, doseq=True)
            changed = True
    if not changed:
        return url
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _yaml_scalar(value: str | None) -> str:
    """frontmatter 标量：统一双引号形态（转义 \\ 与 "），None → null。"""
    if value is None:
        return "null"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


def manifest_published_at(raw: str | None) -> str | None:
    """manifest.published_at 只收带时区的 ISO-8601；其余原样留给 frontmatter。

    不猜时区：无时区的日期宁可不进 manifest（schema 会拒绝），也不虚构。
    """
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return raw


def article_source_text(
    article: ExtractedArticle, source_url: str, archived_at: str, body_md: str
) -> str:
    """source-text.md = frontmatter（标题/作者/发布日期/原链/归档时间）+ 全文。

    结构上兼容 web-clips A 类模板的「全文归档」节：元数据在前、完整正文
    在后，不生成假要点（AI 摘要是 P2-S1 的职责）。
    """
    frontmatter = "\n".join(
        [
            "---",
            f"title: {_yaml_scalar(article.title or None)}",
            f"author: {_yaml_scalar(article.author)}",
            f"published_at: {_yaml_scalar(article.published_at)}",
            f"source_url: {_yaml_scalar(source_url)}",
            f"archived_at: {_yaml_scalar(archived_at)}",
            "---",
        ]
    )
    return f"{frontmatter}\n\n{body_md.strip()}\n"


def missing_images(outcomes: list[ImageOutcome]) -> list[str]:
    """图片失败 → missing 条目（序号 + 脱敏原因；绝不带 URL，防签名参数泄漏）。"""
    return [
        f"image_{index}:{outcome.reason}"
        for index, outcome in enumerate(outcomes, start=1)
        if outcome.status != "saved"
    ]


def register_article_capture(
    conn: sqlite3.Connection,
    *,
    adapter: str,
    job_id: str | None,
    resource_id: str,
    capture_id: str,
    submitted_url: str,
    resolved_page_url: str | None,
    captured_at: str,
    published_at: str | None,
    adapter_revision: str,
    coverage_complete: bool,
    missing: list[str],
    capture_rel_dir: str,
    writer: CaptureWriter,
    article: ExtractedArticle,
    doc_result: ExtractResult,
    access_state: str = "public",
    coverage_mode: str = COVERAGE_FULL_TEXT,
) -> int:
    """Register capture, artifacts, text and job link in one transaction."""
    from siftark.service.indexing import write_blocks

    owns_transaction = not conn.in_transaction
    try:
        if owns_transaction:
            conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
            "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
            "coverage_complete, missing, published_at, dir) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                capture_id,
                resource_id,
                submitted_url,
                resolved_page_url,
                captured_at,
                access_state,
                adapter,
                adapter_revision,
                coverage_mode,
                1 if coverage_complete else 0,
                json.dumps(missing, ensure_ascii=False),
                published_at,
                capture_rel_dir,
            ),
        )
        for record in writer.artifacts:
            conn.execute(
                "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    new_ulid(),
                    capture_id,
                    record.kind,
                    record.path,
                    record.mime,
                    record.bytes,
                    record.sha256,
                ),
            )
        # 检索单元：结构块落 extraction 派生集合（R03-T04/T07：标题/列表/
        # 代码/表格行全进 documents；readability markdown 仍为隔离原件）
        # Both article adapters historically share this persisted derivation basis.
        stats = write_blocks(conn, capture_id, doc_result.blocks, basis="extract-v1:web")
        # 回填规则：title/author 只在当前为空时写（不覆盖已有值）；
        # content_type 仅 unknown → article（已定型的不动）
        conn.execute(
            "UPDATE resources SET title=COALESCE(title, ?), author=COALESCE(author, ?), "
            "content_type=CASE WHEN content_type='unknown' THEN 'article' "
            "ELSE content_type END WHERE resource_id=?",
            (article.title or None, article.author, resource_id),
        )
        if job_id is not None:
            conn.execute(
                "UPDATE jobs SET capture_id=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') "
                "WHERE job_id=?",
                (capture_id, job_id),
            )
        if owns_transaction:
            conn.commit()
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    return stats.written + stats.reused
