"""Save v3 rich browser page clips (structured blocks + remote images + PNG charts).

Remote image downloads run strictly outside SQLite / backup write locks via
``siftark.media.safe_media``. Inline rasterized charts are strictly
base64-decoded and Pillow-verified as static PNGs. Publication uses the shared
crash-recovery journal under ``cache/browser-page-pending/``.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from siftark.adapters.web.article import register_article_capture
from siftark.adapters.web.extract import ExtractedArticle
from siftark.adapters.web.images import (
    MAX_CLIP_IMAGE_BYTES,
    MAX_IMAGE_BYTES,
    _article_referer_policy,
    safe_provenance_url,
)
from siftark.catalog import MIGRATIONS, current_version
from siftark.contracts.records import BROWSER_PAGE
from siftark.extract.result import ExtractResult, RawBlock, finalize_blocks
from siftark.identity import is_file_link_url, parse, strip_tracking_params
from siftark.identity.public import public_link
from siftark.jobs import new_ulid
from siftark.media.image_verify import ImageVerifyError
from siftark.media.safe_media import (
    WEB_RASTER_MIME,
    MediaPolicy,
    SafeMediaResult,
    SafeMediaSession,
    SharedByteBudget,
    verify_raster_bytes,
)
from siftark.objects.layout import reject_symlinked_ancestors
from siftark.objects.writer import CaptureWriter
from siftark.policy import NetworkGuard, PolicyEngine, load_policy
from siftark.policy.network import PinnedHttpTransport
from siftark.service import notes, organize
from siftark.service.backup import browser_write_window
from siftark.service.browser_clips import _existing
from siftark.service.browser_records import (
    CLIP_TAG,
    MAX_V3_RAW_PNG_TOTAL,
    PageFigureBlock,
    PageInlineChart,
    PageRemoteImage,
    PageTextBlock,
    RichPageClip,
    canonicalize_clip_url,
)
from siftark.service.capture_journal import (
    BROWSER_PAGE_PENDING_DIR,
    capture_publish_lock,
    recover_pending_journal,
    write_pending_journal,
)
from siftark.service.config import LibraryConfig
from siftark.service.image_admission import admit_displayable_image
from siftark.service.image_archive import ImageArchive
from siftark.service.stages import register_stage_jobs

__all__ = ["save_rich_page_clip"]

_MAX_CHART_DIM = 2048
_MAX_CHART_PIXELS = 4_000_000
_MAX_RICH_IMAGE_BYTES = 8 * 1024 * 1024
_MAX_MEDIA_WORKERS = 6

_PLACEHOLDER_SUFFIXES = (
    "",
    "书签",
    " 书签",
    "笔记",
    " 笔记",
    "作品",
    " 作品",
    "视频",
    " 视频",
    "帖子",
    " 帖子",
    "文章",
    " 文章",
    "动态",
    " 动态",
    "内容",
    " 内容",
    " bookmark",
    " note",
    " video",
    " post",
    " article",
    " item",
)


class _NonClosingTransport(httpx.BaseTransport):
    """Borrow a shared transport inside per-worker SafeMediaSession instances."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._inner.handle_request(request)

    def close(self) -> None:
        return None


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
        # Whole-second timestamps ending in 'Z' sort after '.mmmZ' in ASCII ('.' < 'Z').
        if stamp <= prev:
            stamp = (
                (prev_dt.replace(microsecond=0) + timedelta(seconds=1))
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
    return stamp


def _block_markdown(block: PageTextBlock) -> str:
    if block.type == "heading":
        lvl = block.level or 2
        return f"{'#' * lvl} {block.text}"
    if block.type == "quote":
        return "\n".join(f"> {line}" for line in block.text.splitlines())
    if block.type == "code":
        lang = block.language or ""
        return f"```{lang}\n{block.text}\n```"
    if block.type == "list_item":
        return f"- {block.text}"
    return block.text


def _raw_block_kind(block: PageTextBlock) -> str:
    return {
        "heading": "heading",
        "paragraph": "paragraph",
        "quote": "quote",
        "code": "code_block",
        "list_item": "list_item",
        "table_row": "table_row",
        "table": "table_row",
    }[block.type]


def _normalize_capture_paths(md: str) -> str:
    return re.sub(
        r"(!\[[^\]]*\]\()captures/[0-9A-Za-z]+/assets/",
        r"\1captures/_/assets/",
        md,
    )


def _is_md_table_separator(line: str) -> bool:
    stripped = line.strip()
    if not stripped.startswith("|") or not stripped.endswith("|"):
        return False
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c) for c in cells)


