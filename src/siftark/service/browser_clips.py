"""Browser imports. Only a public X permalink may cause a network request.

The browser host has no Agent, summarizer, media importer, user-session or file
API. The single local transaction includes the source, the user's notes, and
the local index queue. Replaying a delivered clip is safe after a lost reply.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import socket
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from siftark.adapters.web.article import register_article_capture
from siftark.adapters.web.extract import ExtractedArticle
from siftark.adapters.web.fetch import FetchError
from siftark.adapters.web.images import safe_provenance_url
from siftark.adapters.web.x_post import PublicPost, fetch_public_post
from siftark.catalog import MIGRATIONS, current_version
from siftark.contracts.records import (
    BROWSER_PAGE,
    BROWSER_POST,
    BROWSER_SELECTION,
    X_TEXT_ONLY,
)
from siftark.export.public_text import contains_credentials, url_has_credentials
from siftark.extract.result import (
    ExtractResult,
    RawBlock,
    finalize_blocks,
    split_paragraphs_preserving_fences,
)
from siftark.identity import UrlIdentity, is_file_link_url, parse, strip_tracking_params
from siftark.identity.parsers import x_status_url
from siftark.identity.public import public_link
from siftark.jobs import new_ulid
from siftark.objects.layout import reject_symlinked_ancestors
from siftark.objects.writer import CaptureWriter, atomic_write_bytes
from siftark.policy import NetworkForbidden, NetworkGuard, PolicyEngine, load_policy
from siftark.service import notes, organize, topics
from siftark.service.backup import browser_write_window
from siftark.service.browser_records import BOOKMARK_TAG as BOOKMARK_TAG
from siftark.service.browser_records import BOOKMARKS, POSTS
from siftark.service.browser_records import CLIP_TAG as CLIP_TAG
from siftark.service.browser_records import Clip as Clip
from siftark.service.browser_records import RichXClip as RichXClip
from siftark.service.capture_journal import capture_publish_lock
from siftark.service.capture_select import select_captures
from siftark.service.config import LibraryConfig
from siftark.service.image_admission import (
    admit_displayable_image,
    safe_registered_artifact_path,
)
from siftark.service.image_archive import ImageArchive
from siftark.service.stages import register_stage_jobs


def _existing(db: sqlite3.Connection, identity: UrlIdentity) -> sqlite3.Row | None:
    key = identity.identity.dedup_key()
    query = """SELECT r.resource_id, s.removed_at FROM resources r
               LEFT JOIN resource_user_state s USING(resource_id)
               WHERE r.platform=? AND r.native_id=? AND r.part_id IS ?"""
    exact = db.execute(query, key).fetchone()
    canonical = x_status_url(key[1])
    if exact or not canonical:
        return exact
    # Handles can change. Only link a different handle for the very same post,
    # never a third-party site whose path also happens to end in /status/<id>.
    suffix = "/status/" + canonical.rsplit("/", 1)[1]
    for row in db.execute(
        """SELECT r.resource_id, r.native_id, s.removed_at FROM resources r
           LEFT JOIN resource_user_state s USING(resource_id)
           WHERE r.platform='web' AND r.part_id IS NULL AND r.native_id LIKE ?
           ORDER BY r.created_at""",
        ("https://x.com/%" + suffix,),
    ):
        if x_status_url(row["native_id"]):
            return row
    return None


def _selection(db: sqlite3.Connection, rid: str, text: str, cid: str | None) -> bool:
    """Link only an unambiguous source. Keep an unmatched quote as a separate note."""
    if db.execute(
        """SELECT 1 FROM user_notes WHERE resource_id=? AND kind='note'
           AND author='user' AND status='active' AND body=? LIMIT 1""",
        (rid, text),
    ).fetchone():
        return False
    matches = db.execute(
        """SELECT doc_id, text FROM documents WHERE capture_id=? AND origin='source'
           AND instr(text,?) > 0 LIMIT 2""",
        (cid, text),
    ).fetchall()
    doc = (
        matches[0]["doc_id"] if len(matches) == 1 and matches[0]["text"].count(text) == 1 else None
    )
    topics.annotate(db, resource_id=rid, body=text, doc_id=doc)
    return True


def _store_source(
    db: sqlite3.Connection,
    cfg: LibraryConfig,
    rid: str,
    identity: UrlIdentity,
    source: str,
    clip: Clip,
    post: PublicPost | None,
) -> str:
    """Archive only the selected source text, never DOM, cookies or private notes."""
    if post:
        article, result = post.article, post.documents
        detail = X_TEXT_ONLY
    else:
        detail = BROWSER_SELECTION if clip.mode == "selection" else BROWSER_PAGE
        if clip.mode in ("bookmark_visible", "post_visible"):
            detail = BROWSER_POST
        paragraphs = (
            [clip.text]
            if clip.mode == "selection"
            else split_paragraphs_preserving_fences(clip.text)
        )
        blocks, dropped = finalize_blocks(
            [RawBlock(p, "paragraph", meta={"provenance_detail": detail}) for p in paragraphs]
        )
        if dropped or not blocks:
            raise ValueError("incomplete source")
        result = ExtractResult(blocks)
        title = clip.title
        author = None
        if detail == BROWSER_POST:
            author = "@" + source.split("/")[3]
            headline = " ".join(clip.text.split())
            title = f"{author} · {headline[:54]}" + ("…" if len(headline) > 54 else "")
        article = ExtractedArticle(title, author, None, "", clip.text, paragraphs)
    cid = new_ulid()
    stamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    writer = CaptureWriter(cfg.library_root, rid, cid)
    writer.write_artifact("source_text", "source-text.md", article.content_md, mime="text/plain")
    platform, native, part = identity.identity.dedup_key()
    access = "public" if post else "authenticated"
    mode = "partial_deep_read" if clip.mode == "selection" else "full_text"
    missing = [detail]
    writer.write_manifest(
        {
            "schema_version": 1,
            "resource_id": rid,
            "capture_id": cid,
            "submitted_url": source,
            "resolved_page_url": None,
            "canonical_identity": {"platform": platform, "native_id": native, "part_id": part},
            "content_type": "article",
            "access_state": access,
            "captured_at": stamp,
            "published_at": None,
            "provenance": {
                "adapter": "browser_clip",
                "adapter_revision": "1",
                "method": "x_oembed" if post else clip.mode,
            },
            "coverage": {"mode": mode, "complete": False, "missing": missing},
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [dataclasses.asdict(a) for a in writer.artifacts],
            "relations": [],
        }
    )
    writer.finish()
    register_article_capture(
        db,
        adapter="browser_clip",
        job_id=None,
        resource_id=rid,
        capture_id=cid,
        submitted_url=source,
        resolved_page_url=None,
        captured_at=stamp,
        published_at=None,
        adapter_revision="1",
        coverage_complete=False,
        missing=missing,
        capture_rel_dir=f"objects/{rid}/captures/{cid}",
        writer=writer,
        article=article,
        doc_result=result,
        access_state=access,
        coverage_mode=mode,
    )
    register_stage_jobs(db, rid, cid, kinds=("index",))
    return cid


def _excerpt_only(db: sqlite3.Connection, cid: str) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM captures WHERE capture_id=? AND adapter='browser_clip'
           AND coverage_mode='partial_deep_read'""",
            (cid,),
        ).fetchone()
        is not None
    )


