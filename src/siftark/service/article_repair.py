"""Rebuild article text or backfill missing lazy-loaded images from immutable HTML.

Never overwrites historical captures, notes, summaries, or reading progress;
never triggers paid AI summary/translation/ASR/vision jobs.
"""

from __future__ import annotations

import dataclasses
import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx

from siftark import __version__
from siftark.adapters.web.article import (
    COVERAGE_FULL_TEXT,
    article_source_text,
    manifest_published_at,
    missing_images,
    register_article_capture,
)
from siftark.adapters.web.extract import extract_article
from siftark.adapters.web.images import images_manifest_entries, localize_images
from siftark.extract import extract_content_html
from siftark.jobs import new_ulid
from siftark.jobs.queue import active_summary_job
from siftark.objects.layout import reject_symlinked_ancestors
from siftark.objects.writer import CaptureWriter
from siftark.policy import NetworkGuard, PolicyEngine
from siftark.service.backup import browser_write_window
from siftark.service.capture_journal import (
    IMAGE_REPAIR_PENDING_DIR,
    recover_pending_journal,
    write_pending_journal,
)
from siftark.service.image_admission import admit_displayable_image
from siftark.service.image_archive import ImageArchive
from siftark.service.stages import register_stage_jobs

__all__ = [
    "ImageRepairOutcome",
    "ImageRepairPreview",
    "preview_image_repair",
    "repair_article_images",
    "repair_saved_mp",
    "saved_mp_blocks",
]

_MAX_REPAIR_IMAGE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ImageRepairPreview:
    resource_id: str
    capture_id: str | None
    platform: str
    discovered_images: int
    saved_images: int
    missing_images: int
    can_repair: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ImageRepairOutcome:
    resource_id: str
    previous_capture_id: str | None
    new_capture_id: str | None
    status: str  # "repaired" | "no_gain" | "skipped" | "rejected"
    prev_images: int
    saved_images: int
    failed_images: int
    message: str


def _repair_plugin_for(platform: str):
    from siftark.plugins import get_platform_plugin

    plugin = get_platform_plugin(platform)
    if plugin is not None and plugin.repair_saved_html is not None:
        return plugin
    return None


def saved_mp_blocks(conn, root: Path, capture_id: str):
    from siftark.extract import extract_content_html
    from siftark.service.capture_select import resolve_artifact_path

    row = conn.execute(
        "SELECT c.resource_id,c.resolved_page_url,a.path,a.sha256,a.bytes,r.platform "
        "FROM captures c JOIN resources r ON r.resource_id=c.resource_id "
        "JOIN artifacts a ON a.capture_id=c.capture_id "
        "WHERE c.capture_id=? AND a.kind='source_html' "
        "ORDER BY a.created_at DESC,a.artifact_id DESC LIMIT 1",
        (capture_id,),
    ).fetchone()
    if row is None:
        return None
    plugin = _repair_plugin_for(row[5])
    if plugin is None or plugin.repair_saved_html is None:
        return None
    path = resolve_artifact_path(root, row[0], row[2])
    data = path.read_bytes()
    if len(data) != row[4] or hashlib.sha256(data).hexdigest() != row[3]:
        raise ValueError("保存的 HTML 未通过完整性检查，未改动正文。")
    html = data.decode("utf-8")
    article = plugin.repair_saved_html(html, row[1] or "", mode="extract")
    result = extract_content_html(article.content_html)
    if not result.blocks or result.truncated:
        raise ValueError("保存的正文无法完整提取，未改动已有段落。")
    return result


