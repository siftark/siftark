"""Bounded native view models. Reuse the same selected versions as the web reader."""

from __future__ import annotations

import json
import queue
import re
import sqlite3
import threading
import weakref
from collections import Counter, OrderedDict
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlsplit

from pydantic import Field

from siftark.agent import store
from siftark.application.appearance import saved_theme
from siftark.application.brief import excerpt, linkify_summary_positions
from siftark.application.connections import summary as connection_summary
from siftark.application.experience import (
    LEGACY_BROWSER_ADAPTERS,
    ai_wait_reason,
    batch_stage_progress,
    cached_local_asr_ready,
    count_active_tasks,
    resource_experience,
)
from siftark.application.scopes import search_context
from siftark.application.settings import model_status
from siftark.application.workspace import Workspace
from siftark.catalog.visibility import visible_where
from siftark.contracts.enums import NON_SOURCE_ORIGINS
from siftark.contracts.import_formats import IMPORT_SUFFIXES
from siftark.contracts.records import BROWSER_POST, X_TEXT_ONLY
from siftark.desktop.illustrations import illustrations
from siftark.desktop.media_preview import resolve_card_media, resolve_x_avatar
from siftark.desktop.sources import (
    SourceKind,
    all_sources,
    classify_archetype,
    classify_source,
    extract_x_handle,
    source_badge,
    source_meta_map,
    source_titles,
)
from siftark.export.public_text import safe_excerpt, sanitize_urls_in_text
from siftark.i18n import current_locale, normalize_locale, resolve_localized, t, tr, use_locale
from siftark.identity.parsers import x_status_label
from siftark.plugins import (
    get_license_context,
    get_platform_plugin,
    get_sync_provider,
    get_vault_provider,
    iter_platform_plugins,
    iter_workbench_actions,
)
from siftark.service import organize, progress, read_api, topics, translation
from siftark.service.capture_select import SelectedCapture, select_captures
from siftark.service.image_admission import batch_capture_display_images
from siftark.usage.report import default_timezone, report

PAGE_SIZE = 40
PageNumber = Annotated[int, Field(ge=1, le=1_000_000)]
_UNSET = object()

_SOURCE_CACHE_LOCK = threading.Lock()
_SOURCE_CACHE: weakref.WeakKeyDictionary[
    sqlite3.Connection, tuple[int, int, tuple[str, ...], list[tuple[str, str]]]
] = weakref.WeakKeyDictionary()
_REPAIR_CACHE_LOCK = threading.Lock()
_REPAIR_CACHE: OrderedDict[tuple, int] = OrderedDict()
_REPAIR_INFLIGHT: set[tuple] = set()
_REPAIR_QUEUE: queue.Queue[tuple[weakref.ReferenceType[Any], Path, Path, str, str, tuple]] = (
    queue.Queue(maxsize=32)
)
_REPAIR_THREADS: list[threading.Thread] = []
_REPAIR_POOL_LOCK = threading.Lock()
_REPAIR_MAX_WORKERS = 2
_MAX_VIEW_CACHE = 256


def _read_conn(service: Any):
    conn_fn = getattr(service, "search_connection", None)
    return conn_fn() if callable(conn_fn) else service.catalog_connection()


def _repair_worker() -> None:
    while True:
        svc_ref, root, catalog_path, rid, cid, repair_key = _REPAIR_QUEUE.get()
        try:
            svc = svc_ref()
            if svc is None or not catalog_path.is_file():
                continue
            from siftark.service.article_repair import preview_image_repair

            with _read_conn(svc) as ro_db:
                preview = preview_image_repair(ro_db, root, rid, cid)
            count = preview.missing_images if preview.can_repair else 0
            with _REPAIR_CACHE_LOCK:
                _REPAIR_CACHE[repair_key] = count
                _REPAIR_CACHE.move_to_end(repair_key)
                while len(_REPAIR_CACHE) > _MAX_VIEW_CACHE:
                    _REPAIR_CACHE.popitem(last=False)
        except Exception:  # noqa: BLE001 — background precheck never breaks article reads
            pass
        finally:
            with _REPAIR_CACHE_LOCK:
                _REPAIR_INFLIGHT.discard(repair_key)
            _REPAIR_QUEUE.task_done()


def _schedule_image_repair_check(
    service: Any, root: Path, catalog_path: Path, rid: str, cid: str, repair_key: tuple
) -> None:
    if not catalog_path.is_file():
        return
    try:
        svc_ref = weakref.ref(service)
    except TypeError:
        return
    with _REPAIR_CACHE_LOCK:
        if repair_key in _REPAIR_CACHE or repair_key in _REPAIR_INFLIGHT:
            return
        _REPAIR_INFLIGHT.add(repair_key)
    try:
        _REPAIR_QUEUE.put_nowait((svc_ref, root, catalog_path, rid, cid, repair_key))
    except queue.Full:
        with _REPAIR_CACHE_LOCK:
            _REPAIR_INFLIGHT.discard(repair_key)
        return
    with _REPAIR_POOL_LOCK:
        alive = [th for th in _REPAIR_THREADS if th.is_alive()]
        _REPAIR_THREADS[:] = alive
        while len(_REPAIR_THREADS) < _REPAIR_MAX_WORKERS:
            worker = threading.Thread(
                target=_repair_worker,
                name=f"repair-preview-{len(_REPAIR_THREADS)}",
                daemon=True,
            )
            worker.start()
            _REPAIR_THREADS.append(worker)


def _display_names(
    db: sqlite3.Connection,
    resource_ids: Iterable[str],
    *,
    library_root: Path | None = None,
) -> dict[str, str]:
    # A local rename must not rewrite a citation or enter the Agent's evidence.
    ids = list(dict.fromkeys(resource_ids))
    if not ids:
        return {}
    return {
        rid: sanitize_urls_in_text(override, library_root)
        for rid, override in db.execute(
            "SELECT resource_id, title_override FROM resource_user_state "
            "WHERE resource_id IN (SELECT value FROM json_each(?)) AND title_override IS NOT NULL",
            (json.dumps(ids),),
        )
    }


def source_label(url: str, platform: str, locale: str | None = None) -> str:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    if host:
        return host
    effective = current_locale() if locale is None else normalize_locale(locale)
    builtin = {
        "web": t(effective, "网页", "Web"),
        "image": t(effective, "本地图片", "Local Image"),
        "youtube": "YouTube",
    }
    if platform in builtin:
        return builtin[platform]
    plugin = get_platform_plugin(platform)
    return plugin.localized_label(effective) if plugin is not None else platform


def _classified_resources(db: sqlite3.Connection) -> list[tuple[str, str]]:
    vis = visible_where("r")
    is_persistent_ro = bool(getattr(db, "_siftark_persistent_ro", False))
    can_cache = is_persistent_ro or not getattr(db, "in_transaction", False)
    dv = -1
    tc = 0
    plugin_sig = tuple(p.id for p in iter_platform_plugins())
    if can_cache:
        try:
            weakref.ref(db)
            dv = int(db.execute("PRAGMA data_version").fetchone()[0])
            tc = int(getattr(db, "total_changes", 0))
        except (TypeError, sqlite3.Error, ValueError):
            can_cache = False
    if can_cache:
        with _SOURCE_CACHE_LOCK:
            cached = _SOURCE_CACHE.get(db)
            if (
                cached is not None
                and cached[0] == dv
                and cached[1] == tc
                and cached[2] == plugin_sig
            ):
                return cached[3]
    rows = db.execute(
        f"""SELECT r.resource_id, r.platform, r.content_type, r.native_id
            FROM resources r LEFT JOIN resource_user_state s USING(resource_id)
            WHERE s.removed_at IS NULL AND {vis}"""
    ).fetchall()
    classified = [
        (
            row["resource_id"],
            classify_source(row["native_id"] or "", row["platform"], row["content_type"]),
        )
        for row in rows
    ]
    if can_cache:
        with _SOURCE_CACHE_LOCK:
            _SOURCE_CACHE[db] = (dv, tc, plugin_sig, classified)
    return classified


def _source_counts(db: sqlite3.Connection, locale: str | None = None) -> list[dict]:
    counts = Counter(kind for _rid, kind in _classified_resources(db))
    titles = source_titles(locale)
    return [
        {"id": key, "title": titles.get(key, key), "count": counts[key]}
        for key in all_sources()
        if counts[key] > 0
    ]


def _matching_source_ids(db: sqlite3.Connection, source: SourceKind) -> tuple[str, ...]:
    return tuple(rid for rid, kind in _classified_resources(db) if kind == source)