def _waiting(db: sqlite3.Connection, cid: str) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM captures WHERE capture_id=? AND adapter='browser_clip'
           AND access_state='client_required' AND coverage_mode='metadata_only'""",
            (cid,),
        ).fetchone()
        is not None
    )


def _save(
    db: sqlite3.Connection,
    cfg: LibraryConfig,
    clip: Clip,
    identity: UrlIdentity,
    source: str,
    post: PublicPost | None,
) -> str:
    existing = _existing(db, identity)
    if existing and existing["removed_at"]:
        return "removed"
    rid = existing["resource_id"] if existing else new_ulid()
    is_file = is_file_link_url(source)
    if not existing:
        from siftark.service.resource_state import is_video_resource

        hint = identity.identity.extra.get("content_type_hint")
        if is_file:
            ctype = "file"
        elif is_video_resource(None, identity.identity.platform) and hint != "images":
            ctype = "video"
        else:
            ctype = "unknown"
        db.execute(
            """INSERT INTO resources
               (resource_id,platform,native_id,part_id,content_type,save_intent)
               VALUES (?,?,?,?,?,?)""",
            (
                rid,
                *identity.identity.dedup_key(),
                ctype,
                "file_register" if is_file else None,
            ),
        )
    current = (
        select_captures(db, [rid], library_root=cfg.library_root).get(rid) if existing else None
    )
    readable = current is not None and current.body_available
    cid = current.capture_id if current else None
    status = "exists"
    has_source = readable and not (clip.mode in POSTS and _excerpt_only(db, cid))
    text = clip.text or (post.article.content_md if post and not has_source else "")
    if clip.mode in BOOKMARKS and has_source:
        text = ""  # An automatic bookmark must not displace an existing source.
    if text and not is_file:
        duplicate = db.execute(
            """SELECT c.capture_id FROM captures c JOIN artifacts a USING(capture_id)
               WHERE c.resource_id=? AND a.kind='source_text' AND a.sha256=? LIMIT 1""",
            (rid, hashlib.sha256(text.encode()).hexdigest()),
        ).fetchone()
        if duplicate:
            cid = duplicate[0]
        elif clip.mode != "selection" or not readable:
            cid = _store_source(db, cfg, rid, identity, source, clip, post)
            status = "updated" if existing else "saved"
        if clip.mode == "selection" and _selection(db, rid, clip.text, cid):
            status = "excerpt"
    elif not current or (
        clip.mode in POSTS and not readable and not _waiting(db, current.capture_id)
    ):
        from siftark.plugins import get_platform_plugin

        plugin = get_platform_plugin(identity.identity.platform)
        if plugin is not None and plugin.client_required_bookmark:
            from siftark.service.browser_records import register_social_bookmark

            register_social_bookmark(
                db,
                rid,
                source,
                platform=identity.identity.platform,
                title=clip.title or None,
                content_type_hint=identity.identity.extra.get("content_type_hint"),
            )
            status = "linked"
        else:
            db.execute(
                """INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,
                   access_state,adapter,adapter_revision,coverage_mode,coverage_complete,dir)
                   VALUES (?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),?,'browser_clip','1',
                           'metadata_only',0,'')""",
                (
                    new_ulid(),
                    rid,
                    source,
                    "client_required" if clip.mode in POSTS else "public",
                ),
            )
            status = "file_registered" if is_file else "linked"
    if clip.mode in POSTS and not (text or readable):
        status = "needs_content"
    if clip.title and not existing:
        db.execute(
            "UPDATE resources SET title=COALESCE(title, ?) WHERE resource_id=?", (clip.title, rid)
        )
    organize.add_tag(db, rid, CLIP_TAG)
    if clip.mode in BOOKMARKS:
        organize.add_tag(db, rid, BOOKMARK_TAG)
    for tag in clip.tags:
        if tag not in (CLIP_TAG, BOOKMARK_TAG):
            organize.add_tag(db, rid, tag)
    note = notes.attach_note(db, rid, clip.note)
    return "annotated" if status == "exists" and note and note.created else status


def save_clip(
    cfg: LibraryConfig, clip: Clip, *, transport: httpx.BaseTransport | None = None
) -> str:
    """Operate on an existing, matching catalog only. Never initialize/migrate it."""
    policy = load_policy(cfg.policy_path)
    from siftark.identity.parsers import IdentityError, ShortLinkUnresolved, _strip_xsec_params
    from siftark.identity.types import CanonicalIdentity
    from siftark.service.browser_records import canonicalize_clip_url
    from siftark.service.shortlink import HttpShortLinkExpander, ShortLinkExpandError

    raw_url = canonicalize_clip_url(clip.url)
    try:
        identity = parse(raw_url)
    except ShortLinkUnresolved:
        expander = HttpShortLinkExpander(NetworkGuard(policy), transport=transport, timeout_s=8.0)
        try:
            identity = parse(raw_url, expander=expander)
        except (ShortLinkExpandError, NetworkForbidden, IdentityError, socket.gaierror):
            clean_short = _strip_xsec_params(raw_url).split("?", 1)[0].split("#", 1)[0]
            identity = UrlIdentity(
                submitted_url=clean_short,
                resolved_page_url=None,
                identity=CanonicalIdentity(
                    platform="web", native_id=clean_short, part_id=None, extra={}
                ),
            )
    except IdentityError:
        if (
            clip.mode != "link"
            or not public_link(raw_url)
            or contains_credentials(raw_url)
            or url_has_credentials(raw_url)
        ):
            raise
        clean_link = strip_tracking_params(_strip_xsec_params(raw_url)).split("#", 1)[0]
        if (
            not public_link(clean_link)
            or contains_credentials(clean_link)
            or url_has_credentials(clean_link)
        ):
            raise
        identity = UrlIdentity(
            submitted_url=clean_link,
            resolved_page_url=None,
            identity=CanonicalIdentity(
                platform="web", native_id=clean_link, part_id=None, extra={}
            ),
        )
    key = identity.identity
    if key.platform == "web":
        source = key.native_id
    else:
        from siftark.plugins import get_platform_plugin

        plugin = get_platform_plugin(key.platform)
        pb = (
            plugin.build_playback(key.native_id, key.part_id, extra=key.extra)
            if plugin is not None and plugin.build_playback is not None
            else None
        )
        if isinstance(pb, dict) and isinstance(pb.get("watch_url"), str) and pb["watch_url"]:
            source = pb["watch_url"]
        else:
            source = strip_tracking_params(raw_url)
    if not public_link(source):
        raise ValueError("invalid source")
    uri = cfg.catalog_path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if current_version(db) != max(MIGRATIONS):
            return "not_ready"
        post = None
        if clip.mode in ("bookmark", "post"):
            row = _existing(db, identity)
            if row and row["removed_at"]:
                return "removed"
            selected = None
            if row:
                rid = row["resource_id"]
                selected = select_captures(db, [rid], library_root=cfg.library_root).get(rid)
            if not selected or (
                (not selected.body_available or _excerpt_only(db, selected.capture_id))
                and (clip.mode == "post" or not _waiting(db, selected.capture_id))
            ):
                try:
                    post = fetch_public_post(
                        source,
                        source,
                        guard=NetworkGuard(policy),
                        transport=transport,
                    )
                except (FetchError, NetworkForbidden, socket.gaierror):
                    post = None
                if post and contains_credentials(post.article.content_md):
                    post = None
        # Network work never holds a writer lock. Re-check all identities under
        # the lock before creating any resource, capture, tag or annotation.
        with (
            browser_write_window(cfg.library_root, timeout=3),
            capture_publish_lock(cfg.library_root, timeout=10.0),
            db,
        ):
            db.execute("BEGIN IMMEDIATE")
            return _save(db, cfg, clip, identity, source, post)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical_x_text(clip: RichXClip) -> str:
    text = clip.main.text
    if clip.quote:
        label = clip.quote.url or (f"@{clip.quote.handle.lstrip('@')}" if clip.quote.handle else "")
        header = f"引用帖 {label}".strip() if label else "引用帖"
        text = (
            f"{text}\n\n{header}\n\n{clip.quote.text}" if text else f"{header}\n\n{clip.quote.text}"
        )
    return text


_MAX_SNAPSHOT_BYTES = 1_048_576
_MAX_LEGACY_TEXT_BYTES = 2 * 1024 * 1024
_MAX_RICH_IMAGE_BYTES = 8 * 1024 * 1024
_BROWSER_X_PENDING_DIR = Path("cache") / "browser-x-pending"


def _media_url_digests(clip: RichXClip) -> list[str]:
    return sorted(_sha256_text(f"{m.owner}:{m.role}:{m.url}") for m in clip.media)


def _load_legacy_source_text_len(
    db: sqlite3.Connection, cfg: LibraryConfig, rid: str, cid: str
) -> int:
    row = db.execute(
        "SELECT path FROM artifacts WHERE capture_id=? AND kind='source_text' LIMIT 1", (cid,)
    ).fetchone()
    if not row:
        return 0
    target = safe_registered_artifact_path(
        cfg.library_root, rid, cid, row["path"], require_capture_subtree=True
    )
    if target is None:
        return 0
    try:
        if target.stat().st_size > _MAX_LEGACY_TEXT_BYTES:
            return 0
        return len(target.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def _load_existing_snapshot(
    db: sqlite3.Connection, cfg: LibraryConfig, rid: str, cid: str
) -> dict | None:
    row = db.execute(
        "SELECT path FROM artifacts WHERE capture_id=? AND kind='x_snapshot' LIMIT 1", (cid,)
    ).fetchone()
    if not row:
        return None
    target = safe_registered_artifact_path(
        cfg.library_root, rid, cid, row["path"], require_capture_subtree=True
    )
    if target is None:
        return None
    try:
        if target.stat().st_size > _MAX_SNAPSHOT_BYTES:
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _snapshot_matches_input(clip: RichXClip, old_snap: dict) -> bool:
    return (
        _sha256_text(_canonical_x_text(clip)) == old_snap.get("canonical_body_sha256")
        and (clip.quote.url if clip.quote else "") == (old_snap.get("quote_url") or "")
        and (clip.quote.id if clip.quote else "") == (old_snap.get("quote_id") or "")
        and {r.id: _sha256_text(r.text) for r in clip.replies} == old_snap.get("reply_digests", {})
        and {c.id: _sha256_text(c.text) for c in clip.comments}
        == old_snap.get("comment_digests", {})
        and _media_url_digests(clip) == old_snap.get("media_url_digests", [])
        and clip.scope == old_snap.get("scope")
        and clip.main.expanded == old_snap.get("expanded", True)
        and int(old_snap.get("image_failed", 0)) == 0
        and not (any(m.role == "avatar" for m in clip.media) and not old_snap.get("avatar_sha256"))
    )


def _rich_fingerprint(clip: RichXClip, image_shas: list[str], avatar_sha: str | None) -> str:
    canonical = _canonical_x_text(clip)
    payload = {
        "canonical": _sha256_text(canonical),
        "quote_id": clip.quote.id if clip.quote else "",
        "quote_url": clip.quote.url if clip.quote else "",
        "replies": [[r.id, _sha256_text(r.text)] for r in clip.replies],
        "comments": [[c.id, _sha256_text(c.text)] for c in clip.comments],
        "images": sorted(image_shas),
        "avatar": avatar_sha,
        "scope": clip.scope,
        "has_video": clip.has_video,
        "expanded": clip.main.expanded,
    }
    return _sha256_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def _is_rich_additive(
    clip: RichXClip, old_snap: dict, new_image_shas: list[str], new_avatar_sha: str | None
) -> bool:
    """Return True only when the incoming capture preserves existing data and expands it."""
    if old_snap.get("scope") == "detail" and clip.scope == "card":
        return False
    old_main_chars = int(old_snap.get("main_chars", 0))
    if len(clip.main.text) < old_main_chars:
        return False
    if (
        old_snap.get("expanded", True)
        and not clip.main.expanded
        and _sha256_text(clip.main.text) != old_snap.get("main_sha256")
    ):
        return False
    old_quote_chars = int(old_snap.get("quote_chars", 0))
    new_quote_chars = len(clip.quote.text) if clip.quote else 0
    if old_quote_chars > 0 and new_quote_chars < old_quote_chars:
        return False
    if old_snap.get("quote_url") and (not clip.quote or not clip.quote.url):
        return False
    quote_id_gained = clip.quote is not None and (
        (bool(clip.quote.url) and not old_snap.get("quote_url"))
        or (bool(clip.quote.id) and not old_snap.get("quote_id"))
    )
    old_images = set(old_snap.get("image_sha256s", []))
    new_images = set(new_image_shas)
    if not (old_images <= new_images):
        return False
    old_avatar_sha = old_snap.get("avatar_sha256")
    if old_avatar_sha and not new_avatar_sha:
        return False
    old_reply_chars = old_snap.get("reply_chars")
    if not isinstance(old_reply_chars, dict):
        old_reply_chars = {rid: 0 for rid in old_snap.get("reply_ids", [])}
    new_reply_map = {r.id: r.text for r in clip.replies}
    for rid, old_len in old_reply_chars.items():
        if rid not in new_reply_map or len(new_reply_map[rid]) < int(old_len):
            return False
    new_comment_map = {c.id: c.text for c in clip.comments}
    new_comment_ids = set(new_comment_map.keys())
    old_comment_chars = old_snap.get("comment_chars")
    if isinstance(old_comment_chars, dict):
        for cid_key, old_len in old_comment_chars.items():
            if cid_key not in new_comment_map or len(new_comment_map[cid_key]) < int(old_len):
                return False
        comment_improved = new_comment_ids > set(old_comment_chars) or any(
            len(new_comment_map[cid_key]) > int(old_len)
            for cid_key, old_len in old_comment_chars.items()
        )
    else:
        old_comment_digests = old_snap.get("comment_digests")
        if isinstance(old_comment_digests, dict):
            old_comment_ids = set(old_comment_digests.keys())
            if not (old_comment_ids <= new_comment_ids):
                return False
            comment_improved = new_comment_ids > old_comment_ids
        else:
            old_comment_count = int(old_snap.get("comment_count", 0))
            if len(clip.comments) < old_comment_count:
                return False
            comment_improved = len(clip.comments) > old_comment_count

    return (
        len(clip.main.text) > old_main_chars
        or (clip.main.expanded and not old_snap.get("expanded", True))
        or (clip.quote is not None and new_quote_chars > old_quote_chars)
        or quote_id_gained
        or new_images > old_images
        or (new_avatar_sha is not None and new_avatar_sha != old_avatar_sha)
        or set(new_reply_map) > set(old_reply_chars)
        or any(len(new_reply_map[rid]) > int(old_len) for rid, old_len in old_reply_chars.items())
        or comment_improved
        or (clip.scope == "detail" and old_snap.get("scope") == "card")
    )


def recover_pending_browser_x(db: sqlite3.Connection, root: Path) -> None:
    """Reconcile any uncommitted browser_x writes recorded under cache/browser-x-pending/."""
    from siftark.service.capture_journal import recover_pending_journal

    recover_pending_journal(db, root, _BROWSER_X_PENDING_DIR)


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


def _rich_media_label(clip: RichXClip, res: object) -> str:
    if res.candidate.role == "video_poster":  # type: ignore[attr-defined]
        return "视频封面"
    if clip.quote and clip.quote.id and res.candidate.owner == clip.quote.id:  # type: ignore[attr-defined]
        return "引用配图"
    if res.candidate.owner != clip.main.id:  # type: ignore[attr-defined]
        return "回复配图"
    return "主帖配图"


def _store_rich_x(
    db: sqlite3.Connection,
    cfg: LibraryConfig,
    engine: PolicyEngine,
    rid: str,
    identity: UrlIdentity,
    source: str,
    clip: RichXClip,
    media_results: list,
    *,
    previous_cid: str | None,
    created_resource: bool,
) -> tuple[str, str, bool]:
    author = f"@{clip.main.handle}"
    headline_src = clip.main.text or (clip.quote.text if clip.quote else "X 帖子")
    headline = " ".join(headline_src.split())
    title = f"{author} · {headline[:54]}" + ("…" if len(headline) > 54 else "")
    canonical_text = _canonical_x_text(clip)
    full_text = canonical_text
    blocks: list[RawBlock] = []

    def add_blocks(body: str, role: str, post_id: str | None) -> None:
        meta = {"x_role": role, **({"x_post": post_id} if post_id else {})}
        blocks.extend(
            RawBlock(p, "quote" if role == "quote" else "paragraph", meta=meta)
            for p in split_paragraphs_preserving_fences(body)
        )

    if clip.main.text:
        add_blocks(clip.main.text, "main", clip.main.id)
    if clip.quote:
        q_label = clip.quote.url or (
            f"@{clip.quote.handle.lstrip('@')}" if clip.quote.handle else ""
        )
        q_header = f"引用帖 {q_label}".strip() if q_label else "引用帖"
        q_body = f"{q_header}\n\n{clip.quote.text}"
        add_blocks(q_body, "quote", clip.quote.id or None)
    for reply in clip.replies:
        reply_body = f"作者回复 · {reply.url}\n{reply.text}"
        full_text = f"{full_text}\n\n{reply_body}" if full_text else reply_body
        add_blocks(reply_body, "reply", reply.id)

    cid = new_ulid()
    stamp = _monotonic_stamp(db, rid)
    writer = CaptureWriter(cfg.library_root, rid, cid)
    pending_dir = cfg.library_root / _BROWSER_X_PENDING_DIR
    reject_symlinked_ancestors(cfg.library_root, writer.capture_dir)
    reject_symlinked_ancestors(cfg.library_root, writer.manifest_path)
    reject_symlinked_ancestors(cfg.library_root, pending_dir)
    writer.capture_dir.parent.mkdir(parents=True, exist_ok=True)
    pending_dir.mkdir(parents=True, exist_ok=True)
    old_manifest_bytes = (
        writer.manifest_path.read_bytes() if writer.manifest_path.exists() else None
    )
    pending_file = pending_dir / f"{cid}.json"

    with TemporaryDirectory(prefix=".browser-x-stage-", dir=cfg.library_root) as tmp:
        staged = CaptureWriter(Path(tmp), rid, cid)
        photos_manifest: list[dict] = []
        image_shas: list[str] = []
        image_failures: list[dict] = []
        avatar_sha: str | None = None
        video_poster_saved = 0
        ordinal = 0

        for res in media_results:
            if res.status != "saved" or res.data is None or res.meta is None or res.ext is None:
                if res.candidate.role != "avatar":
                    image_failures.append(
                        {
                            "owner": res.candidate.owner,
                            "role": res.candidate.role,
                            "ordinal": res.candidate.ordinal,
                            "reason": res.reason or "download_failed",
                        }
                    )
                continue
            if res.candidate.role == "avatar":
                staged.write_artifact(
                    "x_avatar",
                    f"avatar{res.ext}",
                    res.data,
                    mime=res.mime or res.meta.mime,
                    subdir="assets",
                )
                avatar_sha = res.sha256
                continue
            ordinal += 1
            art = staged.write_artifact(
                "image",
                f"x-{ordinal:04}{res.ext}",
                res.data,
                mime=res.mime or res.meta.mime,
                subdir="assets",
            )
            image_shas.append(res.sha256 or "")
            if res.candidate.role == "video_poster":
                video_poster_saved += 1
            photos_manifest.append(
                {
                    "ordinal": ordinal,
                    "source_url": safe_provenance_url(res.candidate.url),
                    "path": art.path,
                    "status": "saved",
                    "reason": None,
                    "format": res.meta.format,
                    "width": res.meta.width,
                    "height": res.meta.height,
                    "frames": res.meta.frames,
                }
            )
            label = _rich_media_label(clip, res)
            full_text = (
                f"{full_text}\n\n![{label} {ordinal}]({art.path})"
                if full_text
                else f"![{label} {ordinal}]({art.path})"
            )

        if not blocks:
            if not photos_manifest:
                raise ValueError("media_only_unavailable")
            placeholder = "（纯图帖，见已保存配图）"
            add_blocks(placeholder, "main", clip.main.id)
            if not full_text:
                full_text = placeholder

        docs, dropped = finalize_blocks(blocks)
        if dropped or not docs:
            raise ValueError("incomplete source")

        staged.write_artifact("source_text", "source-text.md", full_text, mime="text/plain")
        if clip.comments:
            discussion = {
                "v": 1,
                "tweet_id": clip.main.id,
                "comments": [
                    {
                        "id": c.id,
                        "url": c.url,
                        "handle": c.handle,
                        "author_name": c.author_name or f"@{c.handle}",
                        "text": c.text,
                    }
                    for c in clip.comments
                ],
            }
            staged.write_artifact(
                "x_discussion",
                "x-discussion.json",
                json.dumps(discussion, ensure_ascii=False, separators=(",", ":")),
                mime="application/json",
            )

        non_avatar_total = sum(1 for c in clip.media if c.role != "avatar")
        fingerprint = _rich_fingerprint(clip, image_shas, avatar_sha)
        snapshot_meta = {
            "v": 1,
            "mode": clip.mode,
            "tweet_id": clip.main.id,
            "scope": clip.scope,
            "expanded": clip.main.expanded,
            "has_video": clip.has_video,
            "has_quote": clip.quote is not None,
            "truncated": clip.truncated,
            "main_chars": len(clip.main.text),
            "main_sha256": _sha256_text(clip.main.text),
            "quote_id": clip.quote.id if clip.quote else "",
            "quote_url": clip.quote.url if clip.quote else "",
            "quote_chars": len(clip.quote.text) if clip.quote else 0,
            "quote_sha256": _sha256_text(clip.quote.text) if clip.quote else None,
            "canonical_body_sha256": _sha256_text(canonical_text),
            "reply_ids": [r.id for r in clip.replies],
            "reply_digests": {r.id: _sha256_text(r.text) for r in clip.replies},
            "reply_chars": {r.id: len(r.text) for r in clip.replies},
            "comment_digests": {c.id: _sha256_text(c.text) for c in clip.comments},
            "comment_chars": {c.id: len(c.text) for c in clip.comments},
            "comment_count": len(clip.comments),
            "media_url_digests": _media_url_digests(clip),
            "image_total": non_avatar_total,
            "image_saved": len(image_shas),
            "image_failed": len(image_failures),
            "video_poster_saved": video_poster_saved,
            "image_sha256s": image_shas,
            "image_failures": image_failures,
            "avatar_sha256": avatar_sha,
            "fingerprint": fingerprint,
        }
        staged.write_artifact(
            "x_snapshot",
            "x-snapshot.json",
            json.dumps(snapshot_meta, ensure_ascii=False, separators=(",", ":")),
            mime="application/json",
        )

        missing = ["x_browser_detail" if clip.scope == "detail" else "x_browser_card"]
        if not clip.main.expanded:
            missing.append("x_main_truncated")
        if clip.has_video:
            missing.append("x_video_not_downloaded")
        if image_failures:
            missing.append("x_images_partial")
        if clip.truncated:
            missing.append("x_payload_truncated")

        platform, native, part = identity.identity.dedup_key()
        manifest = {
            "schema_version": 1,
            "resource_id": rid,
            "capture_id": cid,
            "submitted_url": source,
            "resolved_page_url": None,
            "canonical_identity": {"platform": platform, "native_id": native, "part_id": part},
            "content_type": "article",
            "access_state": "authenticated",
            "captured_at": stamp,
            "published_at": None,
            "provenance": {
                "adapter": "browser_x",
                "adapter_revision": "1",
                "method": clip.mode,
            },
            "coverage": {"mode": "full_text", "complete": False, "missing": missing},
            "permissions": {"asr": False, "vision": False, "cloud_processing": False},
            "artifacts": [dataclasses.asdict(a) for a in staged.artifacts],
            "images": photos_manifest,
            "relations": [],
        }
        staged.write_manifest(manifest)
        staged.finish()
        article = ExtractedArticle(title, author, None, "", full_text, [])
        try:
            register_article_capture(
                db,
                adapter="browser_x",
                job_id=None,
                resource_id=rid,
                capture_id=cid,
                submitted_url=source,
                resolved_page_url=None,
                captured_at=stamp,
                published_at=None,
                adapter_revision="1",
                coverage_complete=False,
                missing=missing,
                capture_rel_dir=f"objects/{rid}/captures/{cid}",
                writer=staged,
                article=article,
                doc_result=ExtractResult(docs),
                access_state="authenticated",
                coverage_mode="full_text",
            )
            register_stage_jobs(db, rid, cid, kinds=("index",))
            organize.add_tag(db, rid, CLIP_TAG)
            if clip.mode in BOOKMARKS:
                organize.add_tag(db, rid, BOOKMARK_TAG)
            for tag in clip.tags:
                if tag not in (CLIP_TAG, BOOKMARK_TAG):
                    organize.add_tag(db, rid, tag)
            note = notes.attach_note(db, rid, clip.note)
            journal_payload = json.dumps(
                {
                    "resource_id": rid,
                    "capture_id": cid,
                    "previous": previous_cid,
                    "created_resource": created_resource,
                    "manifest": (
                        old_manifest_bytes.hex() if old_manifest_bytes is not None else None
                    ),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            atomic_write_bytes(pending_file, journal_payload)
            staged.capture_dir.rename(writer.capture_dir)
            for photo in photos_manifest:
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
            recover_pending_browser_x(db, cfg.library_root)
            raise
        pending_file.unlink(missing_ok=True)
    return cid, fingerprint, bool(note and note.created)


def save_rich_x_clip(
    cfg: LibraryConfig,
    clip: RichXClip,
    *,
    transport: httpx.BaseTransport | None = None,
    receipt_out: dict[str, object] | None = None,
) -> str:
    """Save a v2 structured X post with isolated comments and verified static media."""
    policy = load_policy(cfg.policy_path)
    engine = PolicyEngine(policy)
    identity = parse(strip_tracking_params(clip.url))
    key = identity.identity
    source = key.native_id if key.platform == "web" else identity.submitted_url
    if not public_link(source) or not x_status_url(source):
        raise ValueError("invalid source")
    has_content = bool(
        clip.main.text
        or clip.quote
        or clip.has_video
        or any(item.role != "avatar" for item in clip.media)
    )
    text_present = bool(clip.main.text or clip.quote or clip.replies)
    uri = cfg.catalog_path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if current_version(db) != max(MIGRATIONS):
            return "not_ready"
        existing = _existing(db, identity)
        if existing and existing["removed_at"]:
            return "removed"
        should_download = has_content
        if existing:
            selected = select_captures(
                db, [existing["resource_id"]], library_root=cfg.library_root
            ).get(existing["resource_id"])
            if selected and selected.body_available:
                cap_row = db.execute(
                    "SELECT adapter FROM captures WHERE capture_id=?", (selected.capture_id,)
                ).fetchone()
                if cap_row and cap_row["adapter"] == "x_vault" and clip.mode == "bookmark_rich":
                    should_download = False
                elif cap_row and cap_row["adapter"] == "browser_x":
                    old_snap = _load_existing_snapshot(
                        db, cfg, existing["resource_id"], selected.capture_id
                    )
                    if (
                        old_snap
                        and clip.mode == "bookmark_rich"
                        and _snapshot_matches_input(clip, old_snap)
                    ):
                        should_download = False
        if should_download:
            from siftark.service.x_media import download_x_media

            media_results = download_x_media(
                clip.media, guard=NetworkGuard(policy), transport=transport
            )
        else:
            media_results = []
        saved_non_avatar = any(
            r.status == "saved" and r.data is not None and r.candidate.role != "avatar"
            for r in media_results
        )
        if receipt_out is not None:
            receipt_out["images_saved"] = sum(
                1 for r in media_results if r.status == "saved" and r.candidate.role != "avatar"
            )
            receipt_out["images_failed"] = sum(
                1 for r in media_results if r.status != "saved" and r.candidate.role != "avatar"
            )
            receipt_out["queued_capture"] = False
        effective_content = (
            text_present or saved_non_avatar or (not should_download and has_content)
        )

        with (
            browser_write_window(cfg.library_root, timeout=3),
            capture_publish_lock(cfg.library_root, timeout=10.0),
        ):
            db.execute("BEGIN IMMEDIATE")
            committed = False
            try:
                recover_pending_browser_x(db, cfg.library_root)
                existing = _existing(db, identity)
                if existing and existing["removed_at"]:
                    db.rollback()
                    return "removed"
                rid = existing["resource_id"] if existing else new_ulid()
                if not existing:
                    db.execute(
                        """INSERT INTO resources
                           (resource_id,platform,native_id,part_id,content_type,save_intent)
                           VALUES (?,?,?,?,?,?)""",
                        (rid, *identity.identity.dedup_key(), "unknown", None),
                    )
                current = (
                    select_captures(db, [rid], library_root=cfg.library_root).get(rid)
                    if existing
                    else None
                )
                status = "exists"
                if not effective_content:
                    if not current:
                        db.execute(
                            """INSERT INTO captures(capture_id,resource_id,submitted_url,
                               captured_at,access_state,adapter,adapter_revision,coverage_mode,
                               coverage_complete,dir)
                               VALUES (?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),
                                       'client_required','browser_clip','1','metadata_only',0,'')""",
                            (new_ulid(), rid, source),
                        )
                        status = "needs_content"
                    else:
                        status = "exists"
                    organize.add_tag(db, rid, CLIP_TAG)
                    if clip.mode in BOOKMARKS:
                        organize.add_tag(db, rid, BOOKMARK_TAG)
                    for tag in clip.tags:
                        if tag not in (CLIP_TAG, BOOKMARK_TAG):
                            organize.add_tag(db, rid, tag)
                    note = notes.attach_note(db, rid, clip.note)
                    db.commit()
                    committed = True
                    return "annotated" if status == "exists" and note and note.created else status

                cap_adapter = None
                if current and current.body_available:
                    row = db.execute(
                        "SELECT adapter FROM captures WHERE capture_id=?", (current.capture_id,)
                    ).fetchone()
                    cap_adapter = row["adapter"] if row else None
                if cap_adapter == "x_vault" and clip.mode == "bookmark_rich":
                    skip_store = True
                    status = "exists"
                else:
                    skip_store = False
                    if (
                        cap_adapter == "browser_clip"
                        and current is not None
                        and clip.mode == "bookmark_rich"
                    ):
                        old_len = _load_legacy_source_text_len(db, cfg, rid, current.capture_id)
                        if old_len > 0 and len(clip.main.text.strip()) < old_len:
                            skip_store = True
                            status = "kept"
                    elif cap_adapter == "browser_x" and current is not None:
                        old_snap = _load_existing_snapshot(db, cfg, rid, current.capture_id)
                        if old_snap:
                            if not should_download:
                                skip_store = True
                                status = (
                                    "exists" if _snapshot_matches_input(clip, old_snap) else "kept"
                                )
                            else:
                                img_shas = [
                                    r.sha256 or ""
                                    for r in media_results
                                    if r.status == "saved" and r.candidate.role != "avatar"
                                ]
                                av_sha = next(
                                    (
                                        r.sha256
                                        for r in media_results
                                        if r.status == "saved" and r.candidate.role == "avatar"
                                    ),
                                    None,
                                )
                                fp = _rich_fingerprint(clip, img_shas, av_sha)
                                if fp == old_snap.get("fingerprint"):
                                    skip_store = True
                                    status = "exists"
                                elif clip.mode == "bookmark_rich" and not _is_rich_additive(
                                    clip, old_snap, img_shas, av_sha
                                ):
                                    skip_store = True
                                    status = "kept"
                if not skip_store:
                    _, _, note_created = _store_rich_x(
                        db,
                        cfg,
                        engine,
                        rid,
                        identity,
                        source,
                        clip,
                        media_results,
                        previous_cid=current.capture_id if current else None,
                        created_resource=not existing,
                    )
                    committed = True
                    status = "updated" if existing else "saved"
                    return status
                organize.add_tag(db, rid, CLIP_TAG)
                if clip.mode in BOOKMARKS:
                    organize.add_tag(db, rid, BOOKMARK_TAG)
                for tag in clip.tags:
                    if tag not in (CLIP_TAG, BOOKMARK_TAG):
                        organize.add_tag(db, rid, tag)
                note = notes.attach_note(db, rid, clip.note)
                db.commit()
                committed = True
                return "annotated" if status == "exists" and note and note.created else status
            except BaseException:
                if not committed:
                    db.rollback()
                raise
