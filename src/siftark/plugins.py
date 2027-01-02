"""Minimal entry-point plugin contract for Siftark (``siftark.plugins``).

This module deliberately depends only on the Python standard library so every
layer (``identity``, ``adapters``, ``service``, ``application``, ``desktop``,
``cli``, ``mcp_server``, ``agent``) can query installed plugins without
introducing import cycles.

External or private overlay packages register a callable (or ``Plugin``
instance) under the ``siftark.plugins`` entry-point group in their
``pyproject.toml``::

    [project.entry-points."siftark.plugins"]
    my_overlay = "my_overlay:create_plugin"
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

__all__ = [
    "ENTRY_POINT_GROUP",
    "PLUGIN_API_VERSION",
    "BrowserClientSpec",
    "CollectorHook",
    "EmbedRule",
    "EntitlementProvider",
    "HealthCheck",
    "LicenseContext",
    "LocalizedText",
    "PlatformPlugin",
    "Plugin",
    "SearchProvider",
    "SourcePalette",
    "SyncProvider",
    "VaultProvider",
    "WorkbenchAction",
    "get_entitlement_provider",
    "get_license_context",
    "get_platform_plugin",
    "get_plugins",
    "get_sync_provider",
    "get_vault_provider",
    "iter_browser_clients",
    "iter_collector_hooks",
    "iter_health_checks",
    "iter_platform_plugins",
    "iter_search_providers",
    "iter_workbench_actions",
    "load_plugins",
    "register_plugin",
    "reset_plugins",
]

ENTRY_POINT_GROUP = "siftark.plugins"
PLUGIN_API_VERSION = 2

LocalizedText = Mapping[str, str]

log = logging.getLogger(__name__)


def _is_en_locale(locale: str | None) -> bool:
    if not isinstance(locale, str) or not locale.strip():
        return False
    tag = locale.strip().replace("_", "-").split(".", 1)[0].split("@", 1)[0].lower()
    return tag in ("en", "english") or tag.startswith("en-")


def _resolve_localized_text(
    labels: LocalizedText | None,
    default: str,
    *,
    en_fallback: str | None = None,
    locale: str = "zh-CN",
) -> str:
    want_en = _is_en_locale(locale)
    target = "en-US" if want_en else "zh-CN"
    prefix = "en" if want_en else "zh"
    if labels:
        exact = labels.get(target)
        if isinstance(exact, str) and exact.strip():
            return exact
        short = labels.get(prefix)
        if isinstance(short, str) and short.strip():
            return short
        for key, value in labels.items():
            if not isinstance(key, str) or not isinstance(value, str) or not value.strip():
                continue
            tag = key.strip().replace("_", "-").split(".", 1)[0].split("@", 1)[0].lower()
            if tag == prefix or tag.startswith(f"{prefix}-"):
                return value
    if want_en and isinstance(en_fallback, str) and en_fallback.strip():
        return en_fallback
    return default


@dataclass(frozen=True, slots=True)
class SourcePalette:
    """Light/dark hex colors for rendering a plugin source badge in the UI."""

    fg_light: str
    bg_light: str
    fg_dark: str
    bg_dark: str


@dataclass(frozen=True, slots=True)
class EmbedRule:
    """Trusted HTTPS embed allowlist rule for the native video player."""

    provider: str
    host: str
    path: str


@dataclass(frozen=True, slots=True)
class PlatformPlugin:
    """Declarative registration for an optional content platform adapter."""

    id: str
    label: str
    source_kind: str
    palette: SourcePalette | None = None
    icon_key: str | None = None
    icon_path: Path | None = None
    hosts: frozenset[str] = frozenset()
    host_suffixes: frozenset[str] = frozenset()
    short_link_hosts: frozenset[str] = frozenset()
    image_referer_rules: tuple[tuple[str, str], ...] = ()
    external_url_prefixes: tuple[str, ...] = ()
    embed_rule: EmbedRule | None = None
    embed_rules: tuple[EmbedRule, ...] = ()
    is_video: bool = False
    supports_local_asr: bool = False
    hide_when_embedded: bool = False
    client_required_bookmark: bool = False
    capability: Any = None
    parse_url: Callable[..., Any] | None = None
    canonicalize_clip_url: Callable[[str], str | None] | None = None
    clean_title: Callable[[str], str] | None = None
    capture: Callable[..., Any] | None = None
    repair_saved_html: Callable[..., Any] | None = None
    ensure_asr_media: Callable[..., Any] | None = None
    ensure_vision_media: Callable[..., Any] | None = None
    build_playback: Callable[..., Any] | None = None
    label_en: str | None = None
    description: str | None = None
    description_en: str | None = None
    labels: LocalizedText = field(default_factory=dict)

    def localized_label(self, locale: str = "zh-CN") -> str:
        return _resolve_localized_text(
            self.labels,
            self.label,
            en_fallback=self.label_en,
            locale=locale,
        )


@dataclass(frozen=True, slots=True)
class BrowserClientSpec:
    """Native Messaging browser client specification."""

    id: str
    display_name: str
    app_support_relpath: str
    launcher_name: str = "host"
    preferred: bool = False
    display_name_en: str | None = None
    labels: LocalizedText = field(default_factory=dict)

    def localized_display_name(self, locale: str = "zh-CN") -> str:
        return _resolve_localized_text(
            self.labels,
            self.display_name,
            en_fallback=self.display_name_en,
            locale=locale,
        )


@dataclass(frozen=True, slots=True)
class VaultProvider:
    """Optional external bookmark/archive vault provider (desktop/CLI/MCP/agent)."""

    id: str
    display_name: str
    is_configured: Callable[[], bool]
    workbench_url_prefix: Callable[[], str | None] | None = None
    vault_page: Callable[..., dict[str, Any]] | None = None
    status: Callable[..., dict[str, Any]] | None = None
    query: Callable[..., dict[str, Any]] | None = None
    resolve_avatar: Callable[..., Path | None] | None = None
    register_mcp: Callable[..., None] | None = None
    register_agent_tools: Callable[..., None] | None = None
    register_cli: Callable[..., None] | None = None
    display_name_en: str | None = None
    labels: LocalizedText = field(default_factory=dict)

    def localized_display_name(self, locale: str = "zh-CN") -> str:
        return _resolve_localized_text(
            self.labels,
            self.display_name,
            en_fallback=self.display_name_en,
            locale=locale,
        )


@dataclass(frozen=True, slots=True)
class SearchProvider:
    """Optional web-search backend invoked by the agent when explicitly enabled."""

    id: str
    display_name: str
    search: Callable[..., Sequence[dict[str, Any]]]
    is_configured: Callable[[], bool] | None = None
    display_name_en: str | None = None
    labels: LocalizedText = field(default_factory=dict)

    def localized_display_name(self, locale: str = "zh-CN") -> str:
        return _resolve_localized_text(
            self.labels,
            self.display_name,
            en_fallback=self.display_name_en,
            locale=locale,
        )


@dataclass(frozen=True, slots=True)
class SyncProvider:
    """Optional plugin-supplied library synchronization provider."""

    id: str
    display_name: str
    is_configured: Callable[[], bool]
    status: Callable[..., dict[str, Any]]
    labels: LocalizedText = field(default_factory=dict)
    display_name_en: str | None = None
    sync_now: Callable[..., dict[str, Any]] | None = None
    configure: Callable[..., dict[str, Any]] | None = None
    register_cli: Callable[..., None] | None = None
    register_mcp: Callable[..., None] | None = None

    def localized_display_name(self, locale: str = "zh-CN") -> str:
        return _resolve_localized_text(
            self.labels,
            self.display_name,
            en_fallback=self.display_name_en,
            locale=locale,
        )


@dataclass(frozen=True, slots=True)
class LicenseContext:
    """Edition/entitlement context (OSS core always defaults to community/oss)."""

    tier: str = "oss"
    edition: str = "community"
    capabilities: frozenset[str] = frozenset()
    seats: int | None = None
    expires_at: str | None = None
    verified_offline: bool = True
    badge_labels: LocalizedText = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EntitlementProvider:
    """Optional plugin-supplied offline/commercial entitlement resolver."""

    id: str
    display_name: str
    resolve: Callable[[], LicenseContext]


@dataclass(frozen=True, slots=True)
class WorkbenchAction:
    """Declarative desktop workbench action registered by a plugin."""

    id: str
    bridge_op: str
    placement: str
    label: str
    labels: LocalizedText = field(default_factory=dict)
    icon_key: str | None = None
    readonly: bool = False
    requires_confirmation: bool = False
    platforms: frozenset[str] = frozenset()

    def localized_label(self, locale: str = "zh-CN") -> str:
        return _resolve_localized_text(self.labels, self.label, locale=locale)


@dataclass(frozen=True, slots=True)
class CollectorHook:
    """Optional plugin lifecycle hook for capture/ingest stages."""

    id: str
    stage: str
    handler: Callable[..., Any]
    platforms: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class HealthCheck:
    """Read-only diagnostic check surfaced by ``siftark doctor``."""

    id: str
    label: str
    check: Callable[..., dict[str, Any]]
    labels: LocalizedText = field(default_factory=dict)

    def localized_label(self, locale: str = "zh-CN") -> str:
        return _resolve_localized_text(self.labels, self.label, locale=locale)


@dataclass(frozen=True, slots=True)
class Plugin:
    """Top-level plugin bundle returned by a ``siftark.plugins`` entry point."""

    name: str
    version: str = "0.0.0"
    platforms: tuple[PlatformPlugin, ...] = ()
    browsers: tuple[BrowserClientSpec, ...] = ()
    vault_provider: VaultProvider | None = None
    search_providers: tuple[SearchProvider, ...] = ()
    mcp_register: Callable[..., None] | None = None
    cli_register: Callable[..., None] | None = None
    packaged_cli_commands: frozenset[str] = frozenset()
    bridge_commands: Mapping[str, Callable[..., Any]] = field(default_factory=dict)
    pending_dirs: tuple[str, ...] = ()
    api_version: int = 1
    min_core_version: str | None = None
    labels: LocalizedText = field(default_factory=dict)
    readonly_bridge_commands: frozenset[str] = frozenset()
    sync_provider: SyncProvider | None = None
    entitlement_provider: EntitlementProvider | None = None
    workbench_actions: tuple[WorkbenchAction, ...] = ()
    collector_hooks: tuple[CollectorHook, ...] = ()
    health_checks: tuple[HealthCheck, ...] = ()


_DEFAULT_LICENSE = LicenseContext(tier="oss", edition="community")

_lock = threading.RLock()
_discovered: tuple[Plugin, ...] | None = None
_manual: list[Plugin] = []


def _discover_entry_points() -> tuple[Plugin, ...]:
    loaded: list[Plugin] = []
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            obj = ep.load()
            plugin = obj() if callable(obj) and not isinstance(obj, Plugin) else obj
        except Exception:
            log.warning("Skipping failed Siftark plugin entry point %r", ep.name, exc_info=True)
            continue
        if not isinstance(plugin, Plugin):
            log.warning(
                "Skipping Siftark plugin %r: expected Plugin, got %s",
                ep.name,
                type(plugin).__name__,
            )
            continue
        loaded.append(plugin)
    return tuple(loaded)


def _warn_plugin_conflicts(plugins: Sequence[Plugin]) -> None:
    seen_platforms: dict[str, str] = {}
    seen_browsers: dict[str, str] = {}
    seen_actions: dict[str, str] = {}
    vault_owners: list[str] = []
    sync_owners: list[str] = []
    entitlement_owners: list[str] = []
    for plugin in plugins:
        for plat in plugin.platforms:
            prev = seen_platforms.get(plat.id)
            if prev is not None:
                log.warning(
                    "Duplicate Siftark platform plugin id %r from %r (previously registered by %r)",
                    plat.id,
                    plugin.name,
                    prev,
                )
            else:
                seen_platforms[plat.id] = plugin.name
        for browser in plugin.browsers:
            prev = seen_browsers.get(browser.id)
            if prev is not None:
                log.warning(
                    "Duplicate Siftark browser client id %r from %r (previously registered by %r)",
                    browser.id,
                    plugin.name,
                    prev,
                )
            else:
                seen_browsers[browser.id] = plugin.name
        for action in plugin.workbench_actions:
            prev = seen_actions.get(action.id)
            if prev is not None:
                log.warning(
                    "Duplicate Siftark workbench action id %r from %r "
                    "(previously registered by %r)",
                    action.id,
                    plugin.name,
                    prev,
                )
            else:
                seen_actions[action.id] = plugin.name
        if plugin.vault_provider is not None:
            vault_owners.append(f"{plugin.name}:{plugin.vault_provider.id}")
        if plugin.sync_provider is not None:
            sync_owners.append(f"{plugin.name}:{plugin.sync_provider.id}")
        if plugin.entitlement_provider is not None:
            entitlement_owners.append(f"{plugin.name}:{plugin.entitlement_provider.id}")
    if len(vault_owners) > 1:
        log.warning(
            "Multiple Siftark VaultProviders registered (%s); only the first will be active",
            ", ".join(vault_owners),
        )
    if len(sync_owners) > 1:
        log.warning(
            "Multiple Siftark SyncProviders registered (%s); only the first will be active",
            ", ".join(sync_owners),
        )
    if len(entitlement_owners) > 1:
        log.warning(
            "Multiple Siftark EntitlementProviders registered (%s); only the first will be active",
            ", ".join(entitlement_owners),
        )


def load_plugins(*, force_reload: bool = False) -> tuple[Plugin, ...]:
    """Load installed ``siftark.plugins`` entry points (cached after first call)."""
    global _discovered
    with _lock:
        if _discovered is None or force_reload:
            _discovered = _discover_entry_points()
            _warn_plugin_conflicts((*_discovered, *_manual))
        return (*_discovered, *_manual)


def get_plugins() -> tuple[Plugin, ...]:
    """Return all active plugins (entry-point discovered plus manually registered)."""
    return load_plugins(force_reload=False)


def register_plugin(plugin: Plugin) -> None:
    """Register an in-process plugin (primarily for tests or embedded hosts)."""
    if not isinstance(plugin, Plugin):
        raise TypeError(f"Expected Plugin instance, got {type(plugin).__name__}")
    with _lock:
        _manual.append(plugin)
        _warn_plugin_conflicts((*(_discovered or ()), *_manual))


def reset_plugins() -> None:
    """Clear cached discovery and in-process registrations (for test isolation)."""
    global _discovered
    with _lock:
        _discovered = None
        _manual.clear()


def iter_platform_plugins() -> tuple[PlatformPlugin, ...]:
    return tuple(p for plugin in get_plugins() for p in plugin.platforms)


def get_platform_plugin(platform_id: str) -> PlatformPlugin | None:
    for platform in iter_platform_plugins():
        if platform.id == platform_id or platform.source_kind == platform_id:
            return platform
    return None


def iter_browser_clients() -> tuple[BrowserClientSpec, ...]:
    return tuple(b for plugin in get_plugins() for b in plugin.browsers)


def get_vault_provider() -> VaultProvider | None:
    for plugin in get_plugins():
        if plugin.vault_provider is not None:
            return plugin.vault_provider
    return None


def iter_search_providers() -> tuple[SearchProvider, ...]:
    return tuple(s for plugin in get_plugins() for s in plugin.search_providers)


def get_sync_provider() -> SyncProvider | None:
    for plugin in get_plugins():
        if plugin.sync_provider is not None:
            return plugin.sync_provider
    return None


def get_entitlement_provider() -> EntitlementProvider | None:
    for plugin in get_plugins():
        if plugin.entitlement_provider is not None:
            return plugin.entitlement_provider
    return None


def get_license_context() -> LicenseContext:
    provider = get_entitlement_provider()
    if provider is None:
        return _DEFAULT_LICENSE
    try:
        resolved = provider.resolve()
    except Exception:
        log.warning(
            "EntitlementProvider %r failed; falling back to OSS license context",
            provider.id,
            exc_info=True,
        )
        return _DEFAULT_LICENSE
    if not isinstance(resolved, LicenseContext):
        log.warning(
            "EntitlementProvider %r returned %s instead of LicenseContext; falling back to OSS",
            provider.id,
            type(resolved).__name__,
        )
        return _DEFAULT_LICENSE
    return resolved


def iter_workbench_actions() -> tuple[WorkbenchAction, ...]:
    return tuple(a for plugin in get_plugins() for a in plugin.workbench_actions)


def iter_collector_hooks(stage: str | None = None) -> tuple[CollectorHook, ...]:
    hooks = tuple(h for plugin in get_plugins() for h in plugin.collector_hooks)
    if stage is None:
        return hooks
    return tuple(h for h in hooks if h.stage == stage)


def iter_health_checks() -> tuple[HealthCheck, ...]:
    return tuple(c for plugin in get_plugins() for c in plugin.health_checks)