def _load_embedded_media(
    db: sqlite3.Connection,
    root: Path,
    rid: str,
    cid: str | None,
    *,
    artifact_path: object = _UNSET,
) -> list[dict]:
    """Load embedded video/channels children tied to this capture or parent article."""
    from siftark.service.image_admission import safe_registered_artifact_path

    locale = current_locale()
    if cid:
        rel_path: str | None
        if artifact_path is not _UNSET:
            rel_path = artifact_path if isinstance(artifact_path, str) else None
        else:
            row = db.execute(
                "SELECT path FROM artifacts WHERE capture_id=? AND kind='embedded_media' LIMIT 1",
                (cid,),
            ).fetchone()
            rel_path = row["path"] if row else None
        if rel_path:
            target = safe_registered_artifact_path(
                root, rid, cid, rel_path, require_capture_subtree=True
            )
            if target is not None:
                try:
                    if target.stat().st_size <= 262_144:
                        payload = json.loads(target.read_text(encoding="utf-8"))
                        raw_items = payload.get("items") if isinstance(payload, dict) else None
                        if isinstance(raw_items, list):
                            out: list[dict] = []
                            for entry in raw_items[:20]:
                                if not isinstance(entry, dict):
                                    continue
                                child_id = entry.get("resource_id")
                                platform = str(entry.get("platform") or "")
                                native_ref = str(entry.get("native_ref") or "")
                                has_cap = (
                                    bool(
                                        db.execute(
                                            """SELECT 1 FROM captures c
                                               LEFT JOIN resource_user_state s
                                                 ON s.resource_id=c.resource_id
                                               WHERE c.resource_id=? AND s.removed_at IS NULL
                                               LIMIT 1""",
                                            (child_id,),
                                        ).fetchone()
                                    )
                                    if isinstance(child_id, str) and child_id
                                    else False
                                )
                                plugin_ref = get_platform_plugin(platform)
                                label = (
                                    tr(
                                        f"内嵌{plugin_ref.localized_label(locale)}",
                                        f"Embedded {plugin_ref.localized_label(locale)}",
                                    )
                                    if plugin_ref is not None
                                    else tr("内嵌媒体", "Embedded Media")
                                )
                                out.append(
                                    {
                                        "kind": str(entry.get("kind") or platform),
                                        "platform": platform,
                                        "native_ref": native_ref,
                                        "label": label,
                                        "note": (
                                            tr(
                                                "已独立收录，点击查看",
                                                "Saved separately — click to open",
                                            )
                                            if has_cap
                                            else tr(
                                                "文章内嵌媒体引用，未自动下载",
                                                "Embedded media reference; "
                                                "not downloaded automatically",
                                            )
                                        ),
                                        "resource_id": child_id if has_cap else None,
                                        "has_capture": has_cap,
                                    }
                                )
                            return out
                except (OSError, ValueError):
                    pass
    rows = db.execute(
        """SELECT r.resource_id, r.platform, r.native_id,
                  EXISTS (SELECT 1 FROM captures c
                          WHERE c.resource_id=r.resource_id
                            AND s.removed_at IS NULL) AS has_cap
           FROM relations rel
           JOIN resources r ON r.resource_id=rel.src_resource_id
           LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id
           WHERE rel.dst_resource_id=? AND rel.type='embedded_in'
           ORDER BY r.created_at, r.resource_id LIMIT 20""",
        (rid,),
    ).fetchall()
    out_rows = []
    for row in rows:
        plugin_ref = get_platform_plugin(row["platform"])
        lbl = (
            tr(
                f"内嵌{plugin_ref.localized_label(locale)}",
                f"Embedded {plugin_ref.localized_label(locale)}",
            )
            if plugin_ref is not None
            else tr("内嵌媒体", "Embedded Media")
        )
        out_rows.append(
            {
                "kind": row["platform"],
                "platform": row["platform"],
                "native_ref": row["native_id"],
                "label": lbl,
                "note": (
                    tr("已独立收录，点击查看", "Saved separately — click to open")
                    if row["has_cap"]
                    else tr(
                        "文章内嵌媒体引用，未自动下载",
                        "Embedded media reference; not downloaded automatically",
                    )
                ),
                "resource_id": row["resource_id"] if row["has_cap"] else None,
                "has_capture": bool(row["has_cap"]),
            }
        )
    return out_rows


def _load_discussion_comments(
    db: sqlite3.Connection,
    root: Path,
    rid: str,
    cid: str | None,
    *,
    artifact_path: object = _UNSET,
) -> list[dict]:
    if not cid:
        return []
    if artifact_path is not _UNSET:
        rel = artifact_path if isinstance(artifact_path, str) else None
    else:
        row = db.execute(
            "SELECT path FROM artifacts WHERE capture_id=? "
            "AND kind IN ('x_discussion', 'post_discussion') "
            "ORDER BY CASE kind WHEN 'x_discussion' THEN 0 ELSE 1 END, created_at DESC LIMIT 1",
            (cid,),
        ).fetchone()
        rel = row["path"] if row else None
    if not rel:
        return []
    from siftark.service.image_admission import safe_registered_artifact_path

    target = safe_registered_artifact_path(root, rid, cid, rel, require_capture_subtree=True)
    if target is None:
        return []
    try:
        if target.stat().st_size > 1_048_576:
            return []
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw_comments = payload.get("comments") if isinstance(payload, dict) else None
    if not isinstance(raw_comments, list):
        return []
    comments: list[dict] = []
    for item in raw_comments[:60]:
        if not isinstance(item, dict):
            continue
        cid_s = item.get("id")
        text = item.get("text")
        if not (isinstance(cid_s, str) and cid_s and isinstance(text, str) and text):
            continue
        handle = item.get("handle") if isinstance(item.get("handle"), str) else ""
        url = item.get("url") if isinstance(item.get("url"), str) else ""
        author_name = item.get("author_name") if isinstance(item.get("author_name"), str) else ""
        name = author_name or (f"@{handle}" if handle else tr("用户", "User"))
        comments.append(
            {
                "id": cid_s,
                "handle": handle,
                "author_name": name,
                "url": url,
                "text": text,
            }
        )
    return comments


def _block_role(meta: object) -> str | None:
    if not isinstance(meta, dict):
        return None
    role = meta.get("x_role")
    return role if role in {"main", "quote", "reply"} else None


def _block_post(meta: object) -> str | None:
    if not isinstance(meta, dict):
        return None
    post_id = meta.get("x_post")
    if isinstance(post_id, str) and post_id.isdigit() and 1 <= len(post_id) <= 20:
        return post_id
    return None


def _time_precision(meta: object) -> str | None:
    if not isinstance(meta, dict):
        return None
    val = meta.get("timecode_precision")
    return val if val in {"exact", "approximate", "unknown", "approx", "none"} else None


def _load_repo_profile(
    db: sqlite3.Connection,
    root: Path,
    rid: str,
    cid: str | None,
    *,
    artifact_path: object = _UNSET,
) -> dict | None:
    if not cid:
        return None
    if artifact_path is not _UNSET:
        rel_path = artifact_path if isinstance(artifact_path, str) else None
    else:
        row = db.execute(
            "SELECT path FROM artifacts WHERE capture_id=? AND kind='repository_profile' "
            "ORDER BY created_at DESC, artifact_id DESC LIMIT 1",
            (cid,),
        ).fetchone()
        rel_path = row["path"] if row and isinstance(row["path"], str) else None
    if not rel_path:
        return None
    from siftark.service.image_admission import safe_registered_artifact_path

    target = safe_registered_artifact_path(
        root, rid, cid, rel_path, require_capture_subtree=True
    )
    if target is None:
        return None
    try:
        if target.stat().st_size > 262_144:
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("full_name"), str):
        return None
    full_name = data["full_name"]
    parts = full_name.split("/")
    if (
        len(parts) != 2
        or parts[1] in (".", "..")
        or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", parts[0])
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", parts[1])
    ):
        return None
    return {
        "full_name": full_name,
        "description": data.get("description") if isinstance(data.get("description"), str) else "",
        "language": data.get("language") if isinstance(data.get("language"), str) else None,
        "license": data.get("license") if isinstance(data.get("license"), str) else None,
        "default_branch": (
            data.get("default_branch") if isinstance(data.get("default_branch"), str) else None
        ),
        "stars": (
            data["stars"]
            if isinstance(data.get("stars"), int) and not isinstance(data.get("stars"), bool)
            else None
        ),
        "forks": (
            data["forks"]
            if isinstance(data.get("forks"), int) and not isinstance(data.get("forks"), bool)
            else None
        ),
        "open_issues": (
            data["open_issues"]
            if isinstance(data.get("open_issues"), int)
            and not isinstance(data.get("open_issues"), bool)
            else None
        ),
        "topics": [t for t in (data.get("topics") or ()) if isinstance(t, str)][:12],
        "captured_at": (
            data.get("captured_at") if isinstance(data.get("captured_at"), str) else None
        ),
        "source": data.get("source") if isinstance(data.get("source"), str) else None,
    }