def _is_duplicate_rich_capture(
    db: sqlite3.Connection,
    root: Path,
    rid: str,
    previous_cid: str | None,
    source_md: str,
    discussion_sha: str | None,
    has_video: bool,
) -> bool:
    """Jointly match body, post_discussion, and video coverage flag on the SAME capture_id."""
    from siftark.service.capture_select import resolve_artifact_path

    source_sha = hashlib.sha256(source_md.encode("utf-8")).hexdigest()
    norm_sha = hashlib.sha256(_normalize_capture_paths(source_md).encode("utf-8")).hexdigest()
    rows = db.execute(
        """SELECT c.capture_id, c.missing, a.path, a.sha256
           FROM captures c JOIN artifacts a USING(capture_id)
           WHERE c.resource_id=? AND a.kind='source_text'
           ORDER BY c.captured_at DESC, c.capture_id DESC LIMIT 5""",
        (rid,),
    ).fetchall()
    for row in rows:
        cand_cid = row["capture_id"]
        body_ok = row["sha256"] == source_sha
        if not body_ok:
            try:
                prev_text = resolve_artifact_path(root, rid, row["path"]).read_text(
                    encoding="utf-8"
                )
            except (OSError, ValueError, UnicodeDecodeError):
                continue
            body_ok = (
                hashlib.sha256(_normalize_capture_paths(prev_text).encode("utf-8")).hexdigest()
                == norm_sha
            )
        if not body_ok:
            continue
        cand_disc = db.execute(
            "SELECT sha256 FROM artifacts WHERE capture_id=? AND kind='post_discussion' LIMIT 1",
            (cand_cid,),
        ).fetchone()
        if discussion_sha is not None:
            if cand_disc is None or cand_disc["sha256"] != discussion_sha:
                continue
        elif cand_disc is not None and cand_cid != previous_cid:
            continue
        try:
            cand_missing = json.loads(row["missing"] or "[]")
        except (TypeError, ValueError):
            cand_missing = []
        if ("video_not_downloaded" in cand_missing) != bool(has_video):
            continue
        return True
    return False


def _is_placeholder_title(existing_title: str | None, platform: str) -> bool:
    current = (existing_title or "").strip()
    if not current:
        return True
    lowered = current.casefold()
    if lowered.startswith(("http://", "https://")):
        return True
    if current in ("网页图文", "未命名"):
        return True
    from siftark.plugins import get_platform_plugin

    plugin = get_platform_plugin(platform)
    prefixes: set[str] = set()
    if platform and platform != "web":
        prefixes.add(platform.strip().casefold())
    if plugin is not None:
        if plugin.label and plugin.label.strip():
            prefixes.add(plugin.label.strip().casefold())
        if plugin.source_kind and plugin.source_kind.strip():
            prefixes.add(plugin.source_kind.strip().casefold())
    return any(
        lowered == f"{prefix}{suffix}"
        for prefix in prefixes
        for suffix in _PLACEHOLDER_SUFFIXES
    )


def _replace_placeholder_title(db: sqlite3.Connection, rid: str, title: str) -> None:
    if not title:
        return
    row = db.execute(
        "SELECT platform, title FROM resources WHERE resource_id=?",
        (rid,),
    ).fetchone()
    if row is None:
        return
    if _is_placeholder_title(row["title"], str(row["platform"] or "")):
        db.execute("UPDATE resources SET title=? WHERE resource_id=?", (title, rid))