def repair_saved_mp(conn, root: Path, capture_id: str) -> bool:
    from siftark.service.indexing import write_blocks
    from siftark.service.stages import register_stage_jobs

    result = saved_mp_blocks(conn, root, capture_id)
    if result is None:
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        if active_summary_job(conn, capture_id) is not None:
            conn.rollback()
            return False
        stats = write_blocks(
            conn, capture_id, result.blocks, origins=("source",), basis="weixin-mp-container-v2"
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    if not stats.no_op:
        rid = conn.execute(
            "SELECT resource_id FROM captures WHERE capture_id=?", (capture_id,)
        ).fetchone()[0]
        register_stage_jobs(conn, rid, capture_id, kinds=("index",))
    return not stats.no_op


def _load_target_capture(
    conn: sqlite3.Connection, root: Path, resource_id: str, capture_id: str | None
) -> tuple[sqlite3.Row | None, str | None, str | None]:
    """Return (row, html_text, error_reason) with strict SHA-256 verification."""
    from siftark.service.capture_select import resolve_artifact_path

    if capture_id:
        row = conn.execute(
            """SELECT r.resource_id, r.platform, r.native_id, r.content_type,
                      s.removed_at, c.capture_id, c.submitted_url, c.resolved_page_url,
                      c.published_at, c.access_state, c.missing AS prev_missing,
                      (SELECT COUNT(*) FROM artifacts h
                       WHERE h.capture_id=c.capture_id AND h.kind='source_html') AS html_count,
                      (SELECT COUNT(*) FROM artifacts img
                       WHERE img.capture_id=c.capture_id AND img.kind='image') AS saved_images,
                      (SELECT COALESCE(SUM(length(d.text)), 0) FROM documents d
                       WHERE d.capture_id=c.capture_id
                         AND COALESCE(d.origin, 'source')='source') AS text_len,
                      a.path AS html_path, a.sha256 AS html_sha256, a.bytes AS html_bytes
               FROM resources r
               LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id
               JOIN captures c ON c.resource_id=r.resource_id AND c.capture_id=?
               LEFT JOIN artifacts a ON a.capture_id=c.capture_id AND a.kind='source_html'
               WHERE r.resource_id=?
               ORDER BY a.created_at DESC, a.artifact_id DESC LIMIT 1""",
            (capture_id, resource_id),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT r.resource_id, r.platform, r.native_id, r.content_type,
                      s.removed_at, c.capture_id, c.submitted_url, c.resolved_page_url,
                      c.published_at, c.access_state, c.missing AS prev_missing,
                      (SELECT COUNT(*) FROM artifacts h
                       WHERE h.capture_id=c.capture_id AND h.kind='source_html') AS html_count,
                      (SELECT COUNT(*) FROM artifacts img
                       WHERE img.capture_id=c.capture_id AND img.kind='image') AS saved_images,
                      (SELECT COALESCE(SUM(length(d.text)), 0) FROM documents d
                       WHERE d.capture_id=c.capture_id
                         AND COALESCE(d.origin, 'source')='source') AS text_len,
                      a.path AS html_path, a.sha256 AS html_sha256, a.bytes AS html_bytes
               FROM resources r
               LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id
               JOIN captures c ON c.resource_id=r.resource_id
               LEFT JOIN artifacts a ON a.capture_id=c.capture_id AND a.kind='source_html'
               WHERE r.resource_id=?
               ORDER BY c.captured_at DESC, c.capture_id DESC, a.created_at DESC LIMIT 1""",
            (resource_id,),
        ).fetchone()
    if row is None:
        return None, None, "not_found"
    if row["removed_at"]:
        return row, None, "removed"
    if row["platform"] != "web" and _repair_plugin_for(row["platform"]) is None:
        return row, None, "unsupported_platform"
    if int(row["html_count"]) > 1:
        return row, None, "multi_view_unsupported"
    if not row["html_path"]:
        return row, None, "no_source_html"
    try:
        html_file = resolve_artifact_path(root, resource_id, row["html_path"])
        data = html_file.read_bytes()
    except (OSError, ValueError):
        return row, None, "html_unreadable"
    if len(data) != row["html_bytes"] or hashlib.sha256(data).hexdigest() != row["html_sha256"]:
        return row, None, "html_integrity_failed"
    try:
        return row, data.decode("utf-8"), None
    except UnicodeDecodeError:
        return row, None, "html_decode_failed"


def _extract_article_for_row(row: sqlite3.Row, html: str):
    base_url = row["resolved_page_url"] or row["submitted_url"] or ""
    if row["platform"] == "web":
        return extract_article(html, base_url), base_url
    plugin = _repair_plugin_for(row["platform"])
    if plugin is None or plugin.repair_saved_html is None:
        raise ValueError("unsupported_platform")
    return plugin.repair_saved_html(html, base_url, mode="extract"), base_url


def _html_raw_image_urls_by_prov(html: str, base_url: str) -> dict[str, set[str]]:
    """Collect raw image URLs from HTML ``<img>`` / ``<source>`` attributes keyed by provenance."""
    from urllib.parse import urljoin

    from lxml import etree
    from lxml import html as lxml_html

    from siftark.adapters.web.image_sources import _is_placeholder
    from siftark.adapters.web.images import safe_provenance_url

    if not html or not html.strip():
        return {}
    try:
        tree = lxml_html.fromstring(html)
    except (etree.ParserError, ValueError):
        return {}

    by_prov: dict[str, set[str]] = {}

    def _record(candidate: str) -> None:
        raw = candidate.strip()
        if not raw or _is_placeholder(raw):
            return
        resolved = urljoin(base_url, raw) if base_url else raw
        if not resolved.lower().startswith(("http://", "https://")):
            return
        pk = safe_provenance_url(resolved)
        if pk:
            by_prov.setdefault(pk, set()).add(resolved)

    for el in tree.xpath("//img | //source"):
        if not hasattr(el, "attrib"):
            continue
        for srcset_attr in ("srcset", "data-srcset"):
            raw_set = el.get(srcset_attr)
            if not raw_set:
                continue
            for part in raw_set.split(","):
                tokens = part.strip().split()
                if tokens:
                    _record(tokens[0])
        for attr_name, val in el.attrib.items():
            low = attr_name.lower()
            if low in ("src", "lowsrc", "longdesc") or (
                low.startswith("data-") and low != "data-srcset"
            ):
                _record(val)
    return by_prov


def _inspect_verified_existing_images(
    conn: sqlite3.Connection,
    root: Path,
    resource_id: str,
    capture_id: str,
    article_content_md: str = "",
    *,
    source_html: str = "",
    base_url: str = "",
) -> tuple[dict[str, tuple[bytes, str, str]], set[str], set[str], dict[str, int]]:
    """Inspect formal manifest image entries verified against on-disk SHA-256 digests.

    Returns ``(reusable_by_unique_prov_url, verified_prov_urls, verified_artifact_shas,
    verified_saved_counts_by_prov)``. Any sanitized provenance key that collides across
    multiple manifest entries or multiple raw URLs in Markdown / ``source_html``
    (e.g. legacy ``src`` vs ``data-src`` / ``srcset``) is excluded from ``reusable``.
    """
    import json
    from collections import Counter

    from siftark.adapters.web.images import _MD_IMAGE_RE, safe_provenance_url
    from siftark.service.capture_select import resolve_artifact_path

    raw_urls_by_prov: dict[str, set[str]] = {}
    if article_content_md:
        for match in _MD_IMAGE_RE.finditer(article_content_md):
            url = match.group(2).strip("<>")
            if url.lower().startswith(("http://", "https://")):
                pk = safe_provenance_url(url)
                if pk:
                    raw_urls_by_prov.setdefault(pk, set()).add(url)
    if source_html:
        for pk, urls in _html_raw_image_urls_by_prov(source_html, base_url).items():
            raw_urls_by_prov.setdefault(pk, set()).update(urls)

    art_rows = {
        str(r["path"]): r
        for r in conn.execute(
            "SELECT path, mime, bytes, sha256 FROM artifacts WHERE capture_id=? AND kind='image'",
            (capture_id,),
        ).fetchall()
    }
    if not art_rows:
        return {}, set(), set(), {}

    verified_by_path: dict[str, tuple[bytes, str, str, str]] = {}
    verified_shas: set[str] = set()
    for rel_path, art in art_rows.items():
        try:
            img_file = resolve_artifact_path(root, resource_id, rel_path)
            data = img_file.read_bytes()
        except (OSError, ValueError):
            continue
        digest = hashlib.sha256(data).hexdigest()
        if len(data) != art["bytes"] or digest != art["sha256"]:
            continue
        ext = Path(rel_path).suffix.lower() or ".png"
        mime = str(art["mime"] or "image/png")
        verified_by_path[rel_path] = (data, ext, mime, digest)
        verified_shas.add(digest)

    manifest_file = root / "objects" / resource_id / "manifest.json"
    if not manifest_file.is_file() or manifest_file.is_symlink():
        return {}, set(), verified_shas, {}
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, set(), verified_shas, {}
    if not isinstance(manifest, dict) or manifest.get("capture_id") != capture_id:
        return {}, set(), verified_shas, {}
    entries = manifest.get("images")
    if not isinstance(entries, list):
        return {}, set(), verified_shas, {}

    prov_counts: Counter[str] = Counter()
    saved_shas_by_prov: dict[str, set[str]] = {}
    valid_pairs: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_src = entry.get("source_url")
        if not isinstance(raw_src, str):
            continue
        prov_key = safe_provenance_url(raw_src)
        if not prov_key:
            continue
        # Count BOTH saved and failed entries so /img?id=1 (saved) + /img?id=2 (failed)
        # never collapses onto one reuse key.
        prov_counts[prov_key] += 1
        rel_path = entry.get("path")
        if (
            entry.get("status") == "saved"
            and isinstance(rel_path, str)
            and rel_path in verified_by_path
        ):
            saved_shas_by_prov.setdefault(prov_key, set()).add(verified_by_path[rel_path][3])
            valid_pairs.append((prov_key, rel_path))

    reusable: dict[str, tuple[bytes, str, str]] = {}
    verified_keys: set[str] = set()
    for prov_key, rel_path in valid_pairs:
        verified_keys.add(prov_key)
        if prov_counts[prov_key] == 1 and len(raw_urls_by_prov.get(prov_key, ())) <= 1:
            data, ext, mime, _digest = verified_by_path[rel_path]
            reusable[prov_key] = (data, ext, mime)
    saved_counts_by_prov = {pk: len(shas) for pk, shas in saved_shas_by_prov.items()}
    return reusable, verified_keys, verified_shas, saved_counts_by_prov


def _load_verified_existing_images(
    conn: sqlite3.Connection,
    root: Path,
    resource_id: str,
    capture_id: str,
    article_content_md: str = "",
    *,
    source_html: str = "",
    base_url: str = "",
) -> tuple[dict[str, tuple[bytes, str, str]], set[str], set[str]]:
    """Return (reusable_by_unique_prov_url, verified_prov_urls, verified_artifact_shas)."""
    reusable, verified_keys, verified_shas, _saved_counts = _inspect_verified_existing_images(
        conn,
        root,
        resource_id,
        capture_id,
        article_content_md=article_content_md,
        source_html=source_html,
        base_url=base_url,
    )
    return reusable, verified_keys, verified_shas


def _discovered_raw_urls_by_prov(content_md: str) -> tuple[int, dict[str, int]]:
    """Count deduplicated full raw image URLs mapped to sanitized provenance counts."""
    from collections import Counter

    from siftark.adapters.web.images import _MD_IMAGE_RE, safe_provenance_url

    seen_raw: set[str] = set()
    counts_by_prov: Counter[str] = Counter()
    for match in _MD_IMAGE_RE.finditer(content_md):
        url = match.group(2).strip("<>")
        if url in seen_raw:
            continue
        seen_raw.add(url)
        low = url.lower()
        if low.startswith("data:"):
            counts_by_prov[url] += 1
        elif low.startswith(("http://", "https://")):
            counts_by_prov[safe_provenance_url(url) or url] += 1
    return len(seen_raw), dict(counts_by_prov)


def _discovered_image_keys(content_md: str) -> set[str]:
    _total, by_prov = _discovered_raw_urls_by_prov(content_md)
    return set(by_prov)


def _merge_missing_markers(prev_missing_raw: str | None, fresh: list[str]) -> list[str]:
    import json

    merged: list[str] = []
    if prev_missing_raw:
        try:
            prev_items = json.loads(prev_missing_raw)
            if isinstance(prev_items, list):
                for item in prev_items:
                    if (
                        isinstance(item, str)
                        and not item.startswith(
                            ("image_", "img_", "unrasterized_charts:", "blocks_truncated:")
                        )
                        and item not in merged
                    ):
                        merged.append(item)
        except ValueError:
            pass
    for item in fresh:
        if item not in merged:
            merged.append(item)
    return merged


def preview_image_repair(
    conn: sqlite3.Connection,
    root: Path,
    resource_id: str,
    capture_id: str | None = None,
) -> ImageRepairPreview:
    """Read-only preview of missing lazy-loaded images recoverable from saved HTML."""
    row, html, err = _load_target_capture(conn, root, resource_id, capture_id)
    if err is not None or row is None or html is None:
        return ImageRepairPreview(
            resource_id=resource_id,
            capture_id=row["capture_id"] if row else capture_id,
            platform=row["platform"] if row else "",
            discovered_images=0,
            saved_images=int(row["saved_images"]) if row else 0,
            missing_images=0,
            can_repair=False,
            reason=err,
        )
    try:
        article, base_url = _extract_article_for_row(row, html)
    except ValueError as exc:
        return ImageRepairPreview(
            resource_id=resource_id,
            capture_id=row["capture_id"],
            platform=row["platform"],
            discovered_images=0,
            saved_images=int(row["saved_images"]),
            missing_images=0,
            can_repair=False,
            reason=str(exc),
        )
    discovered, disc_by_prov = _discovered_raw_urls_by_prov(article.content_md)
    _reusable, _verified_keys, _verified_shas, saved_counts_by_prov = (
        _inspect_verified_existing_images(
            conn,
            root,
            resource_id,
            row["capture_id"],
            article_content_md=article.content_md,
            source_html=html,
            base_url=base_url,
        )
    )
    if saved_counts_by_prov:
        saved = sum(
            min(disc_count, saved_counts_by_prov.get(pk, 0))
            for pk, disc_count in disc_by_prov.items()
        )
        missing = max(0, discovered - saved)
    else:
        saved = min(discovered, int(row["saved_images"]))
        missing = max(0, discovered - saved)
    return ImageRepairPreview(
        resource_id=resource_id,
        capture_id=row["capture_id"],
        platform=row["platform"],
        discovered_images=discovered,
        saved_images=saved,
        missing_images=missing,
        can_repair=missing > 0,
        reason=None if missing > 0 else "no_missing_images",
    )


def _monotonic_stamp(db: sqlite3.Connection, rid: str) -> str:
    now = datetime.now(UTC)
    stamp = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    row = db.execute("SELECT max(captured_at) FROM captures WHERE resource_id=?", (rid,)).fetchone()
    prev = row[0] if row else None
    if prev and stamp <= prev:
        prev_dt = datetime.fromisoformat(prev.replace("Z", "+00:00"))
        stamp = (
            (prev_dt + timedelta(milliseconds=1))
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
    return stamp


def _safe_export_url(url: str, platform: str, native_id: str) -> str:
    plugin = _repair_plugin_for(platform)
    if plugin is not None and plugin.repair_saved_html is not None:
        try:
            safe = plugin.repair_saved_html(url, "", mode="safe_url", native_id=native_id)
            if isinstance(safe, str) and safe:
                return safe
        except TypeError:
            pass
    return url


def repair_article_images(
    service: Any,
    resource_id: str,
    *,
    expected_capture_id: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> ImageRepairOutcome:
    """Explicitly backfill missing images into a new immutable capture if gain is strictly positive.

    Downloads run strictly outside any DB / backup lock using ``media.safe_media``.
    """
    root = Path(service.cfg.library_root)
    with service.catalog_connection() as conn:
        row, html, err = _load_target_capture(conn, root, resource_id, expected_capture_id)
        if err is not None or row is None or html is None:
            return ImageRepairOutcome(
                resource_id=resource_id,
                previous_capture_id=row["capture_id"] if row else expected_capture_id,
                new_capture_id=None,
                status="skipped",
                prev_images=int(row["saved_images"]) if row else 0,
                saved_images=int(row["saved_images"]) if row else 0,
                failed_images=0,
                message=f"无法补图：{err or 'unavailable'}",
            )
        prev_cid = row["capture_id"]
        if expected_capture_id is not None and prev_cid != expected_capture_id:
            return ImageRepairOutcome(
                resource_id=resource_id,
                previous_capture_id=prev_cid,
                new_capture_id=None,
                status="rejected",
                prev_images=int(row["saved_images"]),
                saved_images=int(row["saved_images"]),
                failed_images=0,
                message="文章版本已变化，请刷新后再试。",
            )
        prev_images = int(row["saved_images"])
        prev_text_len = int(row["text_len"])
        platform = str(row["platform"])
        native_id = str(row["native_id"])
        submitted_url = str(row["submitted_url"] or "")
        resolved_page_url = row["resolved_page_url"]
        orig_access_state = str(row["access_state"] or "public")
        prev_missing_raw = row["prev_missing"]
        try:
            article, base_url = _extract_article_for_row(row, html)
        except ValueError:
            return ImageRepairOutcome(
                resource_id=resource_id,
                previous_capture_id=prev_cid,
                new_capture_id=None,
                status="skipped",
                prev_images=prev_images,
                saved_images=prev_images,
                failed_images=0,
                message="保存的原网页无法安全解析，未改动原版本。",
            )
        reusable_images, _prev_prov_urls, prev_shas, _saved_counts = (
            _inspect_verified_existing_images(
                conn,
                root,
                resource_id,
                prev_cid,
                article_content_md=article.content_md,
                source_html=html,
                base_url=base_url,
            )
        )
        existing_embeds = (
            conn.execute(
                """SELECT r.resource_id, r.platform, r.native_id
                   FROM relations rel JOIN resources r ON r.resource_id=rel.src_resource_id
                   WHERE rel.dst_resource_id=? AND rel.type='embedded_in'""",
                (resource_id,),
            ).fetchall()
            if getattr(article, "embedded_media", None)
            else []
        )

    if platform == "web":
        from siftark.extract import extract_document

        doc_result = extract_document(html, base_url=base_url)
    else:
        doc_result = extract_content_html(article.content_html)
    new_text_len = sum(len(b.text) for b in doc_result.blocks)
    if prev_text_len > 0 and new_text_len < int(prev_text_len * 0.8):
        return ImageRepairOutcome(
            resource_id=resource_id,
            previous_capture_id=prev_cid,
            new_capture_id=None,
            status="rejected",
            prev_images=prev_images,
            saved_images=prev_images,
            failed_images=0,
            message="重提正文长度明显减少，已保留原版本。",
        )

    new_cid = new_ulid()
    guard = NetworkGuard(service.policy)
    engine = PolicyEngine(service.policy)
    eff_transport = transport if transport is not None else service.transport

    with TemporaryDirectory(prefix=".article-repair-stage-", dir=root) as tmp:
        staged = CaptureWriter(Path(tmp), resource_id, new_cid)
        staged.write_artifact(
            kind="source_html", filename="source.html", data=html, mime="text/html"
        )
        body_md, image_outcomes = localize_images(
            article.content_md,
            base_url,
            writer=staged,
            guard=guard,
            transport=eff_transport,
            existing_images=reusable_images,
        )
        new_saved_shas = {
            rec.sha256 for rec in staged.artifacts if rec.kind == "image"
        }
        saved_count = len(new_saved_shas)
        failed_count = sum(1 for o in image_outcomes if o.status != "saved")
        if saved_count <= prev_images or not prev_shas.issubset(new_saved_shas):
            return ImageRepairOutcome(
                resource_id=resource_id,
                previous_capture_id=prev_cid,
                new_capture_id=None,
                status="no_gain",
                prev_images=prev_images,
                saved_images=saved_count,
                failed_images=failed_count,
                message=(
                    f"未取得更多可用图片（原有 {prev_images} 张，本次成功 {saved_count} 张），"
                    "已保留原版本。"
                ),
            )
        export_submitted = _safe_export_url(submitted_url, platform, native_id)
        export_resolved = (
            _safe_export_url(resolved_page_url, platform, native_id) if resolved_page_url else None
        )
        fresh_missing = missing_images(image_outcomes)
        if article.unrasterized_charts > 0:
            fresh_missing.append(f"unrasterized_charts:{article.unrasterized_charts}")
        if doc_result.dropped_blocks:
            fresh_missing.append(f"blocks_truncated:{doc_result.dropped_blocks}")
        missing = _merge_missing_markers(prev_missing_raw, fresh_missing)
        with browser_write_window(root, timeout=3), service.catalog_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute(
                "SELECT capture_id FROM captures WHERE resource_id=? "
                "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                (resource_id,),
            ).fetchone()
            removed = db.execute(
                "SELECT removed_at FROM resource_user_state WHERE resource_id=?",
                (resource_id,),
            ).fetchone()
            if removed and removed[0]:
                db.rollback()
                return ImageRepairOutcome(
                    resource_id=resource_id,
                    previous_capture_id=prev_cid,
                    new_capture_id=None,
                    status="rejected",
                    prev_images=prev_images,
                    saved_images=prev_images,
                    failed_images=failed_count,
                    message="该收藏已被移除，未补图。",
                )
            if latest and expected_capture_id is not None and latest[0] != expected_capture_id:
                db.rollback()
                return ImageRepairOutcome(
                    resource_id=resource_id,
                    previous_capture_id=latest[0],
                    new_capture_id=None,
                    status="rejected",
                    prev_images=prev_images,
                    saved_images=prev_images,
                    failed_images=failed_count,
                    message="并发期间产生新版本，请刷新后重试。",
                )
            stamp = _monotonic_stamp(db, resource_id)
            source_text = article_source_text(article, export_submitted, stamp, body_md)
            staged.write_artifact(
                kind="source_text",
                filename="source-text.md",
                data=source_text,
                mime="text/markdown",
            )
            embed_relations: list[dict[str, str]] = []
            if getattr(article, "embedded_media", None):
                import json

                embed_by_key = {
                    (str(r["platform"]), str(r["native_id"])): str(r["resource_id"])
                    for r in existing_embeds
                }
                embed_items = []
                for ref in article.embedded_media:
                    ref_kind = str(getattr(ref, "kind", "") or "")
                    ref_platform = str(getattr(ref, "platform", "") or ref_kind)
                    ref_native = str(getattr(ref, "native_ref", "") or "")
                    child_id = embed_by_key.get((ref_platform, ref_native))
                    embed_items.append(
                        {
                            "kind": ref_kind or ref_platform,
                            "platform": ref_platform,
                            "native_ref": ref_native,
                            "resource_id": child_id,
                        }
                    )
                    if child_id:
                        embed_relations.append(
                            {
                                "type": "embedded_in",
                                "target": child_id,
                            }
                        )
                staged.write_artifact(
                    kind="embedded_media",
                    filename="embedded-media.json",
                    data=json.dumps({"items": embed_items}, ensure_ascii=False, indent=2),
                    mime="application/json",
                )
            adapter_revision = f"siftark {__version__} (image_repair)"
            manifest: dict[str, Any] = {
                "schema_version": 1,
                "resource_id": resource_id,
                "capture_id": new_cid,
                "submitted_url": export_submitted,
                "resolved_page_url": export_resolved,
                "canonical_identity": {
                    "platform": platform,
                    "native_id": native_id,
                    "part_id": None,
                },
                "content_type": "article",
                "access_state": orig_access_state,
                "captured_at": stamp,
                "published_at": manifest_published_at(article.published_at),
                "provenance": {
                    "adapter": platform,
                    "adapter_revision": adapter_revision,
                    "method": "image_repair_from_html",
                },
                "coverage": {
                    "mode": COVERAGE_FULL_TEXT,
                    "complete": not missing,
                    "missing": missing,
                },
                "images": images_manifest_entries(image_outcomes),
                "permissions": {"asr": False, "vision": False, "cloud_processing": False},
                "artifacts": [dataclasses.asdict(rec) for rec in staged.artifacts],
                "relations": embed_relations,
            }
            staged.write_manifest(manifest)
            staged.finish()
            writer = CaptureWriter(root, resource_id, new_cid)
            reject_symlinked_ancestors(root, writer.capture_dir)
            reject_symlinked_ancestors(root, writer.manifest_path)
            writer.capture_dir.parent.mkdir(parents=True, exist_ok=True)
            old_manifest_bytes = (
                writer.manifest_path.read_bytes() if writer.manifest_path.exists() else None
            )
            pending_file = None
            try:
                register_article_capture(
                    db,
                    adapter=platform,
                    job_id=None,
                    resource_id=resource_id,
                    capture_id=new_cid,
                    submitted_url=submitted_url,
                    resolved_page_url=resolved_page_url,
                    captured_at=stamp,
                    published_at=manifest["published_at"],
                    adapter_revision=adapter_revision,
                    coverage_complete=not missing,
                    missing=missing,
                    capture_rel_dir=f"objects/{resource_id}/captures/{new_cid}",
                    writer=staged,
                    article=article,
                    doc_result=doc_result,
                    access_state=orig_access_state,
                    coverage_mode=COVERAGE_FULL_TEXT,
                )
                register_stage_jobs(db, resource_id, new_cid, kinds=("index",))
                pending_file = write_pending_journal(
                    root,
                    IMAGE_REPAIR_PENDING_DIR,
                    resource_id=resource_id,
                    capture_id=new_cid,
                    previous_capture_id=latest[0] if latest else None,
                    created_resource=False,
                    old_manifest_bytes=old_manifest_bytes,
                )
                staged.capture_dir.rename(writer.capture_dir)
                for entry in manifest["images"]:
                    if entry["status"] == "saved" and entry["path"]:
                        admit_displayable_image(db, root, resource_id, new_cid, entry["path"])
                outcome, _ = ImageArchive(
                    root, engine, _MAX_REPAIR_IMAGE_BYTES
                ).publish_latest(db, resource_id, new_cid, writer, manifest)
                if outcome != "published":
                    raise RuntimeError(outcome)
                writer.finish()
                db.commit()
            except BaseException:
                db.rollback()
                recover_pending_journal(db, root, IMAGE_REPAIR_PENDING_DIR)
                raise
            if pending_file is not None:
                pending_file.unlink(missing_ok=True)

    return ImageRepairOutcome(
        resource_id=resource_id,
        previous_capture_id=prev_cid,
        new_capture_id=new_cid,
        status="repaired",
        prev_images=prev_images,
        saved_images=saved_count,
        failed_images=failed_count,
        message=(
            f"已生成补图新版本：成功保存 {saved_count} 张图片"
            + (f"（{failed_count} 张暂未取得）" if failed_count else "")
            + "，旧版本与笔记已保留。"
        ),
    )