def _parse_missing(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    if isinstance(parsed, list) and all(isinstance(v, str) for v in parsed):
        return tuple(parsed)
    return ()


def navigation(workspace: Workspace) -> dict:
    service = workspace.service
    locale = normalize_locale(getattr(workspace, "locale", None) or current_locale())
    with use_locale(locale), _read_conn(service) as db:
        vis = visible_where("r")
        count = db.execute(
            f"""SELECT count(*) AS total, count(*) FILTER (WHERE s.pinned=1) AS pinned,
                count(*) FILTER (WHERE coalesce(s.read_status,'unread')='unread') AS unread
                FROM resources r LEFT JOIN resource_user_state s USING(resource_id)
                WHERE s.removed_at IS NULL AND {vis}"""
        ).fetchone()
        vault_provider = get_vault_provider()
        vault_enabled = bool(
            not workspace.sample
            and vault_provider is not None
            and vault_provider.is_configured()
        )
        vault_prefix = (
            vault_provider.workbench_url_prefix()
            if vault_enabled and vault_provider is not None and vault_provider.workbench_url_prefix
            else None
        )
        plugins = iter_platform_plugins()
        embed_rules: list[dict[str, str]] = []
        seen_embeds: set[tuple[str, str, str]] = set()
        for p in plugins:
            candidates = []
            if p.embed_rule is not None:
                candidates.append(p.embed_rule)
            if p.embed_rules:
                candidates.extend(p.embed_rules)
            for rule in candidates:
                key = (rule.provider, rule.host, rule.path)
                if key in seen_embeds:
                    continue
                seen_embeds.add(key)
                embed_rules.append(
                    {
                        "provider": rule.provider,
                        "host": rule.host,
                        "path": rule.path,
                    }
                )
        sync_provider = get_sync_provider()
        license_ctx = get_license_context()
        edition_badge = (
            resolve_localized(license_ctx.badge_labels, license_ctx.edition, locale=locale)
            if license_ctx.tier != "oss"
            else None
        )
        workbench_actions = [
            {
                "id": act.id,
                "bridge_op": act.bridge_op,
                "placement": act.placement,
                "label": act.localized_label(locale),
                "icon_key": act.icon_key,
                "readonly": bool(act.readonly),
                "requires_confirmation": bool(act.requires_confirmation),
                "platforms": sorted(act.platforms),
            }
            for act in iter_workbench_actions()
        ]
        features = {
            "vault_enabled": vault_enabled,
            "vault_label": (
                vault_provider.localized_display_name(locale)
                if vault_enabled and vault_provider is not None
                else t(locale, "归档资料", "Archived Items")
            ),
            "vault_workbench_prefix": vault_prefix,
            "external_url_prefixes": [
                prefix
                for p in plugins
                for prefix in p.external_url_prefixes
                if isinstance(prefix, str) and prefix.startswith("https://")
            ],
            "asr_platforms": [
                {"id": p.id, "title": p.localized_label(locale), "count": 0}
                for p in plugins
                if p.supports_local_asr
            ],
            "embed_rules": embed_rules,
            "sync_enabled": sync_provider is not None,
            "sync_label": (
                sync_provider.localized_display_name(locale) if sync_provider is not None else None
            ),
            "edition_badge": edition_badge,
            "workbench_actions": workbench_actions,
            "library_root": str(service.cfg.library_root),
            "sample": bool(workspace.sample),
        }
        return {
            **dict(count),
            "ui_language": locale,
            "notebook_count": db.execute(
                """SELECT count(*) FROM user_notes n
                   LEFT JOIN resource_user_state s USING(resource_id)
                   WHERE n.kind='note' AND n.status='active' AND n.author='user'
                     AND s.removed_at IS NULL"""
            ).fetchone()[0],
            "sources": _source_counts(db, locale=locale),
            "source_meta": source_meta_map(),
            "features": features,
            "topics": [
                {"id": tp.topic_id, "title": tp.title, "count": tp.member_count}
                for tp in topics.list_topics(db)
            ],
            "chats": [
                {"id": item["session_id"], "title": item["title"]} for item in store.recent(db, {})
            ],
            "imports": IMPORT_SUFFIXES,
            "theme": saved_theme(service.cfg.library_root),
            "connections": None if workspace.sample else connection_summary(service.policy),
            "model": service.policy.llm.model if service.policy.llm else "",
            "ai_ready": not workspace.sample
            and (workspace.agent.model is not None or ai_wait_reason(service) is None),
            "pending_actions_count": (
                0
                if workspace.sample
                else db.execute(
                    "SELECT count(*) FROM action_requests WHERE state='pending_confirmation'"
                ).fetchone()[0]
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_requests'"
                ).fetchone()
                else 0
            ),
            "active_tasks_count": count_active_tasks(db, sample=workspace.sample),
        }