def _fetch_remote_images_parallel(
    urls: list[str],
    *,
    guard: NetworkGuard,
    policy: MediaPolicy,
    transport: httpx.BaseTransport | None,
) -> dict[str, SafeMediaResult]:
    if not urls:
        return {}
    deadline = time.monotonic() + policy.total_budget
    budget = SharedByteBudget(policy.max_total_bytes)
    owns_transport = transport is None
    shared_transport: httpx.BaseTransport = (
        PinnedHttpTransport(
            guard,
            verify=True,
            deadline=deadline,
            max_connections=8,
            max_keepalive_connections=8,
        )
        if transport is None
        else transport
    )

    def _fetch_one(url: str) -> SafeMediaResult:
        with SafeMediaSession(
            guard,
            policy,
            transport=_NonClosingTransport(shared_transport),
            budget=budget,
            deadline=deadline,
        ) as session:
            return session.fetch(url)

    try:
        if len(urls) == 1 or policy.max_total_bytes <= policy.max_per_file_bytes:
            return {url: _fetch_one(url) for url in urls}
        workers = min(_MAX_MEDIA_WORKERS, len(urls))
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="siftark-page-media"
        ) as pool:
            futures = [(url, pool.submit(_fetch_one, url)) for url in urls]
            return {url: fut.result() for url, fut in futures}
    finally:
        if owns_transport:
            shared_transport.close()


def _prepare_media(
    clip: RichPageClip,
    *,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None,
) -> tuple[dict[int, tuple[bytes, str, str, str | None]], list[dict]]:
    """Fetch remote images in parallel and verify inline PNG charts outside DB write locks."""
    saved: dict[int, tuple[bytes, str, str, str | None]] = {}
    failures: list[dict] = [
        {"ordinal": u.ordinal, "source_url": None, "reason": u.reason}
        for u in clip.unavailable
    ]
    remote_items = [m for m in clip.media if isinstance(m, PageRemoteImage)]
    if remote_items:
        policy = MediaPolicy(
            allowed_mime=WEB_RASTER_MIME,
            referer_for_url=_article_referer_policy(clip.url),
            max_per_file_bytes=MAX_IMAGE_BYTES,
            max_total_bytes=MAX_CLIP_IMAGE_BYTES,
            max_redirects=3,
            per_timeout=8.0,
            total_budget=30.0,
            allow_single_frame_gif=True,
        )
        unique_urls = list(dict.fromkeys(item.url for item in remote_items))
        fetched = _fetch_remote_images_parallel(
            unique_urls,
            guard=guard,
            policy=policy,
            transport=transport,
        )
        for item in remote_items:
            res = fetched[item.url]
            if (
                res.status == "saved"
                and res.data is not None
                and res.ext is not None
                and res.mime is not None
            ):
                saved[item.ordinal] = (
                    res.data,
                    res.ext,
                    res.mime,
                    safe_provenance_url(item.url),
                )
            else:
                failures.append(
                    {
                        "ordinal": item.ordinal,
                        "source_url": safe_provenance_url(item.url),
                        "reason": res.reason or "network_error",
                    }
                )

    for item in clip.media:
        if not isinstance(item, PageInlineChart):
            continue
        raw = base64.b64decode(item.png_b64, validate=True)
        try:
            verify_raster_bytes(
                raw,
                ".png",
                max_bytes=MAX_V3_RAW_PNG_TOTAL,
                max_dim=_MAX_CHART_DIM,
                max_pixels=_MAX_CHART_PIXELS,
                allowed_formats=frozenset({"PNG"}),
                allow_single_frame_gif=False,
            )
        except ImageVerifyError as exc:
            failures.append({"ordinal": item.ordinal, "source_url": None, "reason": exc.reason})
            continue
        saved[item.ordinal] = (raw, ".png", "image/png", None)
    return saved, failures


