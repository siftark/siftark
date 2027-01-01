# Siftark Plugin & Overlay Developer Guide

Siftark keeps its open-source core lean, compliant, and easy to audit while supporting third-party or private extensions through **three minimal, zero-fork seams**. You can add new content platforms, browsers, search providers, or active-tab collectors while running the **exact same unmodified Rust desktop binary**.

---

## Architecture Overview

| Layer | Extension Seam | Recompile Rust? |
| --- | --- | --- |
| **1. Python Core** | `importlib.metadata.entry_points(group="siftark.plugins")` | No |
| **2. Rust GPUI Desktop** | Data-driven `Nav` payload (`sources`, `source_meta`, `features`, `clients`) + `<Bundle>/Resources/plugins/icons/<key>.svg` | No |
| **3. Browser Extension (MV3)** | `browser-extension/collectors.local.js` + `host_config.js` | No |

All three seams can be bundled together cleanly into one `.app` via `packaging/macos/build_native.py` (`--extra-package`, `--extension-overlay`, `--icons-overlay`).

---

## Seam 1: Python Entry Points (`siftark.plugins`)

Siftark discovers installed plugins lazily once at startup via `src/siftark/plugins.py` (`load_plugins()` / `get_plugins()`), reading the standard Python entry-point group **`siftark.plugins`**.

### Registering a Plugin Package

In your plugin package's `pyproject.toml`:

```toml
[project]
name = "siftark-plugin-example"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = []

[project.entry-points."siftark.plugins"]
example = "siftark_plugin_example:register_plugin"
```

### The `Plugin` Contract

Your entry point returns a frozen `siftark.plugins.Plugin` instance exposing up to nine declarative slots:

| Slot | Type | What It Extends |
| --- | --- | --- |
| `platforms` | `tuple[PlatformPlugin, ...]` | Custom platform identity, URL parsing, short-link hosts, capture handler, optional `repair_saved_html` hook for recovering missing lazy-loaded images from saved HTML, optional ASR/vision media provider, CDN image referer rules, external URL allowlist prefixes, `embed_rule` / `embed_rules` (`tuple[EmbedRule, ...]`) for inline video playback allowlists, `SourcePalette` badge colors, and icon key. |
| `browsers` | `tuple[BrowserClientSpec, ...]` | Additional Chromium-family browser profiles (`id`, `display_name`, `app_support_relpath`, `launcher_name`, `preferred`) beyond the built-in Chrome, Arc, Brave, Edge, Vivaldi, and Chromium specs. |
| `vault_provider` | `VaultProvider \| None` | Optional read-only external archive / companion vault integration (`is_configured`, optional `workbench_url_prefix`, `vault_page`, `status`, `query`, `resolve_avatar`, `register_mcp`, `register_agent_tools`, `register_cli`). |
| `search_providers` | `tuple[SearchProvider, ...]` | Custom opt-in web search API providers alongside built-in Tavily, Brave Search, and SearXNG support. |
| `mcp_register` | `Callable \| None` | Thin startup hook invoked in `siftark.mcp_server.server` to register additional MCP tools. |
| `cli_register` | `Callable \| None` | Thin startup hook invoked in `siftark.cli.app` to register additional CLI subcommands. |
| `packaged_cli_commands` | `frozenset[str]` | Additional safe top-level or `cmd:subcmd` entries merged into the double-allowlisted packaged CLI (`siftark.cli.packaged`). Forbidden privileged commands (`approve`, `approve-request`, `deep-read`, `vision-sample`, `backup`, `restore-check`, `restore-backup`, `delete`, `purge`, `init`, `policy`, `worker`, `run-stages`, `gui`, `import`, etc.) and subcommand injections onto core commands are rejected unconditionally (failing fast in `build_native.py`). |
| `bridge_commands` | `Mapping[str, Callable]` | Additional allowlisted RPC handlers mounted in `siftark.desktop.bridge` (invoked with `(workspace, **args)` from the desktop shell). |
| `pending_dirs` | `tuple[str, ...]` | Optional crash-recovery staging directory names under the vault root registered alongside core `ALL_PENDING_DIRS` so backups/recovery account for in-flight plugin writes. |

### Minimal Platform Plugin Example

```python
from __future__ import annotations

from pathlib import Path
from siftark.plugins import PlatformPlugin, Plugin, SourcePalette

ICON_DIR = Path(__file__).parent / "icons"


def parse_paper_url(url: str, expander=None):
    # Return a canonical PlatformIdentity or None if not matched.
    ...


def capture_paper(service, job_id: str, identity):
    # Use Siftark's CaptureWriter and NetworkGuard / SafeMediaSession.
    ...


def register_plugin() -> Plugin:
    return Plugin(
        name="siftark-plugin-example",
        platforms=(
            PlatformPlugin(
                id="preprint",
                label="Preprint",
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
    )
```

> **Security Rule for Plugins**: Always route external HTTP requests through `siftark.policy.network.NetworkGuard` and static image downloads through `siftark.media.safe_media.SafeMediaSession`, and never bypass Siftark's human approval queue for ASR, vision, or paid operations.

---

## Seam 2: Data-Driven Rust GPUI `Nav` Capabilities