def shelf(
    workspace: Workspace,
    section: Literal["all", "pinned", "unread"] = "all",
    topic: str | None = None,
    page: PageNumber = 1,
    source: SourceKind | None = None,
    *,
    pinned_only: bool = False,
    unread_only: bool = False,
    tag: str | None = None,
    sort: Literal["created", "captured", "title"] = "created",
    order: Literal["asc", "desc"] = "desc",
) -> dict:
    root = workspace.service.cfg.library_root
    with _read_conn(workspace.service) as db:
        matched_ids = _matching_source_ids(db, source) if source is not None else None
        cleaned_tag = tag.strip() if isinstance(tag, str) and tag.strip() else None
        filters = organize.ResourceFilters(
            pinned_only=(section == "pinned") or pinned_only,
            read_status="unread" if (section == "unread" or unread_only) else None,
            topic_id=topic,
            tag=cleaned_tag,
            resource_ids=matched_ids,
        )
        result = organize.list_resources(
            db, filters=filters, sort=sort, order=order, page=page, page_size=PAGE_SIZE
        )
        # Keep card previews, thumbnails, and the inline reader bound to the same capture.
        selected = select_captures(db, [i.resource_id for i in result.items], library_root=root)
        capture_by_rid = {
            i.resource_id: (
                selected[i.resource_id].capture_id
                if i.resource_id in selected
                else i.latest_capture_id
            )
            for i in result.items
        }
        # One bounded query for previews, never run the activity/asset pipeline per row.
        post_tags = (
            X_TEXT_ONLY,
            BROWSER_POST,
            "x_thread_unverified",
            "x_browser_card",
            "x_browser_detail",
        )
        post_tag_set = set(post_tags)
        all_cids = list(dict.fromkeys(cid for cid in capture_by_rid.values() if cid))
        images_by_cid = (
            batch_capture_display_images(db, root, all_cids) if all_cids else {}
        )
        avatar_by_cid: dict[str, str] = {}
        if all_cids:
            for art in db.execute(
                "SELECT capture_id, path FROM artifacts "
                "WHERE capture_id IN (SELECT value FROM json_each(?)) AND kind='x_avatar'",
                (json.dumps(all_cids),),
            ):
                avatar_by_cid.setdefault(art["capture_id"], art["path"])
        previews = {
            row["resource_id"]: row
            for row in db.execute(
                """WITH page AS (
                     SELECT json_extract(value,'$[0]') AS rid,
                            json_extract(value,'$[1]') AS cid
                     FROM json_each(:captures)
                   ), posts AS (
                     SELECT sc.capture_id
                     FROM page JOIN captures sc ON sc.capture_id=page.cid
                     WHERE json_valid(sc.missing)
                       AND json_type(sc.missing)='array'
                       AND NOT EXISTS (
                           SELECT 1 FROM json_each(sc.missing) jt WHERE jt.type<>'text'
                       )
                       AND EXISTS (
                           SELECT 1 FROM json_each(sc.missing) jt
                           WHERE jt.value IN (SELECT value FROM json_each(:post_tags))
                       )
                   ), excerpts AS (
                     SELECT d.capture_id, substr(d.text,1,1024) AS excerpt,
                            row_number() OVER (
                                PARTITION BY d.capture_id
                                ORDER BY CASE json_extract(d.meta,'$.x_role')
                                    WHEN 'main' THEN 0
                                    WHEN 'quote' THEN 2
                                    WHEN 'reply' THEN 3
                                    ELSE 1 END,
                                    d.ord, d.doc_id
                            ) AS pos
                     FROM documents d
                     WHERE d.capture_id IN (SELECT cid FROM page)
                       AND (d.derivation_id IS NULL OR d.derivation_id IN (
                           SELECT derivation_id FROM derived_sets
                           WHERE capture_id=d.capture_id AND kind='extraction' AND is_current=1))
                       AND coalesce(d.origin,'') NOT IN (SELECT value FROM json_each(:excluded))
                       AND d.kind IS NOT 'heading'
                       AND (length(trim(d.text))>12
                            OR d.capture_id IN (SELECT capture_id FROM posts))
                   ), replies AS (
                     SELECT d.capture_id,
                            COUNT(DISTINCT json_extract(d.meta,'$.x_post')) AS reply_count
                     FROM documents d
                     WHERE d.capture_id IN (SELECT cid FROM page)
                       AND json_extract(d.meta,'$.x_role')='reply'
                       AND json_extract(d.meta,'$.x_post') IS NOT NULL
                       AND (d.derivation_id IS NULL OR d.derivation_id IN (
                           SELECT derivation_id FROM derived_sets
                           WHERE capture_id=d.capture_id AND kind='extraction' AND is_current=1))
                     GROUP BY d.capture_id
                   )
                   SELECT r.resource_id, r.native_id, sc.missing AS capture_missing,
                          sc.captured_at AS capture_date, sc.adapter AS capture_adapter,
                          e.excerpt, coalesce(rp.reply_count, 0) AS reply_count,
                          EXISTS (
                              SELECT 1 FROM artifacts a
                              WHERE a.capture_id=page.cid AND a.kind='summary'
                          ) AS capture_has_summary,
                          EXISTS (
                              SELECT 1 FROM user_notes un
                              WHERE un.resource_id=page.rid AND un.kind='tag'
                                AND un.status='active' AND un.author='user'
                                AND un.body='X 书签'
                          ) AS x_bookmark
                   FROM page JOIN resources r ON r.resource_id=page.rid
                   LEFT JOIN captures sc ON sc.capture_id=page.cid
                   LEFT JOIN excerpts e ON e.capture_id=page.cid AND e.pos=1
                   LEFT JOIN replies rp ON rp.capture_id=page.cid""",
                {
                    "captures": json.dumps(
                        [(i.resource_id, capture_by_rid[i.resource_id]) for i in result.items]
                    ),
                    "post_tags": json.dumps(post_tags),
                    "excluded": json.dumps(sorted(NON_SOURCE_ORIGINS)),
                },
            )
        }
        from siftark.service.resource_state import is_video_resource

        local_ready = cached_local_asr_ready(
            workspace.service.policy, sample=workspace.sample
        )
        progress_by_rid = batch_stage_progress(
            db,
            workspace.service,
            [i.resource_id for i in result.items],
            selections=selected,
            local_ready=local_ready,
            worker_running=workspace.stages.running(),
            paused=workspace.runner.paused(),
            sample=workspace.sample,
        )
        rows = []
        for item in result.items:
            preview = previews[item.resource_id]
            cid = capture_by_rid[item.resource_id]
            native_id = preview["native_id"] or ""
            host = source_label(native_id, item.platform)
            source_kind = classify_source(native_id, item.platform, item.content_type)
            badge = source_badge(source_kind, host)
            raw_title = item.effective_title or x_status_label(native_id) or host
            title = sanitize_urls_in_text(raw_title, root)
            safe_override = (
                sanitize_urls_in_text(item.title_override, root) if item.title_override else None
            )
            raw_excerpt = preview["excerpt"] or ""
            redacted_excerpt = safe_excerpt(raw_excerpt, 0, min(len(raw_excerpt), 220), root)
            sample = " ".join(redacted_excerpt.split())[:170].rstrip()
            missing = (
                _parse_missing(preview["capture_missing"])
                if preview["capture_missing"] is not None
                else item.missing
            )
            is_post = bool(post_tag_set & set(missing))
            if is_post and sample:
                # The stored title contains the opening words for search. In a
                # two-line shelf they already appear directly under the byline.
                title = safe_override or sanitize_urls_in_text(item.author, root) or title
                sample = re.sub(r"\s+https://t\.co/[A-Za-z0-9]+$", "", sample)
            if sample == " ".join(title.split()):
                sample = ""
            handle = extract_x_handle(native_id, item.author) if source_kind == "x" else None
            author = item.author or (f"@{handle}" if handle else None)
            if source_kind == "x":
                if safe_override:
                    headline = safe_override
                elif sample:
                    headline = sample[:72].rstrip() + ("…" if len(sample) > 72 else "")
                else:
                    headline = title
            else:
                headline = title
            avatar = (
                resolve_x_avatar(
                    handle,
                    sample=workspace.sample,
                    db=db,
                    root=root,
                    rid=item.resource_id,
                    cid=cid,
                    avatar_rel_path=avatar_by_cid.get(cid),
                )
                if source_kind == "x"
                else None
            )
            thumbnail, thumbnail_contain, media_count = resolve_card_media(
                db,
                root,
                item.resource_id,
                cid,
                sample=workspace.sample,
                is_video=is_video_resource(item.content_type, item.platform),
                adapter=preview["capture_adapter"] or "",
                pictures=images_by_cid.get(cid, ()) if cid else (),
            )
            sp = progress_by_rid.get(item.resource_id) or {}
            card_status = "" if workspace.sample else str(sp.get("status") or "")
            card_status_label = "" if workspace.sample else str(sp.get("label") or "")
            card_progress = None if workspace.sample else sp.get("progress")
            card_date = (preview["capture_date"] or item.created_at)[:10]
            rows.append(
                {
                    "id": item.resource_id,
                    "capture": cid,
                    "title": title,
                    "headline": headline,
                    "date": card_date,
                    "host": host,
                    "source_kind": source_kind,
                    "source_label": badge,
                    "content_archetype": classify_archetype(
                        source_kind,
                        item.content_type,
                        is_post=is_post,
                        coverage_mode=item.coverage_mode,
                    ),
                    "author": author,
                    "handle": handle,
                    "avatar": avatar,
                    "thumbnail": thumbnail,
                    "thumbnail_contain": thumbnail_contain,
                    "media_count": media_count,
                    "reply_count": int(preview["reply_count"] or 0),
                    "x_bookmark": bool(preview["x_bookmark"]),
                    "kind": "post" if is_post else item.content_type,
                    "excerpt": (
                        tr("本地图片", "Local image")
                        if item.content_type == "image"
                        else sample
                    ),
                    "read": item.read_status == "read",
                    "pinned": item.pinned,
                    "summary": bool(preview["capture_has_summary"]),
                    "status": card_status,
                    "status_label": card_status_label,
                    "progress": card_progress,
                }
            )
        return {"items": rows, "total": result.total, "pages": result.pages, "page": page}


def search(
    workspace: Workspace,
    text: Annotated[str, Field(min_length=1, max_length=1000)],
    topic: str | None = None,
    cursor: str | None = None,
    semantic: bool = False,
    *,
    platform: str | None = None,
    read_status: Literal["read", "unread"] | None = None,
    tag: str | None = None,
) -> dict:
    service = workspace.service
    root = service.cfg.library_root
    scope, _, _ = search_context(service, {"topic": topic})
    if any((platform, read_status, tag)):
        from dataclasses import replace

        updates: dict = {}
        if platform and platform.strip():
            updates["platforms"] = (platform.strip(),)
        if read_status in ("read", "unread"):
            updates["read_status"] = read_status
        if tag and tag.strip():
            updates["tags"] = (tag.strip(),)
        if updates:
            scope = replace(scope, **updates)
    outcome = service.search(
        text, scope=scope, cursor=cursor, limit=30, keyword_only=not semantic or workspace.sample
    )
    with _read_conn(service) as db:
        names = _display_names(db, (h.resource_id for h in outcome.hits), library_root=root)
        # A site note can be indexed twice. Follow the personal note, never label it as source.
        personal = [
            (h.resource_id, h.locator, h.doc_id) for h in outcome.hits if h.origin == "user_note"
        ]
        notes = (
            {
                (r["rid"], r["locator"], r["indexed_doc"]): r
                for r in db.execute(
                    """WITH hit AS (SELECT json_extract(value,'$[0]') rid,
                   json_extract(value,'$[1]') locator, json_extract(value,'$[2]') indexed_doc
                   FROM json_each(?))
                   SELECT h.*, n.note_id, n.capture_id, n.doc_id FROM hit h
                   LEFT JOIN documents d ON d.doc_id=h.indexed_doc AND d.origin='user_note'
                   JOIN user_notes n ON n.resource_id=h.rid AND n.kind='note'
                     AND n.status='active' AND n.author='user' AND
                       (n.note_id=h.locator OR (h.locator IS NULL AND n.body=trim(d.text)))
                   ORDER BY n.created_at, n.note_id""",
                    (json.dumps(personal),),
                )
            }
            if personal
            else {}
        )
    hits = []
    for hit in outcome.hits:
        note = notes.get((hit.resource_id, hit.locator, hit.doc_id))
        raw_title = names.get(hit.resource_id) or sanitize_urls_in_text(hit.title or "", root)
        raw_snip = hit.snippet or ""
        hits.append(
            {
                "id": hit.resource_id,
                "title": raw_title or tr("未命名收藏", "Untitled"),
                "capture": (note["capture_id"] or hit.capture_id) if note else hit.capture_id,
                "doc": note["doc_id"] if note else hit.doc_id,
                "note": note["note_id"] if note else None,
                "tag": hit.origin == "user_note" and hit.channel == "metadata",
                "excerpt": safe_excerpt(raw_snip, 0, len(raw_snip), root),
                "origin": hit.origin,
            }
        )
    return {
        "total": outcome.total,
        "next": outcome.next_cursor,
        "mode": outcome.mode,
        "shifted": outcome.consistency == "shifted",
        "items": hits,
    }


def _sample_status(item: dict) -> None:
    if item["status"] in ("needs_ai", "needs_worker"):
        has_summary = item["has_summary"]
        item.update(
            status="ready",
            tone="green",
            label=tr("附示例摘要", "Sample Summary") if has_summary else tr("可阅读", "Ready"),
            message=tr(
                "原文和手写摘要已保存在体验库。",
                "Original text and editorial summary are saved in the sample library.",
            )
            if has_summary
            else tr(
                "原文已保存，可以阅读和做笔记。",
                "Original text is saved and ready for reading and notes.",
            ),
            action="read",
        )