def save_rich_page_clip(
    cfg: LibraryConfig,
    clip: RichPageClip,
    *,
    transport: httpx.BaseTransport | None = None,
    receipt_out: dict[str, object] | None = None,
) -> str:
    """Persist a v3 structured page clip with verified images and rasterized PNG charts."""
    policy = load_policy(cfg.policy_path)
    engine = PolicyEngine(policy)
    # Preserve SPA hash routes before identity.parse() (do NOT strip fragments first).
    raw_url = canonicalize_clip_url(clip.url)
    identity = parse(raw_url)
    key = identity.identity
    from siftark.plugins import get_platform_plugin
    from siftark.service.resource_state import is_video_resource

    plugin = get_platform_plugin(key.platform)
    if key.platform == "web":
        source = key.native_id
    else:
        pb = (
            plugin.build_playback(key.native_id, key.part_id, extra=key.extra)
            if plugin is not None and plugin.build_playback is not None
            else None
        )
        if isinstance(pb, dict) and isinstance(pb.get("watch_url"), str) and pb["watch_url"]:
            source = pb["watch_url"]
        elif key.platform == "youtube":
            from siftark.adapters.youtube.extract import is_video_id, watch_url

            source = (
                watch_url(key.native_id)
                if is_video_id(key.native_id)
                else strip_tracking_params(raw_url)
            )
        else:
            source = strip_tracking_params(raw_url)
    default_ctype = (
        "video"
        if is_video_resource(None, key.platform) and key.extra.get("content_type_hint") != "images"
        else "article"
    )
    if not public_link(source):
        raise ValueError("invalid source")

    uri = cfg.catalog_path.resolve().as_uri() + "?mode=rw"
    # R2-B06: File direct links register metadata only with zero media network fetches.
    if is_file_link_url(source):
        with (
            browser_write_window(cfg.library_root, timeout=3),
            capture_publish_lock(cfg.library_root, timeout=10.0),
            closing(sqlite3.connect(uri, uri=True, timeout=3)) as db,
        ):
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if current_version(db) != max(MIGRATIONS):
                return "not_ready"
            db.execute("BEGIN IMMEDIATE")
            recover_pending_journal(db, cfg.library_root, BROWSER_PAGE_PENDING_DIR)
            existing = _existing(db, identity)
            if existing and existing["removed_at"]:
                db.rollback()
                return "removed"
            created_resource = existing is None
            rid = existing["resource_id"] if existing else new_ulid()
            if created_resource:
                db.execute(
                    """INSERT INTO resources
                       (resource_id,platform,native_id,part_id,content_type,title,save_intent)
                       VALUES (?,?,?,?,?,?,?)""",
                    (
                        rid,
                        *key.dedup_key(),
                        "file",
                        clip.title or None,
                        "file_register",
                    ),
                )
            cid = new_ulid()
            stamp = _monotonic_stamp(db, rid)
            db.execute(
                """INSERT INTO captures(
                       capture_id,resource_id,submitted_url,captured_at,
                       access_state,adapter,adapter_revision,coverage_mode,
                       coverage_complete,dir
                   ) VALUES (?,?,?,?,?,?,?,?,0,'')""",
                (cid, rid, source, stamp, "public", "browser_page", "1", "metadata_only"),
            )
            organize.add_tag(db, rid, CLIP_TAG)
            for tag in clip.tags:
                if tag != CLIP_TAG:
                    organize.add_tag(db, rid, tag)
            notes.attach_note(db, rid, clip.note)
            db.commit()
            return "file_registered"

    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if current_version(db) != max(MIGRATIONS):
            return "not_ready"
        existing = _existing(db, identity)
        if existing and existing["removed_at"]:
            return "removed"

    saved_media, media_failures = _prepare_media(
        clip, guard=NetworkGuard(policy), transport=transport
    )
    if receipt_out is not None:
        receipt_out["images_saved"] = len(saved_media)
        receipt_out["images_failed"] = len(media_failures)
        receipt_out["queued_capture"] = False

    with (
        browser_write_window(cfg.library_root, timeout=3),
        capture_publish_lock(cfg.library_root, timeout=10.0),
        closing(sqlite3.connect(uri, uri=True, timeout=3)) as db,
    ):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if current_version(db) != max(MIGRATIONS):
            return "not_ready"
        db.execute("BEGIN IMMEDIATE")
        # R2-S05: Reconcile any prior interrupted page publication before starting the next.
        recover_pending_journal(db, cfg.library_root, BROWSER_PAGE_PENDING_DIR)
        existing = _existing(db, identity)
        if existing and existing["removed_at"]:
            db.rollback()
            return "removed"
        created_resource = existing is None
        rid = existing["resource_id"] if existing else new_ulid()
        prev_row = db.execute(
            "SELECT capture_id FROM captures WHERE resource_id=? "
            "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
            (rid,),
        ).fetchone()
        previous_cid = prev_row["capture_id"] if prev_row else None
        if created_resource:
            ctype = default_ctype
            db.execute(
                """INSERT INTO resources
                   (resource_id,platform,native_id,part_id,content_type,title,author)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    rid,
                    *key.dedup_key(),
                    ctype,
                    clip.title or None,
                    clip.author or None,
                ),
            )
        cid = new_ulid()
        stamp = _monotonic_stamp(db, rid)
        writer = CaptureWriter(cfg.library_root, rid, cid)
        reject_symlinked_ancestors(cfg.library_root, writer.capture_dir)
        reject_symlinked_ancestors(cfg.library_root, writer.manifest_path)
        writer.capture_dir.parent.mkdir(parents=True, exist_ok=True)
        old_manifest_bytes = (
            writer.manifest_path.read_bytes() if writer.manifest_path.exists() else None
        )
        manifest_prev_cid = previous_cid
        if old_manifest_bytes is not None:
            try:
                manifest_prev_cid = (
                    json.loads(old_manifest_bytes).get("capture_id") or previous_cid
                )
            except (ValueError, TypeError):
                manifest_prev_cid = previous_cid

        with TemporaryDirectory(prefix=".browser-page-stage-", dir=cfg.library_root) as tmp:
            staged = CaptureWriter(Path(tmp), rid, cid)
            written_by_name: dict[str, str] = {}
            path_by_ordinal: dict[int, str] = {}
            manifest_images: list[dict] = []

            for ordinal in sorted(saved_media):
                data, ext, mime, safe_url = saved_media[ordinal]
                name = hashlib.sha256(data).hexdigest()[:16] + ext
                rel_path = written_by_name.get(name)
                if rel_path is None:
                    rec = staged.write_artifact(
                        kind="image", filename=name, data=data, mime=mime, subdir="assets"
                    )
                    rel_path = rec.path
                    written_by_name[name] = rel_path
                path_by_ordinal[ordinal] = rel_path
                manifest_images.append(
                    {
                        "ordinal": ordinal,
                        "source_url": safe_url,
                        "path": rel_path,
                        "status": "saved",
                        "reason": None,
                    }
                )
            for fail in media_failures:
                manifest_images.append(
                    {
                        "ordinal": fail["ordinal"],
                        "source_url": fail["source_url"],
                        "path": None,
                        "status": "failed",
                        "reason": fail["reason"],
                    }
                )
            manifest_images.sort(key=lambda item: item["ordinal"])

            md_parts: list[str] = []
            raw_blocks: list[RawBlock] = []
            table_buf: list[str] = []

            def _flush_table() -> None:
                if not table_buf:
                    return
                if len(table_buf) >= 2 and _is_md_table_separator(table_buf[1]):
                    md_parts.append("\n".join(table_buf))
                else:
                    cols = max(1, table_buf[0].strip().strip("|").count("|") + 1)
                    sep = "| " + " | ".join("---" for _ in range(cols)) + " |"
                    md_parts.append("\n".join([table_buf[0], sep, *table_buf[1:]]))
                table_buf.clear()

            known_failed_ordinals = {int(f["ordinal"]) for f in media_failures}
            has_text_block = False
            for block in clip.blocks:
                if isinstance(block, PageFigureBlock):
                    _flush_table()
                    rel = path_by_ordinal.get(block.ref)
                    if rel:
                        alt = block.alt.replace("[", "(").replace("]", ")")
                        fig_md = f"![{alt}]({rel})"
                        md_parts.append(fig_md)
                        raw_blocks.append(
                            RawBlock(fig_md, "paragraph", meta={"provenance_detail": BROWSER_PAGE})
                        )
                    elif block.ref not in known_failed_ordinals:
                        # R2-B05: Never silently drop an unmatched figure as coverage_complete=1.
                        known_failed_ordinals.add(block.ref)
                        media_failures.append(
                            {
                                "ordinal": block.ref,
                                "source_url": None,
                                "reason": "missing_media",
                            }
                        )
                elif block.type == "table_row":
                    has_text_block = True
                    table_buf.append(block.text)
                    raw_blocks.append(
                        RawBlock(
                            block.text,
                            "table_row",
                            meta={"provenance_detail": BROWSER_PAGE},
                        )
                    )
                elif block.type == "table":
                    _flush_table()
                    has_text_block = True
                    md_parts.append(block.text)
                    for line in block.text.splitlines():
                        clean_line = line.strip()
                        if clean_line and not _is_md_table_separator(clean_line):
                            raw_blocks.append(
                                RawBlock(
                                    clean_line,
                                    "table_row",
                                    meta={"provenance_detail": BROWSER_PAGE},
                                )
                            )
                else:
                    _flush_table()
                    has_text_block = True
                    md_text = _block_markdown(block)
                    md_parts.append(md_text)
                    raw_blocks.append(
                        RawBlock(
                            block.text,
                            _raw_block_kind(block),
                            meta={"provenance_detail": BROWSER_PAGE},
                        )
                    )
            _flush_table()

            discussion_bytes: bytes | None = None
            discussion_sha: str | None = None
            if clip.comments:
                discussion_bytes = json.dumps(
                    {
                        "schema_version": 1,
                        "platform": key.platform,
                        "comments": [c.model_dump() for c in clip.comments],
                    },
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
                discussion_sha = hashlib.sha256(discussion_bytes).hexdigest()

            content_type = default_ctype

            # B02/B04: When body text and all images failed, still persist expanded comments
            # in isolated post_discussion via the crash-recovery journal without faking documents.
            if not has_text_block and not saved_media:
                if discussion_bytes is not None and discussion_sha is not None:
                    if not created_resource and previous_cid is not None:
                        prev_cap = db.execute(
                            "SELECT coverage_mode, missing FROM captures WHERE capture_id=?",
                            (previous_cid,),
                        ).fetchone()
                        prev_disc = db.execute(
                            "SELECT sha256 FROM artifacts "
                            "WHERE capture_id=? AND kind='post_discussion' LIMIT 1",
                            (previous_cid,),
                        ).fetchone()
                        try:
                            prev_missing = (
                                json.loads(prev_cap["missing"] or "[]") if prev_cap else []
                            )
                        except (TypeError, ValueError):
                            prev_missing = []
                        if (
                            prev_cap is not None
                            and prev_cap["coverage_mode"] == "metadata_only"
                            and prev_disc is not None
                            and prev_disc["sha256"] == discussion_sha
                            and ("video_not_downloaded" in prev_missing) == bool(clip.has_video)
                        ):
                            _replace_placeholder_title(db, rid, clip.title)
                            organize.add_tag(db, rid, CLIP_TAG)
                            for tag in clip.tags:
                                if tag != CLIP_TAG:
                                    organize.add_tag(db, rid, tag)
                            note = notes.attach_note(db, rid, clip.note)
                            db.commit()
                            return "annotated" if note and note.created else "exists"

                    staged.write_artifact(
                        kind="post_discussion",
                        filename="discussion.json",
                        data=discussion_bytes,
                        mime="application/json",
                    )
                    disc_missing: list[str] = [BROWSER_PAGE]
                    if clip.has_video:
                        disc_missing.append("video_not_downloaded")
                    if clip.truncated:
                        disc_missing.append("truncated")
                    for fail in media_failures:
                        disc_missing.append(f"media_{fail['ordinal']}:{fail['reason']}")
                    manifest = {
                        "schema_version": 1,
                        "resource_id": rid,
                        "capture_id": cid,
                        "submitted_url": source,
                        "resolved_page_url": None,
                        "canonical_identity": {
                            "platform": key.platform,
                            "native_id": key.native_id,
                            "part_id": key.part_id,
                        },
                        "content_type": content_type,
                        "access_state": "authenticated",
                        "captured_at": stamp,
                        "published_at": None,
                        "provenance": {
                            "adapter": "browser_page",
                            "adapter_revision": "1",
                            "method": "page_rich",
                        },
                        "coverage": {
                            "mode": "metadata_only",
                            "complete": False,
                            "missing": disc_missing,
                        },
                        "images": manifest_images,
                        "permissions": {"asr": False, "vision": False, "cloud_processing": False},
                        "artifacts": [dataclasses.asdict(a) for a in staged.artifacts],
                        "relations": [],
                    }
                    staged.write_manifest(manifest)
                    staged.finish()
                    pending_file = None
                    try:
                        db.execute(
                            """INSERT INTO captures(
                                   capture_id,resource_id,submitted_url,captured_at,
                                   access_state,adapter,adapter_revision,coverage_mode,
                                   coverage_complete,missing,dir
                               ) VALUES (?,?,?,?,?,?,?,?,0,?,?)""",
                            (
                                cid,
                                rid,
                                source,
                                stamp,
                                "authenticated",
                                "browser_page",
                                "1",
                                "metadata_only",
                                json.dumps(disc_missing),
                                f"objects/{rid}/captures/{cid}",
                            ),
                        )
                        for rec in staged.artifacts:
                            db.execute(
                                """INSERT INTO artifacts(
                                       artifact_id,capture_id,kind,path,mime,bytes,sha256
                                   ) VALUES (?,?,?,?,?,?,?)""",
                                (
                                    new_ulid(),
                                    cid,
                                    rec.kind,
                                    rec.path,
                                    rec.mime,
                                    rec.bytes,
                                    rec.sha256,
                                ),
                            )
                        _replace_placeholder_title(db, rid, clip.title)
                        organize.add_tag(db, rid, CLIP_TAG)
                        for tag in clip.tags:
                            if tag != CLIP_TAG:
                                organize.add_tag(db, rid, tag)
                        notes.attach_note(db, rid, clip.note)
                        pending_file = write_pending_journal(
                            cfg.library_root,
                            BROWSER_PAGE_PENDING_DIR,
                            resource_id=rid,
                            capture_id=cid,
                            previous_capture_id=manifest_prev_cid,
                            created_resource=created_resource,
                            old_manifest_bytes=old_manifest_bytes,
                        )
                        staged.capture_dir.rename(writer.capture_dir)
                        outcome, _ = ImageArchive(
                            cfg.library_root, engine, _MAX_RICH_IMAGE_BYTES
                        ).publish_latest(db, rid, cid, writer, manifest)
                        if outcome != "published":
                            raise RuntimeError(outcome)
                        writer.finish()
                        db.commit()
                    except BaseException:
                        db.rollback()
                        recover_pending_journal(db, cfg.library_root, BROWSER_PAGE_PENDING_DIR)
                        raise
                    if pending_file is not None:
                        pending_file.unlink(missing_ok=True)
                    return "updated" if not created_resource else "saved"

                existing_has_content = bool(
                    previous_cid
                    and (
                        db.execute(
                            "SELECT 1 FROM documents WHERE capture_id=? AND TRIM(text)<>'' LIMIT 1",
                            (previous_cid,),
                        ).fetchone()
                        or db.execute(
                            "SELECT 1 FROM artifacts WHERE capture_id=? "
                            "AND kind IN ('source_text', 'post_discussion') LIMIT 1",
                            (previous_cid,),
                        ).fetchone()
                    )
                )
                if existing_has_content:
                    _replace_placeholder_title(db, rid, clip.title)
                    organize.add_tag(db, rid, CLIP_TAG)
                    for tag in clip.tags:
                        if tag != CLIP_TAG:
                            organize.add_tag(db, rid, tag)
                    note = notes.attach_note(db, rid, clip.note)
                    db.commit()
                    return "annotated" if note and note.created else "kept"
                fail_missing = [
                    BROWSER_PAGE,
                    *(["video_not_downloaded"] if clip.has_video else []),
                    *(f"media_{fail['ordinal']}:{fail['reason']}" for fail in media_failures),
                ]
                db.execute(
                    """INSERT INTO captures(
                           capture_id,resource_id,submitted_url,captured_at,
                           access_state,adapter,adapter_revision,coverage_mode,
                           coverage_complete,missing,dir
                       ) VALUES (?,?,?,?,?,?,?,?,0,?,?)""",
                    (
                        cid,
                        rid,
                        source,
                        stamp,
                        "authenticated",
                        "browser_page",
                        "1",
                        "metadata_only",
                        json.dumps(fail_missing),
                        "",
                    ),
                )
                _replace_placeholder_title(db, rid, clip.title)
                organize.add_tag(db, rid, CLIP_TAG)
                for tag in clip.tags:
                    if tag != CLIP_TAG:
                        organize.add_tag(db, rid, tag)
                notes.attach_note(db, rid, clip.note)
                db.commit()
                return "needs_content"

            source_md = "\n\n".join(md_parts)
            if not source_md.strip():
                source_md = clip.title or "网页图文"
            # B05: Jointly match body, post_discussion, and video coverage on the SAME capture_id.
            is_dup = not created_resource and _is_duplicate_rich_capture(
                db,
                cfg.library_root,
                rid,
                previous_cid,
                source_md,
                discussion_sha,
                clip.has_video,
            )
            if is_dup:
                _replace_placeholder_title(db, rid, clip.title)
                organize.add_tag(db, rid, CLIP_TAG)
                for tag in clip.tags:
                    if tag != CLIP_TAG:
                        organize.add_tag(db, rid, tag)
                note = notes.attach_note(db, rid, clip.note)
                db.commit()
                return "annotated" if note and note.created else "exists"

            if not raw_blocks:
                raw_blocks = [
                    RawBlock(
                        clip.title or "网页图文",
                        "paragraph",
                        meta={"provenance_detail": BROWSER_PAGE},
                    )
                ]
            final_blocks, dropped = finalize_blocks(raw_blocks)
            doc_result = ExtractResult(final_blocks, dropped_blocks=dropped)
            staged.write_artifact(
                kind="source_text", filename="source-text.md", data=source_md, mime="text/markdown"
            )
            if discussion_bytes is not None:
                staged.write_artifact(
                    kind="post_discussion",
                    filename="discussion.json",
                    data=discussion_bytes,
                    mime="application/json",
                )
            missing: list[str] = [BROWSER_PAGE]
            if clip.has_video:
                missing.append("video_not_downloaded")
            if clip.truncated:
                missing.append("truncated")
            for fail in media_failures:
                missing.append(f"media_{fail['ordinal']}:{fail['reason']}")
            if dropped:
                missing.append(f"blocks_truncated:{dropped}")
            coverage_complete = (
                not media_failures and not clip.truncated and not dropped and not clip.has_video
            )
            manifest = {
                "schema_version": 1,
                "resource_id": rid,
                "capture_id": cid,
                "submitted_url": source,
                "resolved_page_url": None,
                "canonical_identity": {
                    "platform": key.platform,
                    "native_id": key.native_id,
                    "part_id": key.part_id,
                },
                "content_type": default_ctype,
                "access_state": "authenticated",
                "captured_at": stamp,
                "published_at": None,
                "provenance": {
                    "adapter": "browser_page",
                    "adapter_revision": "1",
                    "method": "page_rich",
                },
                "coverage": {
                    "mode": "full_text",
                    "complete": coverage_complete,
                    "missing": missing,
                },
                "images": manifest_images,
                "permissions": {"asr": False, "vision": False, "cloud_processing": False},
                "artifacts": [dataclasses.asdict(a) for a in staged.artifacts],
                "relations": [],
            }
            staged.write_manifest(manifest)
            staged.finish()
            article = ExtractedArticle(
                clip.title or "",
                clip.author or None,
                clip.published_at or None,
                "",
                source_md,
                [b.text for b in clip.blocks if isinstance(b, PageTextBlock)],
            )
            pending_file = None
            try:
                register_article_capture(
                    db,
                    adapter="browser_page",
                    job_id=None,
                    resource_id=rid,
                    capture_id=cid,
                    submitted_url=source,
                    resolved_page_url=None,
                    captured_at=stamp,
                    published_at=None,
                    adapter_revision="1",
                    coverage_complete=coverage_complete,
                    missing=missing,
                    capture_rel_dir=f"objects/{rid}/captures/{cid}",
                    writer=staged,
                    article=article,
                    doc_result=doc_result,
                    access_state="authenticated",
                    coverage_mode="full_text",
                )
                register_stage_jobs(db, rid, cid, kinds=("index",))
                _replace_placeholder_title(db, rid, clip.title)
                organize.add_tag(db, rid, CLIP_TAG)
                for tag in clip.tags:
                    if tag != CLIP_TAG:
                        organize.add_tag(db, rid, tag)
                note = notes.attach_note(db, rid, clip.note)
                pending_file = write_pending_journal(
                    cfg.library_root,
                    BROWSER_PAGE_PENDING_DIR,
                    resource_id=rid,
                    capture_id=cid,
                    previous_capture_id=manifest_prev_cid,
                    created_resource=created_resource,
                    old_manifest_bytes=old_manifest_bytes,
                )
                staged.capture_dir.rename(writer.capture_dir)
                for photo in manifest_images:
                    if photo["status"] == "saved" and photo["path"]:
                        admit_displayable_image(db, cfg.library_root, rid, cid, photo["path"])
                outcome, _ = ImageArchive(
                    cfg.library_root, engine, _MAX_RICH_IMAGE_BYTES
                ).publish_latest(db, rid, cid, writer, manifest)
                if outcome != "published":
                    raise RuntimeError(outcome)
                writer.finish()
                db.commit()
            except BaseException:
                db.rollback()
                recover_pending_journal(db, cfg.library_root, BROWSER_PAGE_PENDING_DIR)
                raise
            if pending_file is not None:
                pending_file.unlink(missing_ok=True)
            return "updated" if not created_resource else "saved"
