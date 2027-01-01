"""Stage 2 OSS onboarding, plugin seam, secrets, local-LLM HTTP, search API & CLI/bridge tests.

100% offline: zero network calls, zero host ~/.secrets touches, zero host macOS Keychain calls,
zero GUI launches.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import httpx
import pytest

from siftark.agent.network import PublicNetwork, PublicWebError
from siftark.agent.tools import AgentTools
from siftark.application import connections
from siftark.application.workspace import Workspace
from siftark.cli import app as cli_app
from siftark.cli import packaged
from siftark.desktop import bridge, browser_link, native_host, views
from siftark.identity import CanonicalIdentity, parse
from siftark.plugins import (
    BrowserClientSpec,
    EmbedRule,
    PlatformPlugin,
    Plugin,
    SourcePalette,
    VaultProvider,
    load_plugins,
    reset_plugins,
)
from siftark.policy import (
    DEFAULT_POLICY_DICT,
    NetworkGuard,
    Policy,
    load_policy,
)
from siftark.policy.chat import is_loopback_http_url
from siftark.policy.secrets import (
    ALLOWED_ENV_SECRETS,
    SecretRefError,
    default_secrets_dir,
    read_secret,
    resolve_env_secret,
    secret_is_available,
    write_secret,
)
from siftark.search.embeddings import (
    DEFAULT_EMBEDDING_MODEL,
    EMBEDDING_HF_REPO,
    EMBEDDING_HF_REVISION,
    download_embeddings,
    embedding_cache_status,
)
from siftark.search.scope import SearchScope
from siftark.service import ClipService, LibraryConfig, default_config
from siftark.service.user_config import (
    DEFAULT_BACKUP_ROOT,
    DEFAULT_EXTENSION_ID,
    DEFAULT_LIBRARY_ROOT,
    is_valid_extension_id,
    load_raw_config,
    load_user_config,
    save_user_config,
)

# ---------------------------------------------------------------------------
# 1. user_config.py — neutral defaults, priority order, unknown key preservation
# ---------------------------------------------------------------------------


def test_user_config_defaults_and_env_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_file = tmp_path / "app" / "config.json"
    monkeypatch.setenv("SIFTARK_CONFIG_PATH", str(cfg_file))
    monkeypatch.delenv("SIFTARK_LIBRARY_ROOT", raising=False)
    monkeypatch.delenv("CLIP_LIBRARY_ROOT", raising=False)
    monkeypatch.delenv("SIFTARK_BACKUP_ROOT", raising=False)
    monkeypatch.delenv("SIFTARK_SECRETS_DIR", raising=False)
    monkeypatch.delenv("SIFTARK_EXTENSION_ID", raising=False)

    # Neutral defaults when no config.json and no env vars exist.
    u0 = load_user_config()
    assert u0.library_root == DEFAULT_LIBRARY_ROOT.expanduser()
    assert u0.backup_root == DEFAULT_BACKUP_ROOT.expanduser()
    assert u0.extension_id == DEFAULT_EXTENSION_ID
    assert u0.config_path == cfg_file

    # Persist config.json with an extra unknown plugin key (e.g. x_vault_root).
    custom_root = tmp_path / "cfg-library"
    custom_backup = tmp_path / "cfg-backups"
    custom_ext = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    save_user_config(
        {
            "library_root": str(custom_root),
            "backup_root": str(custom_backup),
            "extension_id": custom_ext,
            "x_vault_root": "/custom/plugin/vault",
        }
    )
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600

    # Partial update preserves unrelated plugin keys!
    save_user_config({"backup_root": str(custom_backup)})
    raw = load_raw_config()
    assert raw["x_vault_root"] == "/custom/plugin/vault"
    assert raw["library_root"] == str(custom_root)

    # config.json beats neutral default.
    u1 = load_user_config()
    assert u1.library_root == custom_root
    assert u1.backup_root == custom_backup
    assert u1.extension_id == custom_ext
    assert default_config().library_root == custom_root

    # CLIP_LIBRARY_ROOT (legacy fallback) beats config.json.
    legacy_env = tmp_path / "legacy-env-lib"
    monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(legacy_env))
    assert load_user_config().library_root == legacy_env
    assert default_config().library_root == legacy_env

    # SIFTARK_LIBRARY_ROOT (primary) beats CLIP_LIBRARY_ROOT and config.json.
    primary_env = tmp_path / "primary-env-lib"
    monkeypatch.setenv("SIFTARK_LIBRARY_ROOT", str(primary_env))
    assert load_user_config().library_root == primary_env
    assert default_config().library_root == primary_env

    # Extension ID validation & env override.
    assert is_valid_extension_id(DEFAULT_EXTENSION_ID)
    assert not is_valid_extension_id("not-valid-id")
    assert not is_valid_extension_id("zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz")  # z outside a-p
    override_ext = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    monkeypatch.setenv("SIFTARK_EXTENSION_ID", override_ext)
    assert load_user_config().extension_id == override_ext
    assert native_host.active_origin() == f"chrome-extension://{override_ext}/"

    # Invalid env extension_id falls back cleanly to config.json.
    monkeypatch.setenv("SIFTARK_EXTENSION_ID", "INVALID!")
    assert load_user_config().extension_id == custom_ext


def test_save_user_config_refuses_to_wipe_corrupt_oversized_or_unreadable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """B04 regression: save_user_config must fail closed without overwriting damaged config.json."""
    # 1. Corrupt JSON -> raises ValueError, exact bytes preserved.
    corrupt = tmp_path / "corrupt" / "config.json"
    corrupt.parent.mkdir()
    corrupt_bytes = b'{"x_vault_root": "/keep/me", "broken": '
    corrupt.write_bytes(corrupt_bytes)
    with pytest.raises(ValueError, match="malformed"):
        save_user_config({"library_root": str(tmp_path / "new")}, path=corrupt)
    assert corrupt.read_bytes() == corrupt_bytes

    # 2. Non-object JSON -> raises ValueError, exact bytes preserved.
    non_obj = tmp_path / "non_obj" / "config.json"
    non_obj.parent.mkdir()
    non_obj.write_text('["not", "a", "dict"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="non-object"):
        save_user_config({"library_root": str(tmp_path / "new")}, path=non_obj)
    assert non_obj.read_text(encoding="utf-8") == '["not", "a", "dict"]\n'

    # 3. Oversized (> 256 KiB) valid JSON -> raises ValueError, exact bytes preserved.
    oversized = tmp_path / "oversized" / "config.json"
    oversized.parent.mkdir()
    big_payload = json.dumps({"plugin_blob": "x" * 270_000}).encode("utf-8")
    oversized.write_bytes(big_payload)
    with pytest.raises(ValueError, match="larger than"):
        save_user_config({"library_root": str(tmp_path / "new")}, path=oversized)
    assert oversized.read_bytes() == big_payload

    # 4. Invalid UTF-8 -> raises ValueError, exact bytes preserved.
    bad_utf8 = tmp_path / "bad_utf8" / "config.json"
    bad_utf8.parent.mkdir()
    bad_utf8.write_bytes(b"\xff\xfe{}")
    with pytest.raises(ValueError, match="unreadable"):
        save_user_config({"library_root": str(tmp_path / "new")}, path=bad_utf8)
    assert bad_utf8.read_bytes() == b"\xff\xfe{}"

    # 5. Directory / non-regular path -> raises ValueError, directory untouched.
    as_dir = tmp_path / "as_dir" / "config.json"
    as_dir.mkdir(parents=True)
    with pytest.raises(ValueError, match="non-regular"):
        save_user_config({"library_root": str(tmp_path / "new")}, path=as_dir)
    assert as_dir.is_dir()

    # 6. Symlink target -> raises ValueError, target untouched.
    real_target = tmp_path / "real_target.json"
    real_target.write_text('{"keep": true}\n', encoding="utf-8")
    sym_cfg = tmp_path / "sym" / "config.json"
    sym_cfg.parent.mkdir()
    sym_cfg.symlink_to(real_target)
    with pytest.raises(ValueError, match="symlink"):
        save_user_config({"library_root": str(tmp_path / "new")}, path=sym_cfg)
    assert real_target.read_text(encoding="utf-8") == '{"keep": true}\n'

    # 7. Unreadable existing file (chmod 000) -> raises ValueError, original bytes intact.
    if os.geteuid() != 0:
        unreadable = tmp_path / "unreadable" / "config.json"
        unreadable.parent.mkdir()
        original = b'{"x_vault_root": "/must/survive"}\n'
        unreadable.write_bytes(original)
        unreadable.chmod(0o000)
        try:
            with pytest.raises(ValueError, match="unreadable"):
                save_user_config({"library_root": str(tmp_path / "new")}, path=unreadable)
        finally:
            unreadable.chmod(0o600)
        assert unreadable.read_bytes() == original

    # 8. Non-existent file (FileNotFoundError) -> creates config cleanly.
    fresh = tmp_path / "fresh" / "config.json"
    monkeypatch.setenv("SIFTARK_CONFIG_PATH", str(fresh))
    save_user_config({"library_root": str(tmp_path / "lib")})
    assert json.loads(fresh.read_text(encoding="utf-8")) == {
        "library_root": str(tmp_path / "lib")
    }


# ---------------------------------------------------------------------------
# 2. policy/secrets.py — 0600 dir, env allowlist, mockable KeychainBackend
# ---------------------------------------------------------------------------


def test_secrets_app_private_dir_env_allowlist_and_mock_keychain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    secrets_dir = tmp_path / "app-secrets"
    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(secrets_dir))
    assert default_secrets_dir() == secrets_dir

    # write_secret creates 0700 dir and 0600 file.
    written = write_secret("demo_api_key", "sk-test-1234567890")
    assert written == secrets_dir / "demo_api_key"
    assert stat.S_IMODE(secrets_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(written.stat().st_mode) == 0o600
    assert read_secret(str(written)) == "sk-test-1234567890"
    assert secret_is_available(str(written)) is True

    # Path traversal outside secrets_dir is rejected.
    outside = tmp_path / "outside.txt"
    outside.write_text("do-not-read", encoding="utf-8")
    with pytest.raises(SecretRefError):
        read_secret(str(outside))

    # env:<VAR> allowlist works; non-allowlisted vars are rejected!
    assert "OPENAI_API_KEY" in ALLOWED_ENV_SECRETS
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai-secret")
    assert read_secret("env:OPENAI_API_KEY") == "sk-env-openai-secret"
    assert secret_is_available("env:OPENAI_API_KEY") is True
    assert resolve_env_secret("OPENAI_API_KEY") == "sk-env-openai-secret"

    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "should-never-read")
    with pytest.raises(SecretRefError):
        read_secret("env:AWS_SECRET_ACCESS_KEY")
    with pytest.raises(SecretRefError):
        read_secret("env:PATH")

    # Mock KeychainBackend protocol — zero host macOS Keychain / security subprocess calls!
    class _FakeKeychain:
        def __init__(self) -> None:
            self.store: dict[tuple[str, str], str] = {}

        def get(self, service: str, account: str) -> str | None:
            return self.store.get((service, account))

        def set(self, service: str, account: str, secret: str) -> None:
            self.store[(service, account)] = secret

        def delete(self, service: str, account: str) -> None:
            self.store.pop((service, account), None)

    kc = _FakeKeychain()
    kc.set("app.siftark.desktop", "deepseek", "sk-keychain-offline-999")
    assert read_secret("keychain:deepseek", keychain=kc) == "sk-keychain-offline-999"
    assert secret_is_available("keychain:deepseek", keychain=kc) is True
    with pytest.raises(SecretRefError):
        read_secret("keychain:missing", keychain=kc)
    assert secret_is_available("keychain:missing", keychain=kc) is False
    with pytest.raises(SecretRefError):
        read_secret("keychain:bad/account", keychain=kc)


# ---------------------------------------------------------------------------
# 3. plugins.py end-to-end discovery, Nav.source_meta / features, bridge, CLI
# ---------------------------------------------------------------------------


def test_plugins_end_to_end_discovery_nav_bridge_and_packaged_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def _parse_demo(split):
        segs = [s for s in split.path.split("/") if s]
        if len(segs) >= 2 and segs[0] == "watch":
            return CanonicalIdentity("demo_stream", segs[1], None, {})
        return None

    demo_plugin = Plugin(
        name="demo-e2e-plugin",
        version="1.2.3",
        platforms=(
            PlatformPlugin(
                id="demo_stream",
                label="DemoStream",
                source_kind="demo_stream",
                palette=SourcePalette(
                    fg_light="#112233",
                    bg_light="#E8F0FE",
                    fg_dark="#AACCFF",
                    bg_dark="#1A2636",
                ),
                icon_key="video",
                hosts=frozenset({"stream.demo.example"}),
                short_link_hosts=frozenset({"dm.example"}),
                external_url_prefixes=("https://stream.demo.example/",),
                embed_rule=EmbedRule(
                    provider="demo_stream",
                    host="embed.demo.example",
                    path="/player",
                ),
                is_video=True,
                supports_local_asr=True,
                parse_url=_parse_demo,
            ),
        ),
        browsers=(
            BrowserClientSpec(
                id="demo_browser",
                display_name="Demo Browser",
                app_support_relpath="DemoCorp/DemoBrowser",
                launcher_name="demo-host",
            ),
        ),
        vault_provider=VaultProvider(
            id="demo_vault",
            display_name="Demo Vault",
            is_configured=lambda: True,
            workbench_url_prefix=lambda: "demo-vault:",
            vault_page=lambda _ws, **_kw: {"items": [{"id": "v1"}], "total": 1},
        ),
        packaged_cli_commands=frozenset({"demo-plugin-cmd"}),
        bridge_commands={"demo_ping": lambda _ws, echo="ok": {"echo": echo}},
    )

    class _GoodEP:
        name = "demo_good"

        def load(self):
            return lambda: demo_plugin

    class _BrokenEP:
        name = "demo_broken"

        def load(self):
            raise RuntimeError("simulated broken third-party plugin")

    # Faulty entry point must be skipped safely without breaking good plugins!
    reset_plugins()
    monkeypatch.setattr(
        "siftark.plugins.entry_points",
        lambda *, group: [_BrokenEP(), _GoodEP()] if group == "siftark.plugins" else [],
    )
    loaded = load_plugins()
    assert [p.name for p in loaded] == ["demo-e2e-plugin"]

    # Identity parsing & short-link host discovery work via entry-point plugin.
    parsed = parse("https://stream.demo.example/watch/vid42")
    assert parsed.identity.dedup_key() == ("demo_stream", "vid42", None)

    # Desktop Nav carries source_meta and features matching #27 contract!
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib"), embedder=None))
    try:
        nav = views.navigation(ws)
        assert "demo_stream" in nav["source_meta"]
        assert nav["source_meta"]["demo_stream"] == {
            "fg_light": "#112233",
            "bg_light": "#E8F0FE",
            "fg_dark": "#AACCFF",
            "bg_dark": "#1A2636",
            "icon_key": "video",
        }
        features = nav["features"]
        assert features["vault_enabled"] is True
        assert features["vault_workbench_prefix"] == "demo-vault:"
        assert "https://stream.demo.example/" in features["external_url_prefixes"]
        assert any(p["id"] == "demo_stream" for p in features["asr_platforms"])
        assert any(r["provider"] == "demo_stream" for r in features["embed_rules"])
        assert features["library_root"] == str(ws.service.cfg.library_root)
        assert features["sample"] is False

        # Bridge dispatches both vault_page and plugin custom bridge_commands.
        vp = bridge.respond(ws, bridge.Request(id=1, op="vault_page", args={}))
        assert vp["data"] == {"items": [{"id": "v1"}], "total": 1}
        dp = bridge.respond(ws, bridge.Request(id=2, op="demo_ping", args={"echo": "hi"}))
        assert dp["data"] == {"echo": "hi"}

        # BrowserInbox.clients includes plugin BrowserClientSpec.
        inbox = bridge.respond(ws, bridge.Request(id=3, op="browser_inbox", args={}))["data"]
        assert any(c["id"] == "demo_browser" for c in inbox["clients"])
    finally:
        ws.close()

    # Packaged CLI allowlist merges plugin packaged_cli_commands cleanly.
    top_cmds, sub_cmds = packaged._effective_allowlists()
    assert "demo-plugin-cmd" in top_cmds
    assert "embeddings" in top_cmds
    assert "config" in sub_cmds["mcp"]
    assert "x-vault" not in top_cmds


def test_oss_default_nav_features_without_plugins(tmp_path: Path):
    ws = Workspace(ClipService(LibraryConfig(tmp_path / "lib"), embedder=None))
    try:
        nav = views.navigation(ws)
        features = nav["features"]
        assert features["vault_enabled"] is False
        assert features["vault_workbench_prefix"] is None
        assert features["external_url_prefixes"] == []
        assert features["asr_platforms"] == []
        assert features["embed_rules"] == []
        assert nav["source_meta"] == {}
        err = bridge.respond(ws, bridge.Request(id=1, op="vault_page", args={}))
        assert "error" in err
    finally:
        ws.close()


# ---------------------------------------------------------------------------
# 4. Local-LLM HTTP allowlist (Ollama / LM Studio / oMLX) vs strict SSRF block
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:11434/v1",
        "http://localhost:1234/v1",
        "http://127.0.0.1:8000/v1",
        "http://[::1]:11434/v1",
    ],
)
def test_local_llm_loopback_http_opt_in_allowed_without_api_key(tmp_path: Path, url: str):
    from pydantic import SecretStr

    assert is_loopback_http_url(url) is True
    service = ClipService(LibraryConfig(tmp_path / "lib"), embedder=None)
    ver = connections.revision(service.policy)

    # Without allow_local_http=True, plain HTTP loopback is still rejected!
    with pytest.raises((connections.ChoiceError, ValueError)):
        connections.save_provider(
            service, ver, "", "Local", url, SecretStr(""), True, False, allow_local_http=False
        )

    # With explicit allow_local_http=True and empty key, loopback succeeds and persists!
    res = connections.save_provider(
        service, ver, "", "Local Ollama", url, SecretStr(""), True, False, allow_local_http=True
    )
    pid = res["provider"]
    reloaded = load_policy(service.cfg.policy_path)
    prov = next(p for p in reloaded.chat.providers if p.id == pid)
    assert prov.allow_local_http is True
    assert prov.key_ref == ""
    assert prov.url == url

    # Model can be saved and selected as default with empty key_ref!
    connections.save_model(
        service,
        connections.revision(service.policy),
        pid,
        "",
        connections.ModelSpec(
            name="qwen3:8b",
            model="qwen3:8b",
            wire="compatible",
            context=32768,
            output=4096,
        ),
    )
    mid = service.policy.chat.providers[-1].models[0].id
    connections.select_default(service, connections.revision(service.policy), mid, background=True)
    reloaded2 = load_policy(service.cfg.policy_path)
    assert reloaded2.llm is not None
    assert reloaded2.llm.allow_local_http is True
    assert reloaded2.llm.key_ref == ""


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://192.168.1.5:11434/v1",
        "http://10.0.0.1:8000/v1",
        "http://172.16.0.10:1234/v1",
        "http://169.254.169.254/latest/meta-data/",
        "http://example.com/v1",
        "http://127.0.0.1.nip.io:11434/v1",
    ],
)
def test_local_llm_http_strictly_blocks_lan_metadata_and_public_http(
    tmp_path: Path, blocked_url: str
):
    from pydantic import SecretStr

    assert is_loopback_http_url(blocked_url) is False
    service = ClipService(LibraryConfig(tmp_path / "lib"), embedder=None)
    ver = connections.revision(service.policy)
    with pytest.raises((connections.ChoiceError, ValueError)):
        connections.save_provider(
            service, ver, "", "Evil", blocked_url, SecretStr(""), True, False, allow_local_http=True
        )


# ---------------------------------------------------------------------------
# 5. Search API seam: unconfigured honest notice, built-in Brave/SearXNG, no scraping
# ---------------------------------------------------------------------------


def test_search_api_seam_unconfigured_and_builtin_providers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assert not hasattr(PublicNetwork, "_search_page")

    policy = Policy.from_dict(DEFAULT_POLICY_DICT)
    guard = NetworkGuard(policy, resolver=lambda _h: ["93.184.216.34"])

    # Unconfigured -> PublicWebError("search_unconfigured") and non-fatal AgentTools notice.
    net = PublicNetwork(
        policy,
        guard=guard,
        transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
    )
    with pytest.raises(PublicWebError) as exc_info:
        asyncio.run(net.search("siftark"))
    assert exc_info.value.category == "search_unconfigured"

    service = ClipService(LibraryConfig(tmp_path / "lib"), embedder=None)
    with service.catalog_connection() as conn:
        tools = AgentTools(
            conn,
            policy=service.policy,
            library_root=service.cfg.library_root,
            scope=SearchScope(),
            resource_id=None,
            web_research=True,
            network=net,
            workdir=tmp_path,
        )
        notice_res = asyncio.run(tools.search_public_web("siftark"))
        assert notice_res["state"] == "unconfigured"
        assert notice_res["results"] == []
        assert "TAVILY_API_KEY" in notice_res["message"]

    # Built-in Brave Search API opt-in.
    monkeypatch.setenv("BRAVE_API_KEY", "brave-test-key")
    brave_net = PublicNetwork(
        policy,
        guard=guard,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "web": {
                        "results": [
                            {
                                "url": "https://docs.example.org/siftark",
                                "title": "Siftark Docs",
                                "description": "Local-first knowledge vault.",
                            },
                            {
                                "url": "http://169.254.169.254/latest",
                                "title": "Metadata",
                                "description": "Blocked SSRF",
                            },
                        ]
                    }
                },
            )
            if req.headers.get("x-subscription-token") == "brave-test-key"
            else httpx.Response(401)
        ),
    )
    brave_hits = asyncio.run(brave_net.search("siftark"))
    assert [h["url"] for h in brave_hits] == ["https://docs.example.org/siftark"]

    # Built-in SearXNG loopback opt-in (and LAN blocked!).
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.setenv("SIFTARK_SEARXNG_URL", "http://127.0.0.1:8888")
    searx_net = PublicNetwork(
        policy,
        guard=guard,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": "https://github.com/example/siftark",
                            "title": "GitHub Repo",
                            "content": "Open-source vault",
                        }
                    ]
                },
            )
        ),
    )
    searx_hits = asyncio.run(searx_net.search("siftark"))
    assert [h["url"] for h in searx_hits] == ["https://github.com/example/siftark"]

    # Non-loopback plain HTTP SearXNG is rejected!
    monkeypatch.setenv("SIFTARK_SEARXNG_URL", "http://192.168.1.99:8888")
    with pytest.raises(PublicWebError):
        asyncio.run(searx_net.search("siftark"))


# ---------------------------------------------------------------------------
# 6. Multi-browser Native Messaging registration (6 macOS browsers + custom root)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client", ["chrome", "arc", "brave", "edge", "vivaldi", "chromium"])
def test_multi_browser_native_messaging_registration_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: str
):
    import plistlib

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(browser_link.sys, "platform", "darwin")
    bundle = tmp_path / "Siftark.app"
    resources = bundle / "Contents/Resources"
    host = resources / "browser/host"
    host.parent.mkdir(parents=True)
    host.write_text("#!/bin/sh\n", encoding="utf-8")
    host.chmod(0o700)
    ext = host.parent / "extension"
    ext.mkdir()
    (ext / "manifest.json").write_text('{"name":"Siftark Clipper"}', encoding="utf-8")
    binary = resources / "runtime/bin/python3"
    binary.parent.mkdir(parents=True)
    binary.write_text("", encoding="utf-8")
    (resources.parent / "Info.plist").write_bytes(
        plistlib.dumps(
            {"CFBundleIdentifier": "app.siftark.desktop", "CFBundleShortVersionString": "0.1.0"}
        )
    )
    monkeypatch.setattr(browser_link.sys, "executable", str(binary))

    cfg = default_config(tmp_path / "my-custom-library")
    link = browser_link.installed_link(cfg, client=client)
    assert link is not None and link.state() == "available"
    browser_link.register_local(cfg, client=client)
    assert link.state() == "registered"
    manifest = json.loads(link.manifest.read_text(encoding="utf-8"))
    assert manifest["name"] == native_host.HOST_NAME
    assert manifest["allowed_origins"] == [native_host.active_origin()]

    status = browser_link.browser_host_status()
    assert status[client] == "registered"


def test_custom_bundle_id_and_host_name_browser_pairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """B06 regression: custom --bundle-id / --host-name builds pair via SiftarkNativeHost."""
    import plistlib

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(browser_link.sys, "platform", "darwin")

    def _make_bundle(name: str, plist_data: dict) -> Path:
        bundle = tmp_path / f"{name}.app"
        resources = bundle / "Contents/Resources"
        host = resources / "browser/host"
        host.parent.mkdir(parents=True, exist_ok=True)
        host.write_text("#!/bin/sh\n", encoding="utf-8")
        host.chmod(0o700)
        ext = host.parent / "extension"
        ext.mkdir(exist_ok=True)
        (ext / "manifest.json").write_text('{"name":"Custom Clipper"}', encoding="utf-8")
        binary = resources / "runtime/bin/python3"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("", encoding="utf-8")
        (resources.parent / "Info.plist").write_bytes(plistlib.dumps(plist_data))
        return binary

    cfg = default_config(tmp_path / "custom-vault")

    # 1. Custom --bundle-id + valid SiftarkNativeHost works end-to-end.
    custom_host = "com.acme.myvault.clipper"
    custom_bin = _make_bundle(
        "MyVault",
        {
            "CFBundleIdentifier": "com.acme.myvault.desktop",
            "CFBundleShortVersionString": "0.1.0",
            "SiftarkNativeHost": custom_host,
        },
    )
    monkeypatch.setattr(browser_link.sys, "executable", str(custom_bin))
    assert native_host.active_host_name() == custom_host

    link = browser_link.installed_link(cfg, client="chrome")
    assert link is not None
    assert link.host_name == custom_host
    assert link.manifest.name == f"{custom_host}.json"
    assert link.expected["name"] == custom_host
    assert custom_host in link.extension.parts

    browser_link.register_local(cfg, client="chrome")
    assert link.state() == "registered"
    written = json.loads(link.manifest.read_text(encoding="utf-8"))
    assert written["name"] == custom_host
    assert written["allowed_origins"] == [native_host.active_origin()]
    assert browser_link.browser_host_status()["chrome"] == "registered"
    # Official default host manifest was NOT touched.
    assert browser_link.browser_host_status(host_name=native_host.HOST_NAME)["chrome"] == "detected"

    # 2. Invalid SiftarkNativeHost is rejected even when CFBundleIdentifier matches official ID.
    for bad_host in ("../evil", "BAD.UPPER", "nodot", "", "a..b", "com.bad/path", 123):
        bad_bin = _make_bundle(
            f"Bad_{abs(hash(str(bad_host)))}",
            {
                "CFBundleIdentifier": browser_link.BUNDLE_ID,
                "CFBundleShortVersionString": "0.1.0",
                "SiftarkNativeHost": bad_host,
            },
        )
        monkeypatch.setattr(browser_link.sys, "executable", str(bad_bin))
        assert browser_link.installed_link(cfg, client="chrome") is None

    # 3. Demo bundle (.demo suffix) is rejected even if SiftarkNativeHost is valid.
    demo_bin = _make_bundle(
        "MyVaultDemo",
        {
            "CFBundleIdentifier": "com.acme.myvault.desktop.demo",
            "CFBundleShortVersionString": "0.1.0",
            "SiftarkNativeHost": custom_host,
        },
    )
    monkeypatch.setattr(browser_link.sys, "executable", str(demo_bin))
    assert browser_link.installed_link(cfg, client="chrome") is None

    # 4. Unrelated third-party bundle without SiftarkNativeHost is rejected.
    foreign_bin = _make_bundle(
        "OtherApp",
        {"CFBundleIdentifier": "com.other.unrelated", "CFBundleShortVersionString": "1.0.0"},
    )
    monkeypatch.setattr(browser_link.sys, "executable", str(foreign_bin))
    assert browser_link.installed_link(cfg, client="chrome") is None
    assert native_host.active_host_name() == native_host.HOST_NAME


# ---------------------------------------------------------------------------
# 7. On-demand embeddings (pinned repo/rev, FTS5 fallback) + doctor + mcp config + bridge ops
# ---------------------------------------------------------------------------


def test_embeddings_status_download_and_graceful_fts_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cache_dir = tmp_path / "models" / "qwen3-embedding-0.6b"
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(cache_dir))

    # Before download: clean FTS5-only status, zero crash!
    st0 = embedding_cache_status()
    assert st0["installed"] is False
    assert st0["mode"] == "fts_only"
    assert st0["repo"] == EMBEDDING_HF_REPO
    assert st0["revision"] == EMBEDDING_HF_REVISION
    assert st0["model"] == DEFAULT_EMBEDDING_MODEL

    # Search works gracefully in FTS5-only mode when embedder is absent.
    service = ClipService(LibraryConfig(tmp_path / "lib"), embedder=None)
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title) "
            "VALUES ('r1','web','https://example.org/fts','article','FTS5 Fallback Note')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,coverage_mode,coverage_complete,dir) "
            "VALUES ('c1','r1','https://example.org/fts','2026-12-31T00:00:00Z',"
            "'public','full_text',1,'objects/r1/captures/c1')"
        )
        conn.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,text,origin) "
            "VALUES ('d1','c1',0,'Graceful FTS5 search without local onnx weights','source')"
        )
        conn.commit()
    outcome = service.search("Graceful FTS5")
    assert len(outcome.hits) == 1 and outcome.hits[0].doc_id == "d1"

    # Mocked download verifies exact pinned HF repo & commit revision!
    seen_calls: list[dict] = []

    def _fake_downloader(*, repo_id: str, revision: str, cache_dir: str) -> str:
        seen_calls.append({"repo_id": repo_id, "revision": revision, "cache_dir": cache_dir})
        snap = (
            Path(cache_dir)
            / "models--Qdrant--Qwen3-Embedding-0.6B-onnx"
            / "snapshots"
            / revision
        )
        (snap / "onnx").mkdir(parents=True, exist_ok=True)
        (snap / "onnx" / "model.onnx").write_bytes(b"\x08\x01" + b"\x00" * 128)
        (snap / "tokenizer.json").write_text('{"version": "1.0"}', encoding="utf-8")
        return str(snap)

    st1 = download_embeddings(downloader=_fake_downloader)
    assert seen_calls == [
        {
            "repo_id": EMBEDDING_HF_REPO,
            "revision": EMBEDDING_HF_REVISION,
            "cache_dir": str(cache_dir),
        }
    ]
    assert st1["installed"] is True
    assert st1["mode"] == "hybrid"


def test_cli_doctor_mcp_config_embeddings_and_bridge_onboarding_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    lib = tmp_path / "lib"
    cache_dir = tmp_path / "models"
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(cache_dir))
    ClipService(LibraryConfig(lib), embedder=None)

    # siftark doctor (--json & human)
    assert cli_app.main(["doctor", "--root", str(lib), "--json"]) == 0
    doc_json = json.loads(capsys.readouterr().out)
    assert doc_json["ok"] is True
    env_info = doc_json["data"]["environment"]
    assert {"python", "yt_dlp", "ffmpeg", "cwebp", "embeddings", "browser_host", "plugins"} <= set(
        env_info
    )
    assert env_info["embeddings"]["mode"] == "fts_only"

    assert cli_app.main(["doctor", "--root", str(lib)]) == 0
    human_doctor = capsys.readouterr().out
    assert "Python" in human_doctor and "Embeddings" in human_doctor

    # siftark mcp config (--json & human)
    assert cli_app.main(["mcp", "config", "--root", str(lib), "--json"]) == 0
    mcp_out = json.loads(capsys.readouterr().out)
    assert [c["id"] for c in mcp_out["clients"]] == [
        "claude_desktop",
        "claude_code",
        "cursor",
        "codex",
    ]
    assert str(lib.resolve()) in mcp_out["clients"][0]["snippet"]
    assert cli_app.main(["mcp", "config", "--root", str(lib)]) == 0
    human_mcp = capsys.readouterr().out
    assert "Claude Desktop" in human_mcp and "Codex" in human_mcp

    # siftark embeddings status (--json)
    assert cli_app.main(["embeddings", "status", "--json"]) == 0
    emb_out = json.loads(capsys.readouterr().out)
    assert emb_out["installed"] is False
    assert emb_out["revision"] == EMBEDDING_HF_REVISION

    # Bridge onboarding ops: open_sample_vault, set_library_root, mcp_config, embedding_status
    ws = Workspace(ClipService(LibraryConfig(lib), embedder=None))
    try:
        from siftark.desktop import sample as sample_mod

        fake_sample = tmp_path / "sample-vault"
        monkeypatch.setattr(sample_mod, "SAMPLE_ROOT", fake_sample)
        r_sample = bridge.respond(ws, bridge.Request(id=1, op="open_sample_vault", args={}))
        assert r_sample["data"]["sample"] is True
        assert Path(r_sample["data"]["root"]) == fake_sample.resolve()
        assert (fake_sample / "catalog.sqlite").is_file()

        new_root = tmp_path / "chosen-library"
        r_root = bridge.respond(
            ws, bridge.Request(id=2, op="set_library_root", args={"path": str(new_root)})
        )
        assert r_root["data"]["restart_required"] is False
        assert load_user_config().library_root == new_root.resolve()

        # set_library_root rejects relative paths & symlink targets!
        assert "error" in bridge.respond(
            ws, bridge.Request(id=3, op="set_library_root", args={"path": "relative/path"})
        )
        sym = tmp_path / "sym-lib"
        sym.symlink_to(new_root)
        assert "error" in bridge.respond(
            ws, bridge.Request(id=4, op="set_library_root", args={"path": str(sym)})
        )

        r_mcp = bridge.respond(ws, bridge.Request(id=5, op="mcp_config", args={}))
        assert [c["id"] for c in r_mcp["data"]["clients"]] == [
            "claude_desktop",
            "claude_code",
            "cursor",
            "codex",
        ]

        r_emb = bridge.respond(ws, bridge.Request(id=6, op="embedding_status", args={}))
        assert r_emb["data"]["installed"] is False
    finally:
        ws.close()
