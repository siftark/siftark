# Siftark Plugin & Overlay Developer Guide

Siftark keeps its open-source core lean, compliant, and easy to audit while supporting third-party or private extensions through **three minimal, zero-fork seams** (**Plugin API v2** in Python + data-driven Rust `Nav` + **`CONTRACT_VERSION = 2`** browser collectors). You can add new content platforms, browsers, search or sync providers, workbench actions, health checks, or active-tab collectors while running the **exact same unmodified Rust desktop binary**.

---

## Architecture Overview

| Layer | Extension Seam | Recompile Rust? |
| --- | --- | --- |
| **1. Python Core** | `importlib.metadata.entry_points(group="siftark.plugins")` (`PLUGIN_API_VERSION = 2`) | No |
| **2. Rust GPUI Desktop** | Data-driven `Nav` payload (`ui_language`, `sources`, `source_meta`, `features`, `clients`) + `<Bundle>/Resources/plugins/icons/<key>.svg` | No |
| **3. Browser Extension (MV3)** | `browser-extension/collectors.local.js` (`CONTRACT_VERSION = 2`) + `host_config.js` (composable multi-overlay) | No |

All three seams can be bundled together cleanly into one `.app` via `packaging/macos/build_native.py` (`--extra-package`, `--extension-overlay`, `--icons-overlay`, `--overlay-repo`).

---

## Seam 1: Python Entry Points (`siftark.plugins`, Plugin API v2)

Siftark discovers installed plugins lazily once at startup via `src/siftark/plugins.py` (`load_plugins()` / `get_plugins()`), reading the standard Python entry-point group **`siftark.plugins`**.

- Current contract version: **`PLUGIN_API_VERSION = 2`** (100% backward-compatible with v1 plugins whose `Plugin.api_version` defaults to `1`).
- `siftark.plugins` depends solely on the Python standard library so any layer can query plugins with zero import cycles.

### Registering a Plugin Package

In your plugin package's `pyproject.toml`:

```toml
[project]
name = "siftark-plugin-example"
version = "0.2.0"
requires-python = ">=3.12"
dependencies = []

[project.entry-points."siftark.plugins"]
example = "siftark_plugin_example:register_plugin"
```

### The `Plugin` Contract (API v2)

Your entry point returns a frozen `siftark.plugins.Plugin` instance:

| Slot | Type | What It Extends |
| --- | --- | --- |
| `name` / `version` | `str` | Plugin identifier and semantic version. |
| `api_version` | `int` (default `1`) | Declare `api_version=PLUGIN_API_VERSION` (`2`) for API v2 plugins. |
| `min_core_version` | `str \| None` | Optional minimum compatible Siftark core version. |
| `labels` | `LocalizedText` | Optional `{locale: text}` display labels (e.g. `{"zh-CN": "...", "en-US": "..."}`). |
| `platforms` | `tuple[PlatformPlugin, ...]` | Custom platform identity, URL parsing, `hosts` / `host_suffixes` / `short_link_hosts`, capture handler, optional `repair_saved_html` hook, optional ASR/vision media provider, CDN image referer rules, external URL allowlist prefixes, `embed_rule` and `embed_rules` (`tuple[EmbedRule, ...]`) for inline video playback allowlists, `SourcePalette` badge colors, icon key, and bilingual `label` / `label_en` / `description` / `description_en` / `labels` (`localized_label(locale)`). |
| `browsers` | `tuple[BrowserClientSpec, ...]` | Additional Chromium-family browser profiles (`id`, `display_name`, `display_name_en`, `labels`, `app_support_relpath`, `launcher_name`, `preferred`, `localized_display_name(locale)`) beyond built-in Chrome, Arc, Brave, Edge, Vivaldi, and Chromium. |
| `vault_provider` | `VaultProvider \| None` | Optional read-only external archive / companion vault integration (`id`, `display_name`, `display_name_en`, `labels`, `is_configured`, `workbench_url_prefix`, `vault_page`, `status`, `query`, `resolve_avatar`, `register_mcp`, `register_agent_tools`, `register_cli`). |
| `search_providers` | `tuple[SearchProvider, ...]` | Custom opt-in web search API providers (`id`, `display_name`, `display_name_en`, `labels`, `search`, `is_configured`) alongside built-in Tavily, Brave Search, and SearXNG. |
| `sync_provider` | `SyncProvider \| None` | **(v2)** Optional library synchronization provider (`id`, `display_name`, `display_name_en`, `labels`, `is_configured`, `status`, optional `sync_now`, `configure`, `register_cli`, `register_mcp`; accessed via `get_sync_provider()`). |
| `entitlement_provider` | `EntitlementProvider \| None` | **(v2)** Optional offline/commercial entitlement resolver (`id`, `display_name`, `resolve() -> LicenseContext`; accessed via `get_entitlement_provider()` / `get_license_context()`). Fails closed to OSS `LicenseContext(tier="oss", edition="community")` on error or invalid return type. |
| `workbench_actions` | `tuple[WorkbenchAction, ...]` | **(v2)** Declarative desktop workbench actions (`id`, `bridge_op`, `placement`, `label`, `labels`, `icon_key`, `readonly`, `requires_confirmation`, `platforms`; accessed via `iter_workbench_actions()`). |
| `collector_hooks` | `tuple[CollectorHook, ...]` | **(v2)** Optional lifecycle hooks for capture/ingest stages (`id`, `stage`, `handler`, `platforms`; accessed via `iter_collector_hooks(stage=...)`). |
| `health_checks` | `tuple[HealthCheck, ...]` | **(v2)** Read-only, zero-network diagnostic checks surfaced by `siftark doctor` (`id`, `label`, `labels`, `check`; accessed via `iter_health_checks()`). |
| `bridge_commands` | `Mapping[str, Callable]` | Additional allowlisted RPC handlers mounted in `siftark.desktop.bridge` (invoked with `(workspace, **args)` inside `use_locale(workspace.locale)`). |
| `readonly_bridge_commands` | `frozenset[str]` | **(v2)** Formal allowlist of plugin `bridge_commands` that are strictly read-only. Listed commands are permitted in read-only Sample mode and run without acquiring the exclusive `intake_lock`; unlisted plugin commands remain blocked in Sample mode and serialized by `intake_lock`. |
| `mcp_register` | `Callable \| None` | Thin startup hook invoked in `siftark.mcp_server.server` to register additional MCP tools. |
| `cli_register` | `Callable \| None` | Thin startup hook invoked in `siftark.cli.app` to register additional CLI subcommands. |
| `packaged_cli_commands` | `frozenset[str]` | Additional safe top-level or `cmd:subcmd` entries merged into the double-allowlisted packaged CLI (`siftark.cli.packaged`). Forbidden privileged commands (`approve`, `approve-request`, `deep-read`, `vision-sample`, `backup`, `restore-check`, `restore-backup`, `delete`, `purge`, `init`, `policy`, `worker`, `run-stages`, `gui`, `import`, etc.) and subcommand injections onto core commands are rejected unconditionally (failing fast in `build_native.py`). |
| `pending_dirs` | `tuple[str, ...]` | Optional crash-recovery staging directory names under the vault root registered alongside core `ALL_PENDING_DIRS` so backups/recovery account for in-flight plugin writes. |

### `LicenseContext` & `EntitlementProvider` (v2)

```python
@dataclass(frozen=True, slots=True)
class LicenseContext:
    tier: str = "oss"
    edition: str = "community"
    capabilities: frozenset[str] = frozenset()
    seats: int | None = None
    expires_at: str | None = None
    verified_offline: bool = True
    badge_labels: LocalizedText = field(default_factory=dict)
```

Pure OSS builds always resolve to `LicenseContext(tier="oss", edition="community")` with zero commercial prompts or upsell surfaces.

### Bilingual Localization Helpers (`LocalizedText`)

All v2 user-facing descriptors accept bilingual fields so Siftark's live `zh-CN` / `en-US` switcher works seamlessly across plugin UI labels:

- `PlatformPlugin`: `label`, `label_en`, `description`, `description_en`, `labels` -> `plugin.localized_label(locale)`
- `BrowserClientSpec`, `VaultProvider`, `SearchProvider`, `SyncProvider`: `display_name`, `display_name_en`, `labels` -> `.localized_display_name(locale)`
- `WorkbenchAction`, `HealthCheck`: `label`, `labels` -> `.localized_label(locale)`
- `LocalizedText` resolution order for `en-US`: `labels["en-US"]` -> `labels["en"]` -> matching `en-*` key -> `label_en` / `display_name_en` -> default `label` / `display_name`.

