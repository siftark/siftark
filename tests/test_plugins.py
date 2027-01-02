"""Unit tests for the Siftark entry-point plugin contract."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from siftark import plugins
from siftark.plugins import (
    ENTRY_POINT_GROUP,
    BrowserClientSpec,
    EmbedRule,
    PlatformPlugin,
    Plugin,
    SearchProvider,
    SourcePalette,
    VaultProvider,
    get_platform_plugin,
    get_plugins,
    get_vault_provider,
    iter_browser_clients,
    iter_platform_plugins,
    iter_search_providers,
    load_plugins,
    register_plugin,
    reset_plugins,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    reset_plugins()
    yield
    reset_plugins()


def _sample_plugin() -> Plugin:
    return Plugin(
        name="sample-overlay",
        version="0.1.0",
        platforms=(
            PlatformPlugin(
                id="demo_site",
                label="Demo Site",
                source_kind="demo",
                palette=SourcePalette("#111111", "#EEEEEE", "#EEEEEE", "#111111"),
                hosts=frozenset({"demo.example"}),
                short_link_hosts=frozenset({"d.example"}),
                embed_rule=EmbedRule("demo_site", "player.demo.example", "/embed"),
                is_video=True,
                supports_local_asr=True,
            ),
        ),
        browsers=(
            BrowserClientSpec(
                id="alt-browser",
                display_name="Alt Browser",
                app_support_relpath="Example/AltBrowser",
                launcher_name="alt-host",
            ),
        ),
        vault_provider=VaultProvider(
            id="demo_vault",
            display_name="Demo Vault",
            is_configured=lambda: True,
        ),
        search_providers=(
            SearchProvider(
                id="demo_search",
                display_name="Demo Search",
                search=lambda q, limit=5: [{"title": q, "url": "https://example.com"}],
            ),
        ),
    )


def test_entry_point_group_and_frozen_dataclasses() -> None:
    assert ENTRY_POINT_GROUP == "siftark.plugins"
    plugin = _sample_plugin()
    with pytest.raises(FrozenInstanceError):
        plugin.name = "mutated"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        plugin.platforms[0].label = "mutated"  # type: ignore[misc]


def test_load_plugins_discovers_entry_points_and_skips_bad_ones(monkeypatch) -> None:
    good = _sample_plugin()

    class FakeEP:
        def __init__(self, name: str, loader):
            self.name = name
            self._loader = loader

        def load(self):
            return self._loader()

    eps = [
        FakeEP("factory_plugin", lambda: (lambda: good)),
        FakeEP("direct_plugin", lambda: Plugin(name="direct")),
        FakeEP("broken_plugin", lambda: (_ for _ in ()).throw(RuntimeError("boom"))),
        FakeEP("wrong_type", lambda: SimpleNamespace(name="not-a-plugin")),
    ]
    monkeypatch.setattr(
        plugins,
        "entry_points",
        lambda *, group: eps if group == ENTRY_POINT_GROUP else [],
    )

    loaded = load_plugins(force_reload=True)
    assert [p.name for p in loaded] == ["sample-overlay", "direct"]
    assert get_plugins() == loaded
    assert get_platform_plugin("demo_site") == good.platforms[0]
    assert get_platform_plugin("demo") == good.platforms[0]
    assert get_platform_plugin("missing") is None
    assert len(iter_platform_plugins()) == 1
    assert len(iter_browser_clients()) == 1
    assert get_vault_provider() == good.vault_provider
    assert len(iter_search_providers()) == 1


def test_manual_register_and_reset(monkeypatch) -> None:
    monkeypatch.setattr(plugins, "entry_points", lambda *, group: [])
    assert get_plugins() == ()
    register_plugin(_sample_plugin())
    assert len(get_plugins()) == 1
    reset_plugins()
    assert get_plugins() == ()


def test_plugins_v2_seams_localization_conflicts_and_stdlib_only(monkeypatch, caplog) -> None:
    import ast
    import logging
    from pathlib import Path

    from siftark.plugins import (
        PLUGIN_API_VERSION,
        CollectorHook,
        EntitlementProvider,
        HealthCheck,
        LicenseContext,
        SyncProvider,
        WorkbenchAction,
        get_entitlement_provider,
        get_license_context,
        get_sync_provider,
        iter_collector_hooks,
        iter_health_checks,
        iter_workbench_actions,
    )

    assert PLUGIN_API_VERSION == 2

    # Must stay 100% stdlib-only with zero internal siftark imports.
    tree = ast.parse(Path(plugins.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("siftark"), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("siftark"), node.module

    monkeypatch.setattr(plugins, "entry_points", lambda *, group: [])

    # OSS default license context with no plugins installed.
    default_lic = get_license_context()
    assert default_lic == LicenseContext(tier="oss", edition="community")
    assert default_lic.verified_offline is True
    assert get_sync_provider() is None
    assert get_entitlement_provider() is None
    assert iter_workbench_actions() == ()
    assert iter_collector_hooks() == ()
    assert iter_health_checks() == ()

    # v0.1.x Plugin remains 100% compatible with api_version == 1 default.
    v1 = _sample_plugin()
    assert v1.api_version == 1
    assert v1.readonly_bridge_commands == frozenset()
    assert v1.sync_provider is None
    assert v1.entitlement_provider is None

    # v2 Plugin with commercialization/enterprise seams + localization.
    sync_p = SyncProvider(
        id="cloud_sync",
        display_name="云同步",
        display_name_en="Cloud Sync",
        is_configured=lambda: True,
        status=lambda: {"ok": True},
        labels={"zh-CN": "云同步", "en-US": "Cloud Sync Pro"},
    )
    ent_p = EntitlementProvider(
        id="offline_license",
        display_name="Offline License",
        resolve=lambda: LicenseContext(
            tier="pro",
            edition="pro",
            capabilities=frozenset({"sync", "team_vault"}),
            seats=5,
            expires_at="2028-01-01T00:00:00Z",
            verified_offline=True,
            badge_labels={"zh-CN": "专业版", "en-US": "Pro"},
        ),
    )
    act = WorkbenchAction(
        id="sync_now",
        bridge_op="sync.now",
        placement="topbar",
        label="立即同步",
        labels={"en-US": "Sync Now"},
        readonly=False,
        requires_confirmation=False,
    )
    hook_pre = CollectorHook(id="h1", stage="pre_capture", handler=lambda x: x)
    hook_post = CollectorHook(id="h2", stage="post_capture", handler=lambda x: x)
    hc = HealthCheck(
        id="sync_health",
        label="同步健康",
        labels={"en-US": "Sync Health"},
        check=lambda: {"ok": True, "message": "healthy"},
    )
    plat_v2 = PlatformPlugin(
        id="localized_site",
        label="本地站",
        label_en="Local Site",
        description="描述",
        description_en="Description",
        source_kind="localized_site",
        labels={"en-US": "Localized Label"},
    )
    browser_v2 = BrowserClientSpec(
        id="b2",
        display_name="浏览器",
        display_name_en="Browser EN",
        app_support_relpath="Example/B2",
    )
    vault_v2 = VaultProvider(
        id="v2",
        display_name="书签库",
        display_name_en="Vault EN",
        is_configured=lambda: True,
    )
    search_v2 = SearchProvider(
        id="s2",
        display_name="搜索",
        display_name_en="Search EN",
        search=lambda q, limit=5: [],
    )
    v2 = Plugin(
        name="pro-plugin",
        version="2.0.0",
        api_version=PLUGIN_API_VERSION,
        min_core_version="0.2.0",
        labels={"zh-CN": "专业插件", "en-US": "Pro Plugin"},
        platforms=(plat_v2,),
        browsers=(browser_v2,),
        vault_provider=vault_v2,
        search_providers=(search_v2,),
        readonly_bridge_commands=frozenset({"sync.status"}),
        sync_provider=sync_p,
        entitlement_provider=ent_p,
        workbench_actions=(act,),
        collector_hooks=(hook_pre, hook_post),
        health_checks=(hc,),
    )
    register_plugin(v2)

    assert plat_v2.localized_label("zh-CN") == "本地站"
    assert plat_v2.localized_label("en-US") == "Localized Label"
    assert browser_v2.localized_display_name("en-US") == "Browser EN"
    assert vault_v2.localized_display_name("en-US") == "Vault EN"
    assert search_v2.localized_display_name("en-US") == "Search EN"
    assert sync_p.localized_display_name("en-US") == "Cloud Sync Pro"
    assert act.localized_label("en-US") == "Sync Now"
    assert hc.localized_label("en-US") == "Sync Health"

    assert get_sync_provider() == sync_p
    assert get_entitlement_provider() == ent_p
    lic = get_license_context()
    assert lic.tier == "pro" and lic.seats == 5 and "sync" in lic.capabilities
    assert iter_workbench_actions() == (act,)
    assert iter_collector_hooks() == (hook_pre, hook_post)
    assert iter_collector_hooks("post_capture") == (hook_post,)
    assert iter_health_checks() == (hc,)

    # Conflict warnings on duplicate sync_provider, entitlement_provider, workbench_actions.
    with caplog.at_level(logging.WARNING, logger="siftark.plugins"):
        register_plugin(
            Plugin(
                name="dup-plugin",
                sync_provider=SyncProvider(
                    id="other_sync",
                    display_name="Other",
                    is_configured=lambda: False,
                    status=lambda: {},
                ),
                entitlement_provider=EntitlementProvider(
                    id="other_ent",
                    display_name="Other Ent",
                    resolve=lambda: LicenseContext(),
                ),
                workbench_actions=(
                    WorkbenchAction(
                        id="sync_now",
                        bridge_op="other.sync",
                        placement="topbar",
                        label="Dup",
                    ),
                ),
            )
        )
    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "Multiple Siftark SyncProviders registered" in msg
    assert "Multiple Siftark EntitlementProviders registered" in msg
    assert "Duplicate Siftark workbench action id 'sync_now'" in msg

    # Broken entitlement provider falls back safely to OSS context.
    reset_plugins()
    register_plugin(
        Plugin(
            name="broken-ent",
            entitlement_provider=EntitlementProvider(
                id="bad",
                display_name="Bad",
                resolve=lambda: (_ for _ in ()).throw(RuntimeError("corrupt")),
            ),
        )
    )
    assert get_license_context() == LicenseContext(tier="oss", edition="community")
