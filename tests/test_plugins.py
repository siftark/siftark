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