### Plugin API v2 Example

```python
from __future__ import annotations

from pathlib import Path
from siftark.plugins import (
    CollectorHook,
    HealthCheck,
    PLUGIN_API_VERSION,
    PlatformPlugin,
    Plugin,
    SourcePalette,
    WorkbenchAction,
)

ICON_DIR = Path(__file__).parent / "icons"


def parse_paper_url(url: str, expander=None):
    # Return a canonical PlatformIdentity or None if not matched.
    ...


def capture_paper(service, job_id: str, identity):
    # Use Siftark's CaptureWriter and NetworkGuard / SafeMediaSession.
    ...


def check_paper_cache(cfg) -> dict[str, object]:
    return {"ok": True, "detail": "ready"}


def paper_status_rpc(workspace) -> dict[str, object]:
    return {"status": "ready"}


def register_plugin() -> Plugin:
    return Plugin(
        name="siftark-plugin-example",
        version="0.2.0",
        api_version=PLUGIN_API_VERSION,
        labels={"zh-CN": "预印本扩展", "en-US": "Preprint Extension"},
        platforms=(
            PlatformPlugin(
                id="preprint",
                label="预印本",
                label_en="Preprint",
                labels={"zh-CN": "预印本", "en-US": "Preprint"},
                source_kind="preprint",
                icon_key="preprint",
                icon_path=ICON_DIR / "preprint.svg",
                palette=SourcePalette(
                    fg_light="#2C4A6B",
                    bg_light="#EEF3F8",
                    fg_dark="#9EC1E6",
                    bg_dark="#1E2B3A",
                ),
                hosts=frozenset({"preprints.example.org"}),
                short_link_hosts=frozenset(),
                parse_url=parse_paper_url,
                capture=capture_paper,
                external_url_prefixes=("https://preprints.example.org/",),
                is_video=False,
                supports_local_asr=False,
            ),
        ),
        bridge_commands={"preprint_status": paper_status_rpc},
        readonly_bridge_commands=frozenset({"preprint_status"}),
        workbench_actions=(
            WorkbenchAction(
                id="preprint.refresh_meta",
                bridge_op="preprint_status",
                placement="reader_toolbar",
                label="检查预印本状态",
                labels={"zh-CN": "检查预印本状态", "en-US": "Check Preprint Status"},
                icon_key="preprint",
                readonly=True,
                platforms=frozenset({"preprint"}),
            ),
        ),
        collector_hooks=(
            CollectorHook(
                id="preprint.normalize_doi",
                stage="post_parse",
                handler=lambda ctx: ctx,
                platforms=frozenset({"preprint"}),
            ),
        ),
        health_checks=(
            HealthCheck(
                id="preprint_cache",
                label="预印本缓存",
                labels={"zh-CN": "预印本缓存", "en-US": "Preprint Cache"},
                check=check_paper_cache,
            ),
        ),
    )
```

> **Security Rule for Plugins**: Always route external HTTP requests through `siftark.policy.network.NetworkGuard` and static image downloads through `siftark.media.safe_media.SafeMediaSession`, keep `HealthCheck` callbacks strictly read-only and zero-network, and never bypass Siftark's human approval queue for ASR, vision, or paid operations.

---

## Seam 2: Data-Driven Rust GPUI `Nav` Capabilities

You do **not** need to fork or recompile `desktop-native/` to surface a new platform, browser, sync provider, workbench action, or inline player in the macOS UI. The Rust desktop shell renders these dynamically from the `Nav` and `BrowserInbox` JSON payloads sent by `siftark.desktop.bridge`:

