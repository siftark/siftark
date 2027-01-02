"""Canonical source classification and content archetypes shared across UI layers."""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from siftark.i18n import current_locale, normalize_locale
from siftark.identity.parsers import x_status_url
from siftark.plugins import get_platform_plugin, iter_platform_plugins

SourceKind = str

ContentArchetype = Literal[
    "rich_article",
    "social_post_gallery",
    "online_video_doc",
    "code_repo",
    "link_bookmark",
]

#: Core OSS source kinds (installed PlatformPlugins append dynamically).
SOURCES: tuple[str, ...] = (
    "x",
    "youtube",
    "github",
    "image",
    "web",
)

SOURCE_TITLES: dict[str, str] = {
    "x": "X",
    "youtube": "YouTube",
    "github": "GitHub",
    "image": "本地图片",
    "web": "网页",
}

SOURCE_TITLES_EN: dict[str, str] = {
    "x": "X",
    "youtube": "YouTube",
    "github": "GitHub",
    "image": "Local Images",
    "web": "Web",
}

_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"})
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")


def all_sources() -> tuple[str, ...]:
    """Return ordered OSS + plugin source kinds (with ``web`` always last)."""
    plugin_kinds: list[str] = []
    for plugin in iter_platform_plugins():
        kind = plugin.source_kind
        if kind and kind not in SOURCES and kind not in plugin_kinds:
            plugin_kinds.append(kind)
    return (*SOURCES[:-1], *plugin_kinds, SOURCES[-1])


def source_titles(locale: str | None = None) -> dict[str, str]:
    """Return display titles for OSS + installed plugin source kinds."""
    effective = current_locale() if locale is None else normalize_locale(locale)
    titles = dict(SOURCE_TITLES_EN if effective == "en-US" else SOURCE_TITLES)
    for plugin in iter_platform_plugins():
        if plugin.source_kind:
            titles.setdefault(plugin.source_kind, plugin.localized_label(effective))
    return titles


def source_meta_map() -> dict[str, dict[str, str]]:
    """Build ``Nav.source_meta`` payload for installed platform plugins."""
    meta: dict[str, dict[str, str]] = {}
    for plugin in iter_platform_plugins():
        if not plugin.source_kind:
            continue
        if plugin.palette is None and not plugin.icon_key:
            continue
        palette = plugin.palette
        meta[plugin.source_kind] = {
            "fg_light": palette.fg_light if palette else "#475569",
            "bg_light": palette.bg_light if palette else "#F1F5F9",
            "fg_dark": palette.fg_dark if palette else "#CBD5E1",
            "bg_dark": palette.bg_dark if palette else "#1E293B",
            "icon_key": plugin.icon_key or plugin.source_kind,
        }
    return meta


def _safe_host(url: str) -> str | None:
    if not url:
        return None
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def _host_matches_plugin(host: str | None, plugin) -> bool:
    if not host:
        return False
    if host in plugin.hosts:
        return True
    for suffix in plugin.host_suffixes:
        norm = suffix.lower()
        if norm.startswith("."):
            if host.endswith(norm):
                return True
        elif host == norm or host.endswith(f".{norm}"):
            return True
    return False


def classify_source(url: str, platform: str, content_type: str = "") -> SourceKind:
    """Classify a resource into an OSS or plugin-registered UI source kind."""
    if platform == "image" or content_type == "image":
        return "image"
    if url and x_status_url(url):
        return "x"
    host = _safe_host(url)
    if host in _GITHUB_HOSTS:
        return "github"
    if platform == "youtube" or host in _YOUTUBE_HOSTS or (host and host.endswith(".youtube.com")):
        return "youtube"
    for plugin in iter_platform_plugins():
        if platform == plugin.id:
            return plugin.source_kind
        if _host_matches_plugin(host, plugin):
            if plugin.parse_url is not None and url:
                try:
                    parsed = plugin.parse_url(urlsplit(url))
                except Exception:  # noqa: BLE001
                    continue
                if parsed is None:
                    continue
            return plugin.source_kind
    return "web"


def classify_archetype(
    source_kind: SourceKind,
    content_type: str,
    *,
    is_post: bool = False,
    access_state: str | None = None,
    coverage_mode: str | None = None,
) -> ContentArchetype:
    """Project orthogonal platform source + capture state onto a reusable UI archetype."""
    plugin = get_platform_plugin(source_kind)
    if coverage_mode == "metadata_only" and (
        access_state == "client_required"
        or (plugin is not None and plugin.client_required_bookmark)
    ):
        return "link_bookmark"
    if source_kind == "github":
        return "code_repo"
    is_video_source = source_kind == "youtube" or (plugin is not None and plugin.is_video)
    if is_video_source and content_type == "video":
        return "online_video_doc"
    if plugin is not None and plugin.hide_when_embedded and content_type != "video":
        return "link_bookmark"
    if source_kind == "x" or is_post:
        return "social_post_gallery"
    if plugin is not None and plugin.client_required_bookmark:
        return "online_video_doc" if content_type == "video" else "social_post_gallery"
    return "rich_article"


def source_badge(source_kind: SourceKind, host: str, locale: str | None = None) -> str:
    """Short platform chip label. Never prefixes an X glyph so SVG icons stay singular."""
    titles = source_titles(locale)
    if source_kind == "web":
        return host or titles["web"]
    return titles.get(source_kind, host or source_kind)


def extract_x_handle(url: str, author: str | None = None) -> str | None:
    """Extract a validated X handle (1..15 ASCII word chars) without guessing."""
    if url:
        canonical = x_status_url(url)
        if canonical:
            try:
                raw_parts = urlsplit(url).path.strip("/").split("/")
            except ValueError:
                raw_parts = []
            if (
                len(raw_parts) >= 3
                and raw_parts[1] == "status"
                and _HANDLE_RE.fullmatch(raw_parts[0])
            ):
                return raw_parts[0]
            parts = canonical.split("/")
            if len(parts) >= 4 and _HANDLE_RE.fullmatch(parts[3]):
                return parts[3]
    if author:
        candidate = author.strip().lstrip("@")
        if _HANDLE_RE.fullmatch(candidate):
            return candidate
    return None