def _action_card_view(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    local_ready: bool,
) -> dict:
    latest_ev = db.execute(
        "SELECT event_type, detail_json, created_at FROM action_events "
        "WHERE action_id=? ORDER BY created_at DESC, event_id DESC LIMIT 1",
        (row["action_id"],),
    ).fetchone()
    detail = {}
    stage = ""
    if latest_ev is not None:
        stage = latest_ev["event_type"]
        try:
            parsed = json.loads(latest_ev["detail_json"] or "{}")
            if isinstance(parsed, dict):
                detail = parsed
        except ValueError:
            detail = {}
    title_row = (
        db.execute(
            "SELECT title FROM resources WHERE resource_id=?", (row["resource_id"],)
        ).fetchone()
        if row["resource_id"]
        else None
    )
    return {
        "action_id": row["action_id"],
        "action_kind": row["action_kind"],
        "resource_id": row["resource_id"] or "",
        "capture_id": row["capture_id"] or "",
        "title": (
            title_row["title"] if title_row and title_row["title"] else tr("视频", "Video")
        ),
        "caller": row["caller"],
        "state": row["state"],
        "summary_text": row["summary_text"] or "",
        "error_category": row["error_category"],
        "stage": stage,
        "segment": detail.get("segment") if isinstance(detail.get("segment"), int) else None,
        "total_segments": (
            detail.get("total_segments") if isinstance(detail.get("total_segments"), int) else None
        ),
        "local_ready": local_ready,
    }


def _pending_action_views(db: sqlite3.Connection, workspace: Workspace) -> list[dict]:
    if workspace.sample:
        return []
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_requests'"
    ).fetchone():
        return []
    local_ready = cached_local_asr_ready(
        workspace.service.policy, sample=workspace.sample
    )
    rows = db.execute(
        "SELECT a.* FROM action_requests a "
        "WHERE a.state IN ('pending_confirmation','confirmed','queued','running','failed') "
        "AND NOT (a.state='failed' AND ("
        "  EXISTS ("
        "    SELECT 1 FROM action_requests ok "
        "    WHERE ok.resource_id=a.resource_id "
        "      AND coalesce(ok.capture_id,'')=coalesce(a.capture_id,'') "
        "      AND ok.state IN ('completed','partial') "
        "      AND ok.updated_at >= a.updated_at"
        "  ) OR ("
        "    a.capture_id IS NOT NULL AND a.capture_id != ("
        "      SELECT c2.capture_id FROM captures c2 WHERE c2.resource_id=a.resource_id "
        "      ORDER BY c2.captured_at DESC, c2.capture_id DESC LIMIT 1"
        "    )"
        "  )"
        ")) "
        "ORDER BY CASE a.state WHEN 'pending_confirmation' THEN 0 WHEN 'running' THEN 1 "
        "WHEN 'queued' THEN 2 WHEN 'confirmed' THEN 3 ELSE 4 END, a.updated_at DESC LIMIT 20"
    ).fetchall()
    history_rows = db.execute(
        "SELECT * FROM action_requests "
        "WHERE state IN ('denied','cancelled','expired','completed','partial') "
        "ORDER BY updated_at DESC, action_id DESC LIMIT 10"
    ).fetchall()
    return [
        _action_card_view(db, r, local_ready=local_ready)
        for r in (*rows, *history_rows)
    ]


def _active_candidate_rids(db: sqlite3.Connection, vis: str) -> list[str]:
    """SQL prefilter for resources that can possibly be active in ``batch_stage_progress``."""
    from siftark.service.resource_state import video_platforms

    vid_plats_json = json.dumps(sorted(video_platforms()))
    legacy_json = json.dumps(sorted(LEGACY_BROWSER_ADAPTERS))
    has_actions = (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_requests'"
        ).fetchone()
        is not None
    )
    action_clause = (
        "OR EXISTS ("
        "  SELECT 1 FROM action_requests a "
        "  WHERE a.resource_id = r.resource_id "
        "    AND a.state IN ('pending_confirmation','confirmed','queued','running','failed')"
        ")"
        if has_actions
        else ""
    )
    rows = db.execute(
        f"""WITH latest_jobs AS (
              SELECT j.resource_id, j.kind, j.state,
                     ROW_NUMBER() OVER (
                       PARTITION BY j.resource_id, j.kind
                       ORDER BY j.created_at DESC, j.job_id DESC
                     ) AS rn
              FROM jobs j
              WHERE j.kind IN ('capture','asr','summarize','translate','index')
                AND NOT (j.state='completed' AND coalesce(j.last_error,'')='duplicate')
            )
            SELECT r.resource_id
            FROM resources r
            LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id
            WHERE s.removed_at IS NULL AND {vis}
              AND coalesce(r.save_intent, '') NOT IN ('site_entry', 'file_register')
              AND coalesce(r.content_type, '') NOT IN ('site', 'file')
              AND (
                EXISTS (
                  SELECT 1 FROM latest_jobs lj
                  WHERE lj.resource_id = r.resource_id
                    AND lj.rn = 1
                    AND lj.state NOT IN ('completed', 'cancelled')
                )
                {action_clause}
                OR (
                  (
                    r.content_type = 'video'
                    OR (
                      coalesce(r.content_type, '') IN ('', 'unknown')
                      AND r.platform IN (SELECT value FROM json_each(:vid_plats))
                    )
                  )
                  AND EXISTS (SELECT 1 FROM captures c WHERE c.resource_id = r.resource_id)
                  AND NOT EXISTS (
                    SELECT 1 FROM captures c
                    WHERE c.resource_id = r.resource_id
                      AND coalesce(c.adapter, '') NOT IN (SELECT value FROM json_each(:legacy))
                      AND c.coverage_mode IN ('platform_subtitle', 'local_transcript')
                      AND EXISTS (SELECT 1 FROM documents d WHERE d.capture_id = c.capture_id)
                  )
                )
              )
            ORDER BY r.created_at DESC, r.resource_id DESC""",
        {"vid_plats": vid_plats_json, "legacy": legacy_json},
    ).fetchall()
    return [row["resource_id"] for row in rows]