1. **Live Locale, Dynamic Source Filters, Badges & Icons (`Nav.ui_language`, `Nav.sources`, `Nav.source_meta`)**
   - `Nav.ui_language` carries the active locale (`"zh-CN"` or `"en-US"`); platform labels and vault/sync names are emitted in the active locale via `localized_label(locale)` / `localized_display_name(locale)`.
   - `Nav.sources` populates the sidebar and library filter pills directly from the backend.
   - `Nav.source_meta: HashMap<String, SourceMeta>` supplies light/dark badge colors (`fg_light`, `bg_light`, `fg_dark`, `bg_dark`) and `icon_key`.
   - `desktop-native/src/assets.rs` resolves `brand/<key>.svg` from built-in OSS icons (`x`, `github`, `youtube`, `image`, `web`) first, then looks up a safe single-segment filename under `<Bundle>/Resources/plugins/icons/<key>.svg` (populated by `--icons-overlay`), falling back gracefully to `brand/web.svg`.
2. **Backend-Gated Feature Flags (`Nav.features`)**
   - `vault_enabled: bool` & `vault_workbench_prefix: Option<String>`: Shows optional companion vault UI panels only when a `VaultProvider` plugin is installed and configured.
   - `sync_enabled: bool` & `sync_label: Option<String>`: **(v2)** Surfaces optional `SyncProvider` controls only when a sync plugin is installed.
   - `edition_badge: Option<String>`: **(v2)** Resolved from `get_license_context().badge_labels` only when `tier != "oss"` (always `None` in OSS builds).
   - `workbench_actions: Vec<WorkbenchAction>`: **(v2)** Localized declarative actions emitted from `iter_workbench_actions()`.
   - `external_url_prefixes: Vec<String>`: Extends the `OpenExternal` HTTPS URL allowlist beyond OSS defaults (`https://www.youtube.com/watch?v=`, `https://github.com/`, `https://x.com/`).
   - `asr_platforms: Vec<Link>`: Dynamically renders per-platform local ASR auto-transcription toggles in Settings.
   - `embed_rules: Vec<EmbedRule>`: Extends the macOS `WKWebView` inline player allowlist from **both** `PlatformPlugin.embed_rule` and `PlatformPlugin.embed_rules`, beyond built-in `www.youtube-nocookie.com/embed/`.
3. **Data-Driven Browser Pairing (`BrowserInbox.clients`)**
   - Renders every registered `BrowserClientSpec` (`{ id, name }`) in `⌘5` Browser Clips automatically.

### Hardened Rust / Obj-C Validation Invariants

Even when driven by plugin metadata, the Rust/Obj-C shell independently enforces:
- **No Path Traversal on Icons**: `icon_key` must be a clean single filename segment (no `/`, `..`, or symlinks escaping `Resources/plugins/icons/`).
- **Strict HTTPS Allowlisting**: `external_url_prefixes` must use `https://`.
- **Strict Embed Player Rules**: `embed_rules` only permits exact `(host, exact_path)` pairs over `https://` on port `443` with no userinfo, `..`, or whitespace, always running inside `WKWebsiteDataStore.nonPersistentDataStore()`.

---

## Seam 3: Browser Extension Collector Overlay (`CONTRACT_VERSION = 2`)

Siftark's MV3 browser extension (`browser-extension/`) uses plain ES modules (including `i18n.js` for bilingual ZH/EN UI) with **zero npm/bundler build step**.

- `browser-extension/collectors.js` exports `export const CONTRACT_VERSION = 2;` and imports `browser-extension/collectors.local.js` (OSS ships `export default [];`).
- `collectors.js` indexes registered collectors by exact `hosts` and `hostSuffixes` for O(1) matching and exposes helpers consumed by `background.js`, `popup.js`, `validation.js`, `capture.js`, and `outbox.js`:
  - `matchCollector(url)` / `clipKindFor(url)` — Matches a collector and returns its clip kind (`"video_ingest"`, `"page_rich"`, or `"link_only"`).
  - `collectorLabelFor(url, locale)` / `collectorHintFor(url, locale)` — Resolves bilingual popup badge labels and mode hints (`label` / `labelEn`, `hint` / `hintEn`, each supporting either a string or `(url, locale) => string`).
  - `cleanTitleWithCollectors(title, url)` / `canonicalizeWithCollectors(url)` — Normalizes page titles and canonical URLs.
  - `extraShortLinkHosts()` / `extraUnsafeKeys()` / `stripQueryKeysFor(url)` — Extends short-link recognition, unsafe query blocking, and per-site tracking parameter stripping.
  - `metaSelectorsFor(url)` / `videoMetaConfigFor(url)` — Supplies optional DOM selectors (`metaSelectors`, including `metaSelectors.coverPreview` and `coverUpgradeHosts`) so `capture.js` extracts author/published/cover metadata without hardcoding site DOM in core.