You do **not** need to fork or recompile `desktop-native/` to surface a new platform, browser, or inline player in the macOS UI. The Rust desktop shell renders these dynamically from the `Nav` and `BrowserInbox` JSON payloads sent by `siftark.desktop.bridge`:

1. **Dynamic Source Filters, Badges & Icons (`Nav.sources` + `Nav.source_meta`)**
   - `Nav.sources` populates the sidebar and library filter pills directly from the backend.
   - `Nav.source_meta: HashMap<String, SourceMeta>` supplies light/dark badge colors (`fg_light`, `bg_light`, `fg_dark`, `bg_dark`) and `icon_key`.
   - `desktop-native/src/assets.rs` resolves `brand/<key>.svg` from built-in OSS icons (`x`, `github`, `youtube`, `image`, `web`) first, then looks up a safe single-segment filename under `<Bundle>/Resources/plugins/icons/<key>.svg` (populated by `--icons-overlay`), falling back gracefully to `brand/web.svg`.
2. **Backend-Gated Feature Flags (`Nav.features`)**
   - `vault_enabled: bool` & `vault_workbench_prefix: Option<String>`: Shows optional companion vault UI panels only when a `VaultProvider` plugin is installed and configured.
   - `external_url_prefixes: Vec<String>`: Extends the `OpenExternal` HTTPS URL allowlist beyond the OSS defaults (`https://www.youtube.com/watch?v=`, `https://github.com/`, `https://x.com/`).
   - `asr_platforms: Vec<Link>`: Dynamically renders per-platform local ASR auto-transcription toggles in Settings.
   - `embed_rules: Vec<EmbedRule>`: Extends the macOS `WKWebView` inline player allowlist beyond built-in `www.youtube-nocookie.com/embed/`.
3. **Data-Driven Browser Pairing (`BrowserInbox.clients`)**
   - Renders every registered `BrowserClientSpec` (`{ id, name }`) in `⌘5` Browser Clips automatically.

### Hardened Rust / Obj-C Validation Invariants

Even when driven by plugin metadata, the Rust/Obj-C shell independently enforces:
- **No Path Traversal on Icons**: `icon_key` must be a clean single filename segment (no `/`, `..`, or symlinks escaping `Resources/plugins/icons/`).
- **Strict HTTPS Allowlisting**: `external_url_prefixes` must use `https://`.
- **Strict Embed Player Rules**: `embed_rules` only permits exact `(host, exact_path)` pairs over `https://` on port `443` with no userinfo, `..`, or whitespace, always running inside `WKWebsiteDataStore.nonPersistentDataStore()`.

---

## Seam 3: Browser Extension Collector Overlay (`collectors.local.js`)

Siftark's MV3 browser extension (`browser-extension/`) uses plain ES modules with **zero npm/bundler build step**.

- OSS ships `browser-extension/collectors.local.js` as a single line:
  ```js
  export default [];
  ```
- `browser-extension/collectors.js` imports `collectors.local.js` and exposes four helpers consumed by `background.js`, `popup.js`, `validation.js`, `capture.js`, and `outbox.js`:
  - `matchCollector(url)` — Returns the matching custom collector for the active tab, if any.
  - `canonicalizeWithCollectors(url)` — Applies plugin URL normalization & unsafe-query stripping.
  - `extraShortLinkHosts()` — Additional short-link hostnames recognized by the extension outbox.
  - `extraUnsafeKeys()` — Additional sensitive query parameter keys stripped before queuing.
- `browser-extension/host_config.js` exports `HOST_NAME` (default `"app.siftark.clipper"`), allowing custom builds to override the Native Messaging host cleanly without editing `outbox.js`. The default official MV3 Extension ID is `lelolfnjjhaojeebbomcagliehhmninm`.

### Minimal Collector Overlay Example

Create an `extension-overlay/` directory containing your site script (`preprint.js`) and `collectors.local.js`:

```js
// extension-overlay/collectors.local.js
export default [
  {
    id: "preprint",
    label: "Save Preprint",
    hosts: ["preprints.example.org"],
    shortLinkHosts: [],
    unsafeQueryKeys: ["session_token"],
    scriptFile: "preprint.js",
    readGlobal: "SiftarkPreprint",
    readMethod: "readPaper",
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

Pass `--extension-overlay /path/to/extension-overlay` to `packaging/macos/build_native.py` alongside `--extra-package`, `--icons-overlay`, and optional `--overlay-repo <dir>` to bundle everything into a single self-contained `.app` and matching unpacked extension directory.

> **Packaging `--extra-package` Note (`--no-deps`)**
> `build_native.py` installs every `--extra-package` using `uv pip install --no-deps` to preserve the hash-locked base runtime. Plugin packages should depend only on the Python standard library and dependencies already shipped in Siftark's `uv.lock` (or vendor their own pure-Python helpers).

The extension's strict MV3 CSP (`script-src 'self'; connect-src 'none'`) remains unchanged.

---

## Testing Your Plugin Locally

```bash
# Install your plugin editable into Siftark's uv environment
uv pip install -e ../my-siftark-plugin

# Verify Siftark discovers your entry point and keeps zero import cycles
uv run siftark capabilities --json
make gate

# If you provide an extension overlay, verify JS syntax with Node 22.7+
node --input-type=module --check < ../my-siftark-plugin/extension-overlay/collectors.local.js
```