def activity(
    workspace: Workspace,
    page: PageNumber = 1,
    filter: Literal["active", "completed", "all"] = "active",
) -> dict:
    vis = visible_where("r")
    worker_running = workspace.stages.running()
    paused = workspace.runner.paused()
    local_ready = cached_local_asr_ready(
        workspace.service.policy, sample=workspace.sample
    )
    with _read_conn(workspace.service) as db:
        total_all = int(
            db.execute(
                f"SELECT COUNT(*) FROM resources r "
                f"LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id "
                f"WHERE s.removed_at IS NULL AND {vis}"
            ).fetchone()[0]
        )
        if workspace.sample:
            active_progress: dict[str, dict] = {}
            active_rids: list[str] = []
        else:
            candidate_rids = _active_candidate_rids(db, vis)
            active_progress = (
                batch_stage_progress(
                    db,
                    workspace.service,
                    candidate_rids,
                    local_ready=local_ready,
                    worker_running=worker_running,
                    paused=paused,
                    sample=False,
                )
                if candidate_rids
                else {}
            )
            active_rids = [
                rid for rid in candidate_rids if active_progress.get(rid, {}).get("is_active")
            ]
        active_count = len(active_rids)
        completed_count = max(0, total_all - active_count)
        counts = {
            "active": active_count,
            "completed": completed_count,
            "all": total_all,
        }
        total = (
            active_count
            if filter == "active"
            else completed_count
            if filter == "completed"
            else total_all
        )
        pages = max(1, -(-total // PAGE_SIZE))
        page = min(page, pages)
        offset = (page - 1) * PAGE_SIZE
        if filter == "active":
            page_rids = active_rids[offset : offset + PAGE_SIZE]
            progress_map = active_progress
        elif filter == "completed":
            if active_rids:
                page_rids = [
                    row["resource_id"]
                    for row in db.execute(
                        f"SELECT r.resource_id FROM resources r "
                        f"LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id "
                        f"WHERE s.removed_at IS NULL AND {vis} "
                        f"AND r.resource_id NOT IN (SELECT value FROM json_each(?)) "
                        f"ORDER BY r.created_at DESC, r.resource_id DESC LIMIT ? OFFSET ?",
                        (json.dumps(active_rids), PAGE_SIZE, offset),
                    ).fetchall()
                ]
            else:
                page_rids = [
                    row["resource_id"]
                    for row in db.execute(
                        f"SELECT r.resource_id FROM resources r "
                        f"LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id "
                        f"WHERE s.removed_at IS NULL AND {vis} "
                        f"ORDER BY r.created_at DESC, r.resource_id DESC LIMIT ? OFFSET ?",
                        (PAGE_SIZE, offset),
                    ).fetchall()
                ]
            progress_map = (
                batch_stage_progress(
                    db,
                    workspace.service,
                    page_rids,
                    local_ready=local_ready,
                    worker_running=worker_running,
                    paused=paused,
                    sample=workspace.sample,
                )
                if page_rids
                else {}
            )
        else:
            page_rids = [
                row["resource_id"]
                for row in db.execute(
                    f"SELECT r.resource_id FROM resources r "
                    f"LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id "
                    f"WHERE s.removed_at IS NULL AND {vis} "
                    f"ORDER BY r.created_at DESC, r.resource_id DESC LIMIT ? OFFSET ?",
                    (PAGE_SIZE, offset),
                ).fetchall()
            ]
            missing_rids = [rid for rid in page_rids if rid not in active_progress]
            progress_map = dict(active_progress)
            if missing_rids:
                progress_map.update(
                    batch_stage_progress(
                        db,
                        workspace.service,
                        missing_rids,
                        local_ready=local_ready,
                        worker_running=worker_running,
                        paused=paused,
                        sample=workspace.sample,
                    )
                )
        selections = (
            select_captures(db, page_rids, library_root=workspace.service.cfg.library_root)
            if page_rids
            else {}
        )
        items = [
            resource_experience(
                db,
                workspace.service,
                rid,
                page_selections=selections,
                include_image=False,
                worker_running=worker_running,
                paused=paused,
            )
            for rid in page_rids
        ]
        pending_actions = _pending_action_views(db, workspace)
    if workspace.sample:
        for item in items:
            _sample_status(item)
    out_items = []
    for item in items:
        rid = item["resource_id"]
        sp = progress_map.get(rid) or {}
        norm_status = (
            item["status"]
            if workspace.sample
            else str(sp.get("status") or item["status"])
        )
        tone = item["tone"]
        if not workspace.sample:
            if norm_status == "working":
                tone = "blue"
            elif norm_status in ("waiting", "failed"):
                tone = "amber"
            elif norm_status == "ready":
                tone = "green"
        out_items.append(
            {
                "resource_id": rid,
                "title": item["title"],
                "label": item["label"],
                "message": sp.get("detail") or item["message"],
                "status": norm_status,
                "tone": tone,
                "stage_step": int(sp.get("step") or 0),
                "stage_total": int(sp.get("total") or 0),
                "progress": None if workspace.sample else sp.get("progress"),
                "stage_label": "" if workspace.sample else str(sp.get("label") or ""),
                "action_kind": "" if workspace.sample else str(sp.get("action_kind") or ""),
                "retry_stage": "" if workspace.sample else str(sp.get("retry_stage") or ""),
                "capture_id": sp.get("capture_id") or item.get("capture_id"),
            }
        )
    return {
        "items": out_items,
        "actions": pending_actions,
        "page": page,
        "pages": pages,
        "total": total,
        "counts": counts,
    }


def reference(href: str) -> dict | None:
    """Only library links can be followed as a source. No model-supplied file or URL."""
    try:
        url = urlsplit(href)
    except ValueError:
        return None
    if url.netloc or url.scheme or not url.path.startswith("/read/"):
        return None
    params = parse_qs(url.query)
    if not params.get("capture"):
        return None
    return {
        "id": url.path.removeprefix("/read/"),
        "capture": params["capture"][0],
        "doc": params.get("focus", [None])[0],
    }


_SOURCE = re.compile(r"\[([^\]\n]{1,500})\]\(#rd-([A-Za-z0-9_-]{1,128})\)")


def _summary_lines(db: sqlite3.Connection, cid: str, text: str) -> list[dict]:
    """Bind links to this capture only. Text is never interpreted as HTML or executable links."""
    docs = db.execute(
        "SELECT doc_id,ord,start_ms FROM documents WHERE capture_id=? "
        "AND coalesce(origin,'') NOT IN (SELECT value FROM json_each(?)) "
        "AND (derivation_id IS NULL OR derivation_id IN (SELECT derivation_id FROM derived_sets "
        "WHERE capture_id=? AND kind='extraction' AND is_current=1)) ORDER BY ord,doc_id",
        (cid, json.dumps(sorted(NON_SOURCE_ORIGINS)), cid),
    ).fetchall()
    ids = {r["doc_id"] for r in docs}
    text = linkify_summary_positions(
        text,
        ord_map={r["ord"]: r["doc_id"] for r in docs},
        timed_blocks=[(r["start_ms"], r["doc_id"]) for r in docs if r["start_ms"] is not None],
    )
    result = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        refs = [
            {"label": label.strip(), "doc": doc}
            for label, doc in _SOURCE.findall(line)
            if doc in ids
        ]
        clean = _SOURCE.sub(lambda m: "" if m[2] in ids else m[1], line)
        heading = clean.startswith("#")
        if heading:
            clean = clean.lstrip("# ")
        elif clean.startswith(("- ", "* ")):
            clean = "•  " + clean[2:]
        result.append({"heading": heading, "text": clean.strip(), "refs": refs})
    return result


def reading_language(
    db: sqlite3.Connection, root: Path, rid: str, cid: str, docs: list[dict]
) -> tuple[dict | None, list[dict] | None]:
    """Attach a verified reading copy to this page while retaining every source anchor."""
    if not docs:
        return None, None
    row = db.execute(
        """SELECT r.title, s.title_override,
            EXISTS (SELECT 1 FROM artifacts WHERE capture_id=? AND kind=?) AS saved,
            (SELECT state FROM jobs WHERE capture_id=? AND kind='translate'
             ORDER BY created_at DESC, job_id DESC LIMIT 1) AS job,
            (SELECT last_error FROM jobs WHERE capture_id=? AND kind='translate'
             ORDER BY created_at DESC, job_id DESC LIMIT 1) AS job_error
           FROM resources r LEFT JOIN resource_user_state s USING(resource_id)
           WHERE r.resource_id=? AND r.content_type IN ('article','web')""",
        (cid, translation.KIND, cid, cid, rid),
    ).fetchone()
    if not row:
        return None, None
    if row["saved"]:
        # Bind the copy to the full, unchanged source and source title, never a local rename.
        try:
            copy = translation.reading_copy(db, root, rid, cid, row["title"] or "")
        except translation.TranslationError:
            return {"state": "too_long"}, None
        if copy["ready"]:
            translated = {b["doc_id"]: b["text"] for b in copy["blocks"]}
            # Old citations can point into a superseded extraction on the same capture.
            # Never pair two different revisions by ordinal or publish half a page.
            if any(block["id"] not in translated for block in docs):
                return None, None
            for block in docs:
                block["translated"] = translated[block["id"]]
            return (
                {"state": "ready", "title": row["title_override"] or copy["title"]},
                copy["original_blocks"],
            )
    if row["job"] == "queued":
        return {"state": "queued"}, None
    if not row["saved"] and row["job"] == "completed" and not translation.needs_translation(docs):
        return None, None
    if row["saved"] or row["job"]:
        if row["job"] in ("unavailable", "retryable_failure", "cancelled"):
            if current_locale() == "en-US":
                err = row["job_error"]
                reason = (
                    {
                        "too_long": "This article is too long for automatic translation.",
                        "key_invalid": "API key is invalid or unauthorized. Check AI Settings.",
                        "key_missing": "API key is missing. Check AI Settings.",
                        "timeout": "Translation request timed out. You can retry later.",
                        "rate_limited": "Translation was rate-limited. You can retry later.",
                        "permission_denied": "Cloud processing is disabled in AI Settings.",
                        "cancelled": "Translation was cancelled.",
                    }.get(err or "", "Translation did not finish. Original text is preserved.")
                    if err
                    else None
                )
            else:
                reason = translation.failure_message(row["job_error"])
            if reason:
                return {"state": "failed", "reason": reason}, None
        return {"state": "failed"}, None
    return ({"state": "available"} if translation.needs_translation(docs) else None), None


def article(
    workspace: Workspace,
    rid: str,
    capture: str | None,
    doc: str | None,
    cursor: str | None,
    *,
    companion: bool = False,
    thread: str | None = None,
    context: bool = False,
) -> dict:
    if thread and not (companion and capture):
        raise ValueError("A conversation requires its pinned article version")
    service = workspace.service
    root = service.cfg.library_root
    with _read_conn(service) as db:
        item = resource_experience(
            db,
            service,
            rid,
            capture_id=capture,
            include_summary=not (cursor or doc),
            worker_running=workspace.stages.running(),
            paused=workspace.runner.paused(),
        )
        if workspace.sample:
            _sample_status(item)
        cid = item["capture_id"]
        state = organize.get_user_state(db, rid)
        if state.removed_at:
            raise LookupError(rid)
        docs = None
        image_only = item["platform"] == "image"
        if not image_only and (doc or cursor or (cid and item["readable"])):
            docs = read_api.read_documents(
                db,
                rid,
                cid,
                around_doc_id=doc,
                before=2 if context and doc else 0,
                after=10 if doc else 0,
                cursor=cursor,
                limit=30,
                library_root=root,
            )
        blocks = [
            {
                "id": b.doc_id,
                "kind": b.kind,
                "text": b.text,
                "pos": b.ord,
                "ms": b.start_ms,
                "end_ms": b.end_ms,
                "time_precision": _time_precision(b.meta),
                "origin": b.origin,
                "x_role": _block_role(b.meta),
                "x_post": _block_post(b.meta),
            }
            for b in (docs.blocks if docs else ())
            if b.origin not in NON_SOURCE_ORIGINS
        ]
        res_row = db.execute(
            "SELECT platform, content_type, native_id, author FROM resources WHERE resource_id=?",
            (rid,),
        ).fetchone()
        native_id = (res_row["native_id"] if res_row else "") or item.get("source_url") or ""
        raw_platform = res_row["platform"] if res_row else item["platform"]
        content_type = res_row["content_type"] if res_row else ""
        src_kind = classify_source(item.get("source_url") or native_id, raw_platform, content_type)
        host = source_label(item.get("source_url") or native_id, raw_platform)
        src_label = source_badge(src_kind, host)
        author_handle = (
            extract_x_handle(
                item.get("source_url") or native_id, res_row["author"] if res_row else None
            )
            if src_kind == "x"
            else None
        )
        author_name = (res_row["author"] if res_row and res_row["author"] else None) or (
            f"@{author_handle}" if author_handle else None
        )
        # Single batched lookup of per-capture artifact metadata to avoid 4+ redundant queries.
        cap_artifacts: dict[str, str] = {}
        has_img_artifact = False
        if cid:
            for arow in db.execute(
                "SELECT kind, path FROM artifacts WHERE capture_id=? "
                "AND kind IN ('image','x_avatar','embedded_media','x_discussion',"
                "'post_discussion','repository_profile') "
                "ORDER BY created_at DESC, artifact_id DESC",
                (cid,),
            ):
                akind = arow["kind"]
                if akind == "image":
                    has_img_artifact = True
                elif akind not in cap_artifacts:
                    cap_artifacts[akind] = arow["path"]
        avatar = (
            resolve_x_avatar(
                author_handle,
                sample=workspace.sample,
                db=db,
                root=root,
                rid=rid,
                cid=cid,
                avatar_rel_path=cap_artifacts.get("x_avatar"),
            )
            if src_kind == "x"
            else None
        )
        discussion_path = cap_artifacts.get("x_discussion") or cap_artifacts.get("post_discussion")
        comments = (
            _load_discussion_comments(db, root, rid, cid, artifact_path=discussion_path)
            if discussion_path
            else []
        )
        reply_count = (
            db.execute(
                """SELECT COUNT(DISTINCT json_extract(meta,'$.x_post')) FROM documents
                   WHERE capture_id=? AND json_extract(meta,'$.x_role')='reply'
                     AND json_extract(meta,'$.x_post') IS NOT NULL
                     AND (derivation_id IS NULL OR derivation_id IN (
                         SELECT derivation_id FROM derived_sets
                         WHERE capture_id=? AND kind='extraction' AND is_current=1))""",
                (cid, cid),
            ).fetchone()[0]
            if (cid and src_kind == "x")
            else 0
        )
        versions = db.execute(
            "SELECT capture_id AS id,captured_at AS date FROM captures WHERE resource_id=? "
            "ORDER BY captured_at DESC,capture_id DESC",
            (rid,),
        ).fetchall()
        language, originals = reading_language(db, root, rid, cid, blocks)
        images, appendix = (
            illustrations(
                db,
                root,
                rid,
                cid,
                blocks,
                first=image_only or not (doc or cursor),
                originals=originals,
            )
            if cid
            else ([], [])
        )
        saved = progress.get_progress(db, cid, "article") if cid else None
        raw_plugin = get_platform_plugin(raw_platform)
        embedded_media = (
            _load_embedded_media(
                db, root, rid, cid, artifact_path=cap_artifacts.get("embedded_media")
            )
            if cid
            else []
        )
        cap_meta = (
            db.execute(
                "SELECT access_state, coverage_mode, missing, adapter FROM captures "
                "WHERE capture_id=?",
                (cid,),
            ).fetchone()
            if cid
            else None
        )
        from siftark.service.resource_state import is_video_resource
        from siftark.service.video_metadata import read_video_metadata

        is_video = is_video_resource(content_type, raw_platform)
        cap_adapter = str(cap_meta["adapter"] or "") if cap_meta else ""
        needs_reparse = bool(is_video and cid and cap_adapter in LEGACY_BROWSER_ADAPTERS)
        raw_video_meta = read_video_metadata(db, root, cid) if (cid and is_video) else None
        video_metadata = (
            {
                "duration_s": raw_video_meta.get("duration_s"),
                "duration_estimated": bool(raw_video_meta.get("duration_estimated", False)),
                "published_at": raw_video_meta.get("published_at"),
                "description": raw_video_meta.get("description") or "",
                "chapters": [
                    {
                        "start_ms": int(ch["start_ms"]),
                        "end_ms": int(ch["end_ms"]) if ch.get("end_ms") is not None else None,
                        "title": ch["title"],
                    }
                    for ch in (raw_video_meta.get("chapters") or [])
                ],
            }
            if raw_video_meta is not None
            else None
        )
        local_ready = (
            cached_local_asr_ready(workspace.service.policy, sample=workspace.sample)
            if is_video
            else False
        )
        sel_map = (
            {
                rid: SelectedCapture(
                    capture_id=cid,
                    resource_id=rid,
                    tier=1 if item["readable"] else 3,
                    body_available=bool(item["readable"]),
                )
            }
            if cid
            else None
        )
        sp_map = batch_stage_progress(
            db,
            workspace.service,
            [rid],
            selections=sel_map,
            local_ready=local_ready,
            worker_running=workspace.stages.running(),
            paused=workspace.runner.paused(),
            sample=workspace.sample,
        )
        sp = sp_map.get(rid)
        stage_progress = (
            {
                "status": str(sp["status"]),
                "label": str(sp["label"]),
                "step": int(sp["step"]),
                "total": int(sp["total"]),
                "progress": sp["progress"],
                "detail": str(sp["detail"]),
            }
            if (sp is not None and not workspace.sample)
            else None
        )
        repairable_images = 0
        can_repair_platform = raw_platform == "web" or (
            raw_plugin is not None and raw_plugin.repair_saved_html is not None
        )
        if cid and can_repair_platform and not workspace.sample:
            cap_missing_raw = str(cap_meta["missing"] or "") if cap_meta else ""
            if not has_img_artifact or "image_" in cap_missing_raw or "img_" in cap_missing_raw:
                repair_key = (str(root), rid, cid, cap_missing_raw, bool(has_img_artifact))
                with _REPAIR_CACHE_LOCK:
                    cached_repair = _REPAIR_CACHE.get(repair_key)
                    if cached_repair is not None:
                        _REPAIR_CACHE.move_to_end(repair_key)
                if cached_repair is not None:
                    repairable_images = cached_repair
                else:
                    _schedule_image_repair_check(
                        service, root, service.cfg.catalog_path, rid, cid, repair_key
                    )
        archetype = classify_archetype(
            src_kind,
            content_type,
            is_post=src_kind == "x",
            access_state=cap_meta["access_state"] if cap_meta else None,
            coverage_mode=cap_meta["coverage_mode"] if cap_meta else None,
        )
        # Ready articles and those awaiting AI have no workflow banner.
        from siftark.service.video import playback_descriptor

        can_playback = raw_platform == "youtube" or (
            raw_plugin is not None and raw_plugin.build_playback is not None
        )
        playback = (
            playback_descriptor(db, rid, cid, library_root=root) if can_playback else None
        )
        repo_path = cap_artifacts.get("repository_profile")
        repo_profile = (
            _load_repo_profile(db, root, rid, cid, artifact_path=repo_path)
            if (raw_platform == "web" and repo_path)
            else None
        )
        scope = item.get("coverage_note") if item["status"] in ("ready", "needs_ai") else None
        notices = (docs.version_note if docs else None, scope)
        return {
            "id": rid,
            "title": sanitize_urls_in_text(item["title"], root),
            "post_author": None if state.title_override else item.get("post_author"),
            "threads": [
                {"id": chat["session_id"], "title": chat["title"]}
                for chat in store.recent(db, {"capture": cid})
            ]
            if cid and companion and not thread
            else [],
            "chat": _conversation(db, workspace, thread, cid) if thread else None,
            "capture": cid,
            "url": item.get("source_url") or "",
            "platform": host,
            "source_kind": src_kind,
            "source_label": src_label,
            "content_archetype": archetype,
            "embedded_media": embedded_media,
            "repairable_images": repairable_images,
            "playback": playback,
            "repo_profile": repo_profile,
            "video_metadata": video_metadata,
            "needs_reparse": needs_reparse,
            "stage_progress": stage_progress,
            "author_name": author_name,
            "author_handle": author_handle,
            "avatar": avatar,
            "reply_count": int(reply_count or 0),
            "comments": comments,
            "transcription": (
                None
                if workspace.sample or not cid or not is_video
                else _article_transcription(
                    db,
                    workspace,
                    rid,
                    cid,
                    local_ready=local_ready,
                    stage_progress=sp,
                )
            ),
            "read": state.read_status == "read",
            "pinned": state.pinned,
            "tags": list(organize.list_tags(db, rid)),
            "status": item["status"],
            "action": item.get("action") or "",
            "label": item.get("label") or "",
            "message": item.get("message") or "",
            "overview": item["overview"],
            "summary": _summary_lines(db, cid, item["summary_text"])
            if item.get("summary_text")
            else [],
            "summary_clipped": item.get("summary_clipped", False),
            "readable": item["readable"] and not image_only,
            "points": [
                {
                    "text": excerpt(pt["text"], 300),
                    "target": reference(pt["href"]) if pt["located"] else None,
                }
                for pt in item["points"]
            ],
            "docs": blocks,
            "translation": language,
            "focus": doc,
            "next": docs.next_cursor if docs else None,
            "total": docs.total if docs else 0,
            "version_note": " ".join(filter(None, notices)) or None,
            "bookmark": saved["doc_id"] if saved else None,
            "versions": [dict(row) for row in versions],
            "images": images,
            "unplaced": appendix,
            "topics": [
                r[0]
                for r in db.execute(
                    "SELECT topic_id FROM topic_members WHERE resource_id=?", (rid,)
                )
            ],
            "notes": [
                dict(row)
                for row in db.execute(
                    "SELECT note_id AS id, body, substr(created_at, 1, 10) AS date, doc_id AS doc "
                    "FROM user_notes WHERE resource_id=? AND kind='note' "
                    "AND status='active' AND author='user' "
                    "AND (capture_id IS NULL OR capture_id=?) "
                    "ORDER BY created_at DESC, note_id DESC",
                    (rid, cid),
                )
            ],
        }


def _article_transcription(
    db: sqlite3.Connection,
    workspace: Workspace,
    rid: str,
    cid: str,
    *,
    local_ready: bool | None = None,
    stage_progress: dict | None = None,
) -> dict | None:
    from siftark.service.resource_state import inspect_resource_state

    try:
        info = inspect_resource_state(
            db,
            workspace.service.cfg.library_root,
            workspace.service.policy,
            resource_id=rid,
            capture_id=cid,
            probe_provider=False,
        )
    except LookupError:
        return None
    t = info["transcription"]
    if t["state"] == "not_applicable":
        return None
    if local_ready is None:
        local_ready = cached_local_asr_ready(
            workspace.service.policy, sample=workspace.sample
        )
    action_view = None
    if (
        t.get("active_action")
        and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_requests'"
        ).fetchone()
    ):
        arow = db.execute(
            "SELECT * FROM action_requests WHERE action_id=?",
            (t["active_action"]["action_id"],),
        ).fetchone()
        if arow is not None:
            action_view = _action_card_view(db, arow, local_ready=local_ready)
    chunk_done = 0
    chunk_total = 0
    if action_view is not None:
        if isinstance(action_view.get("segment"), int):
            chunk_done = max(0, action_view["segment"])
        if isinstance(action_view.get("total_segments"), int):
            chunk_total = max(0, action_view["total_segments"])
    if chunk_total == 0 and stage_progress is not None:
        chunk_done = int(stage_progress.get("chunk_done") or 0)
        chunk_total = int(stage_progress.get("chunk_total") or 0)
    awaiting_tx = t["state"] in (
        "awaiting_authorization",
        "failed",
        "other_capture_transcribed",
        "transcribed_partial",
    )
    can_start_local = bool(local_ready and t["can_request_local"] and awaiting_tx)
    provider_status = (
        "ready_local"
        if local_ready
        else t["provider_readiness"]["status"]
    )
    return {
        "state": t["state"],
        "reason": t["reason"],
        "can_request_local": bool(t["can_request_local"]),
        "local_ready": bool(local_ready),
        "can_start_local": can_start_local,
        "chunk_done": chunk_done,
        "chunk_total": chunk_total,
        "provider_status": provider_status,
        "action": action_view,
    }


def history(
    workspace: Workspace, text: Annotated[str, Field(max_length=1000)], page: PageNumber
) -> dict:
    with _read_conn(workspace.service) as db:
        total, rows = store.conversation_history(
            db, text, offset=(page - 1) * PAGE_SIZE, limit=PAGE_SIZE
        )
    return {
        "page": page,
        "total": total,
        "pages": (total + PAGE_SIZE - 1) // PAGE_SIZE,
        "items": [
            {
                "id": row["id"],
                "title": row["title"],
                "label": row["label"],
                "date": row["updated_at"][:10],
                "excerpt": excerpt(
                    " ".join(re.sub(r"(?m)^#+[ \t]*", "", row["excerpt"] or "").split()), 115
                ),
                "state": row["state"],
            }
            for row in rows
        ],
    }


def conversation(workspace: Workspace, session: str, capture: str | None = None) -> dict:
    with _read_conn(workspace.service) as db:
        return _conversation(db, workspace, session, capture)


def _conversation(
    db: sqlite3.Connection, workspace: Workspace, session: str, capture: str | None
) -> dict:
    saved = store.session(db, session)
    if capture is not None and (
        saved["scope"] != {"capture": capture}
        or not db.execute(
            """SELECT 1 FROM captures LEFT JOIN resource_user_state USING(resource_id)
           WHERE capture_id=? AND removed_at IS NULL""",
            (capture,),
        ).fetchone()
    ):
        raise LookupError(session)
    data = store.payload(db, session)
    if active := data["active_run"]:
        href = active.pop("href")
        active.pop("events")
        active["can_stop"] = False
        if active["state"] in store.ACTIVE:
            active["can_stop"] = store.run(db, active["run_id"])["owner"] == workspace.agent.owner
            if not active["can_stop"]:
                active["detail"] = tr(
                    "这次回答由另一个客户端发起，请在那里停止。",
                    "This response was started by another client; stop it from there.",
                )
        elif href == "/settings":
            active["recovery"] = {"kind": "settings"}
        elif href == "/resources":
            active["recovery"] = {"kind": "library"}
        elif href == "/search" or href.startswith("/search?"):
            active["recovery"] = {"kind": "restart"}
        elif target := reference(href):
            active["recovery"] = {"kind": "source", "target": target}
    sources = [src for msg in data["messages"] for src in msg["sources"]]
    for source in sources:
        source["target"] = reference(source.pop("href", ""))
    names = _display_names(
        db,
        (s["target"]["id"] for s in sources if s["target"]),
        library_root=workspace.service.cfg.library_root,
    )
    for source in sources:
        if target := source["target"]:
            source["title"] = names.get(target["id"], source["title"])
    local_ready = cached_local_asr_ready(
        workspace.service.policy, sample=workspace.sample
    )
    has_actions_table = bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='action_requests'"
        ).fetchone()
    )
    for msg in data["messages"]:
        local_turn = msg.pop("local_turn", None)
        actions: list[dict] = []
        candidates: list[dict] = []
        if isinstance(local_turn, dict):
            candidates = list(local_turn.get("candidates") or [])
            if has_actions_table:
                for ref in local_turn.get("action_cards") or []:
                    aid = ref.get("action_id") if isinstance(ref, dict) else None
                    if not aid:
                        continue
                    arow = db.execute(
                        "SELECT * FROM action_requests WHERE action_id=?", (aid,)
                    ).fetchone()
                    if arow is not None:
                        actions.append(_action_card_view(db, arow, local_ready=local_ready))
        msg["actions"] = actions
        msg["candidates"] = candidates
    scope = saved["scope"]
    last = store.last_selection(db, session)
    if cid := scope.get("capture"):
        row = db.execute("SELECT captured_at FROM captures WHERE capture_id=?", (cid,)).fetchone()
        detail = (
            tr(
                f"仅本篇 · {row[0][:10]} 的原文版本。",
                f"This article only · {row[0][:10]} snapshot.",
            )
            if row and row[0]
            else tr("沿用本篇原文版本。", "Using this article's saved snapshot.")
        )
    elif scope.get("topic"):
        detail = tr("仅在这个专题的收藏中查找。", "Searching within this topic only.")
    else:
        detail = tr(
            "在全部收藏中查找与本次问题相关的资料。",
            "Searching across your entire library for relevant passages.",
        )
    return {
        "id": session,
        "scope_detail": detail,
        "title": data["title"],
        "label": data["scope_label"],
        "messages": data["messages"],
        "full": len(data["messages"]) >= store.MAX_MESSAGES_BEFORE_RUN,
        "active": data["active_run"],
        "events": data["processing_events"],
        "selection": next(
            (e["selection"] for e in data["processing_events"] if "selection" in e), None
        ),
        "recipient": last.get("recipient"),
        "history_vault": last.get("x_vault", False) if saved["history_json"] else None,
        "history_notes": last.get("notes") if saved["history_json"] else None,
    }


def usage(
    workspace: Workspace,
    days: int,
    currency: Literal["USD", "CNY"] = "USD",
    timezone: str | None = None,
) -> dict:
    tz = (timezone or "").strip() or default_timezone()
    with _read_conn(workspace.service) as db:
        data = report(db, days=days, currency=currency, timezone=tz)
        prices: list[dict] = []
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_prices'"
        ).fetchone():
            prices = [
                {
                    "provider": row[0],
                    "model": row[1],
                    "currency": row[2],
                    "input_per_million": row[3],
                    "output_per_million": row[4],
                    "cache_per_million": row[5],
                }
                for row in db.execute(
                    "SELECT provider, model, currency, input_per_million, "
                    "output_per_million, cache_per_million "
                    "FROM llm_prices ORDER BY provider, model, currency"
                )
            ]
    return {
        "summary": data["summary"],
        "models": data["models"],
        "currency": data["currency"],
        "timezone": tz,
        "default_timezone": default_timezone(),
        "prices": prices,
        "trend": [{"date": r["date"], "requests": r["requests"]} for r in data["trend"]],
        "days": days,
        "config": None if workspace.sample else model_status(workspace.service),
    }