- `browser-extension/host_config.js` exports `HOST_NAME` (default `"app.siftark.clipper"`), allowing custom builds to override the Native Messaging host cleanly without editing `outbox.js`. The default official MV3 Extension ID is `lelolfnjjhaojeebbomcagliehhmninm`.

### `CONTRACT_VERSION = 2` Collector Overlay Example

Create an `extension-overlay/` directory containing your site script (`preprint.js`) and `collectors.local.js`:

```js
// extension-overlay/collectors.local.js
export default [
  {
    id: "preprint",
    hosts: ["preprints.example.org"],
    hostSuffixes: ["papers.example.org"],
    shortLinkHosts: ["ppr.example.org"],
    clipKind: "page_rich",
    label: "预印本文章",
    labelEn: "Preprint Article",
    hint: "保存预印本正文、配图与元数据。",
    hintEn: "Saves the preprint body, figures, and bibliographic metadata.",
    unsafeQueryKeys: ["session_token"],
    stripQueryKeys: ["utm_source", "ref"],
    scriptFile: "preprint.js",
    readGlobal: "SiftarkPreprint",
    readMethod: "readPaper",
    metaSelectors: {
      author: "meta[name='citation_author']",
      coverPreview: "meta[property='og:image']",
    },
    coverUpgradeHosts: ["cdn.preprints.example.org"],
    cleanTitle(title) {
      return title.replace(/\s+\|\s+Preprints$/i, "").trim();
    },
    canonicalize(url) {
      const u = new URL(url);
      if (u.hostname !== "preprints.example.org") return null;
      u.searchParams.delete("session_token");
      u.hash = "";
      return u.toString();
    },
  },
];
```

### Composable Multi-Overlay Packaging (`--extension-overlay`)

`packaging/macos/build_native.py` supports passing `--extension-overlay` **multiple times** to combine independent plugins without clobbering `collectors.local.js`:

- **Single overlay**: its `collectors.local.js` is copied directly into the packaged extension.
- **Multiple overlays**: each overlay's `collectors.local.js` is copied into the extension root as `collectors.overlay.<N>.js` (preserving sibling relative `./` ES imports) and `build_native.py` generates a static CSP-safe ESM `collectors.local.js` aggregator merging all overlays in CLI order.
- Before finalizing `.app` and the extension ZIP, `build_native.py` verifies that all required core modules (including `i18n.js`) and every static relative ES import resolve inside the packaged extension directory.

```bash
uv run --frozen python -B packaging/macos/build_native.py \
  --without-embeddings \
  --extra-package ../plugin-a/dist/plugin_a-0.2.0-py3-none-any.whl \
  --extra-package ../plugin-b/dist/plugin_b-0.2.0-py3-none-any.whl \
  --extension-overlay ../plugin-a/extension-overlay \
  --extension-overlay ../plugin-b/extension-overlay \
  --icons-overlay ../plugin-a/icons \
  --icons-overlay ../plugin-b/icons \
  --app-name MyVault \
  --bundle-id com.example.myvault.desktop \
  --host-name com.example.myvault.clipper
```

> **Packaging `--extra-package` Note (`--no-deps`)**
> `build_native.py` installs every `--extra-package` using `uv pip install --no-deps` to preserve the hash-locked base runtime. Plugin packages should depend only on the Python standard library and dependencies already shipped in Siftark's `uv.lock` (or vendor their own pure-Python helpers).

The extension's strict MV3 CSP (`script-src 'self'; connect-src 'none'`) remains unchanged.

---

## Testing Your Plugin Locally

```bash
# Install your plugin editable into Siftark's uv environment
uv pip install -e ../my-siftark-plugin

# Verify Siftark discovers your entry point, health checks, and keeps zero import cycles
uv run siftark capabilities --json
uv run siftark doctor --json
make gate

# If you provide an extension overlay, verify JS syntax with Node 22.7+
node --input-type=module --check < ../my-siftark-plugin/extension-overlay/collectors.local.js
```
