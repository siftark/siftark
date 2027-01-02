# Building & Packaging Siftark from Source

This guide covers reproducible source builds for both the cross-platform Python engine (`siftark` CLI & MCP server) and the native macOS Apple Silicon desktop application (`Siftark.app` + DMG), including Linux XDG defaults, bilingual UI configuration, embedding options, zero-fork plugin overlay builds, Developer ID signing/notarization, and the Homebrew Cask template.

---

## 1. Prerequisites

| Component | Requirement | Notes |
| --- | --- | --- |
| **OS (Desktop App)** | macOS `14.0+` (Sonoma) on **Apple Silicon (`arm64`)** | Required for Metal + GPUI + `WKWebView` compilation |
| **OS (CLI & MCP)** | macOS or Linux | Full Python engine, CLI, and 21-tool MCP server (Linux follows XDG Base Directory Specification automatically) |
| **Python & `uv`** | Python `3.12+` managed by [`uv`](https://docs.astral.sh/uv/) | macOS app bundling requires `uv`'s relocatable CPython (`libpython3.12.dylib`) |
| **Rust** | Stable toolchain (Edition 2024) | Locked via `desktop-native/Cargo.lock` |
| **Node.js** | `22.7+` | Used for `make clipper-check` (`node --test`) |
| **Xcode CLI Tools** | `xcode-select --install` | Provides `clang`, `codesign`, `swiftc`, `hdiutil`, `xcrun` |

---

## 2. Default Paths (macOS & Linux XDG) & Bilingual UI

### 2.1 OS-Aware Default Paths (`src/siftark/paths.py`)

Siftark resolves paths dynamically at runtime without requiring manual environment variables on either platform:

| Purpose | macOS (`darwin`) Default | Linux / Non-macOS POSIX (XDG) Default | Env Override |
| --- | --- | --- | --- |
| **Config (`config.json`)** | `~/Library/Application Support/Siftark/config.json` | `${XDG_CONFIG_HOME:-~/.config}/siftark/config.json` | `SIFTARK_CONFIG_PATH` |
| **Secrets Directory** | `~/Library/Application Support/Siftark/secrets` | `${XDG_CONFIG_HOME:-~/.config}/siftark/secrets` | `SIFTARK_SECRETS_DIR` |
| **Library (Vault) Root** | `~/Documents/Siftark Library` | `${XDG_DATA_HOME:-~/.local/share}/siftark/library` | `SIFTARK_LIBRARY_ROOT` |
| **Backups Root** | `~/Documents/Siftark Backups` | `${XDG_DATA_HOME:-~/.local/share}/siftark/backups` | `SIFTARK_BACKUP_ROOT` |
| **Sample Vault** | `~/Library/Application Support/Siftark/Sample Library` | `${XDG_DATA_HOME:-~/.local/share}/siftark/sample` | — |
| **Offline Embeddings Cache** | `~/Library/Application Support/Siftark/models/qwen3-embedding-0.6b` | `${XDG_CACHE_HOME:-~/.cache}/siftark/models/qwen3-embedding-0.6b` | `FASTEMBED_CACHE_PATH` |

Empty or relative XDG environment values are ignored per the XDG Base Directory Specification, falling back to `~/.config`, `~/.local/share`, and `~/.cache`.

### 2.2 Bilingual ZH / EN Interface (`SIFTARK_UI_LANGUAGE`)

Siftark supports live bilingual switching between **Simplified Chinese (`zh-CN`, default)** and **English (`en-US`)** across the native macOS desktop app, Python desktop bridge, and MV3 browser extension:

- **Resolution precedence (Desktop & Backend)**: `SIFTARK_UI_LANGUAGE` environment variable > `config.json["ui_language"]` > default `zh-CN`.
- **Locale normalization**: Common locale tags (`en`, `en_US.UTF-8`, `en-GB`, `zh`, `zh-Hans`, `zh_CN`) normalize cleanly to `"en-US"` or `"zh-CN"`.
- **Live switching**: Switch in Siftark Desktop Settings (persisted atomically to `config.json["ui_language"]`, including in Sample mode) or directly in the browser extension popup (`ui_language` in extension storage).

```bash
# Launch desktop or CLI in English without mutating config.json
SIFTARK_UI_LANGUAGE=en-US uv run siftark native --sample
```

---

## 3. Running from Source (Development)

```bash
git clone https://github.com/siftark/siftark.git
cd siftark

# 1. Install locked Python environment
uv sync --frozen

# 2. Initialize a local vault (or rely on OS default / set SIFTARK_LIBRARY_ROOT)
export SIFTARK_LIBRARY_ROOT="$HOME/siftark-dev-vault"
uv run siftark init

# 3. Run the CLI, diagnostics, or MCP server
uv run siftark doctor --json
uv run siftark embeddings status
uv run siftark mcp config
uv run siftark mcp serve
```

To build and launch the native macOS desktop window from source:

```bash
make native                       # builds desktop-native/target/release/siftark-desktop
uv run siftark native --sample    # launch against an isolated Sample Vault
uv run siftark native             # launch against your configured vault
```

---

## 4. Running Quality & Offscreen Gates

Before packaging a release, run the full verification matrix:

```bash
# Python zero-cycle architecture check + ruff lint + OSS hygiene + offline pytest suite
make gate

# Rust fmt + clippy (-D warnings) + cargo test (default & ui-test features)
make native-check

# Browser extension syntax & Node unit tests (no browser launch)
make clipper-check

# Headless GPUI + Metal offscreen regression (zero GUI windows opened)
make native-offscreen
```

For an air-gapped Linux verification of the committed `HEAD` inside Docker (requires BuildKit):

```bash
make gate-offline
```

---

## 5. Packaging `Siftark.app` (macOS Apple Silicon)

Siftark's bundler (`packaging/macos/build_native.py`) produces a self-contained `.app` bundle containing:
- The compiled Rust GPUI + Metal executable (`desktop-native/target/release/siftark-desktop`, packaged as `Contents/MacOS/Siftark`)
- The Origami Swallow icon (`Contents/Resources/AppIcon.icns`) plus `LICENSE`, `NOTICE`, and `THIRD_PARTY_NOTICES.txt`
- A relocatable `uv` CPython 3.12 runtime pre-compiled with `--checked-hash` bytecode (`Contents/Resources/runtime/`, zero `pywebview` or `PyObjC`)
- The double-allowlisted CLI entrypoint (`Contents/Resources/bin/siftark`)
- The MV3 browser extension (including `i18n.js` and all static ES modules; Extension ID `lelolfnjjhaojeebbomcagliehhmninm`) & Native Messaging host launcher (`Contents/Resources/browser/`)
- A reproducible `VERSION.json` build manifest with Git commit/branch, optional overlay commit/branch/dirty metadata, signing mode, build timestamp, and executable SHA-256

> **Clean Worktree Guard**: By default, `build_native.py` refuses to package a dirty git working tree and refuses to overwrite an existing output folder. Pass `--allow-dirty` only for local dev previews, and use `--out <dir>` to select a fresh output path.

### 5.1 Standard OSS Build (Default `--without-embeddings`, ~160 MiB DMG / ~285 MiB `.app`)

Releases ship lightweight by default (`--without-embeddings` is the default): keyword search (SQLite FTS5) works immediately, and users can download the `Qwen3-Embedding-0.6B` ONNX model (`~1.2 GB`) on demand via Settings or `siftark embeddings download`, then run `siftark reindex` (or `siftark embeddings reindex`). Note that the base bundle includes `onnxruntime` (`~70 MiB`) because `fastembed` is a core dependency in `pyproject.toml`.

```bash
# Builds dist/Siftark-<version>/{Siftark.app,Siftark Demo.app,Siftark Clipper,VERSION.json}
# plus dist/Siftark-<version>-arm64.dmg, dist/siftark-browser-extension-<version>.zip, and SHA256SUMS.txt
make package-release

# Or invoke the bundler directly:
uv run --frozen python -B packaging/macos/build_native.py \
  --without-embeddings \
  --dmg \
  --extension-zip \
  --out dist/Siftark-<version>
```

*(The legacy target `make package-wave1` remains as a compatibility alias for `make package-release`.)*

### 5.2 Self-Contained Offline-Search Build (`--with-embeddings`, ~1.2 GB weights / ~1.5 GB `.app`)

To bundle local semantic search weights directly inside `Siftark.app/Contents/Resources/embeddings/` for fully offline machines:

```bash
# Downloads & SHA-256-verifies the 6 pinned ONNX files from Hugging Face (no HF token used)
uv run --frozen python -B packaging/macos/build_native.py \
  --with-embeddings \
  --out dist/Siftark-<version>-full
```

If you already have a verified local snapshot cache, reuse it offline with `--embedding-cache`:

```bash
uv run --frozen python -B packaging/macos/build_native.py \
  --embedding-cache "$FASTEMBED_CACHE_PATH" \
  --out dist/Siftark-<version>-full
```

#### Pinned Embedding Model Provenance

`packaging/macos/offline_model.py` pins and SHA-256-verifies every file before bundling:

- **Model**: [`Qwen/Qwen3-Embedding-0.6B`](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) (Apache-2.0)
- **ONNX Source**: [`Qdrant/Qwen3-Embedding-0.6B-onnx`](https://huggingface.co/Qdrant/Qwen3-Embedding-0.6B-onnx/tree/af95f2c416ffe9379369ad64f9113e865db6112c)
- **Pinned Revision**: `af95f2c416ffe9379369ad64f9113e865db6112c`
- **Bundled Files (6)**: `config.json`, `onnx/model.onnx`, `onnx/model.onnx_data`, `special_tokens_map.json`, `tokenizer.json`, `tokenizer_config.json`, plus `LICENSE.txt` and `NOTICE.txt`.

---

## 6. Building with Plugin Overlays (Zero-Fork Custom Builds)

You can assemble a single `.app` bundle combining the unmodified Siftark OSS core with one or more third-party/private plugins using `build_native.py`'s overlay flags:

| Flag | Purpose |
| --- | --- |
| `--extra-package <wheel-or-dir>` | Installs an external Python wheel or package directory (exposing `siftark.plugins` entry points) into the bundled isolated Python runtime. Repeatable. |
| `--extension-overlay <dir>` | Copies overlay JS files (such as `collectors.local.js`, custom collector scripts, and optional `host_config.js`) into the packaged browser extension folder. Repeatable — when multiple overlays provide `collectors.local.js`, each is preserved as `collectors.overlay.<N>.js` and composed via an auto-generated ESM `collectors.local.js` aggregator. |
| `--icons-overlay <dir>` | Copies additional single-segment `<key>.svg` platform icons into `Contents/Resources/plugins/icons/` for dynamic rendering by the unmodified Rust binary. Repeatable. |
| `--overlay-repo <dir>` | Optional overlay Git repository recorded as `overlay_git_commit`, `overlay_git_branch`, and `overlay_git_dirty` in `VERSION.json` (enforces clean tree unless `--allow-dirty` is set). |
| `--sign-identity <identity>` | Optional macOS Developer ID signing identity (enables Hardened Runtime `--options runtime --timestamp` across bundled Mach-O binaries, `.app`, and `.dmg`; defaults to local ad-hoc signing `-`). |
| `--entitlements <plist>` | Optional entitlements `.plist` passed to `codesign` when `--sign-identity` is set. |
| `--bundle-id <reverse-dns>` | Overrides `CFBundleIdentifier` (`app.siftark.desktop` by default; required when redistributing modified builds per [TRADEMARKS.md](../TRADEMARKS.md)). |
| `--host-name <reverse-dns>` | Overrides the Native Messaging Host identifier (`app.siftark.clipper` by default) to avoid collisions with official Siftark. |
| `--app-name <name>` | Overrides the macOS `.app` display/bundle name (`Siftark` by default; produces `<name>.app` and `<name> Demo.app`). |

Example custom overlay build:

```bash
uv run --frozen python -B packaging/macos/build_native.py \
  --without-embeddings \
  --extra-package ../my-siftark-plugin/dist/my_siftark_plugin-0.2.0-py3-none-any.whl \
  --extension-overlay ../my-siftark-plugin/extension-overlay \
  --icons-overlay ../my-siftark-plugin/icons \
  --overlay-repo ../my-siftark-plugin \
  --app-name MyVault \
  --bundle-id com.example.myvault.desktop \
  --host-name com.example.myvault.clipper \
  --out dist/myvault-0.2.0
```

See **[docs/PLUGINS.md](./PLUGINS.md)** for the exact Plugin API v2, Rust `Nav`, and `CONTRACT_VERSION = 2` extension contracts behind these flags.

---

## 7. Code Signing, Notarization, DMG Packaging & Homebrew Cask

### 7.1 Ad-Hoc Signing (Local Default)

When `--sign-identity` is omitted (or set to `"-"`), `build_native.py` signs the bundle locally with an ad-hoc signature and verifies bundle integrity:

```bash
codesign --force --sign - --timestamp=none dist/Siftark-<version>/Siftark.app
codesign --verify --deep --strict dist/Siftark-<version>/Siftark.app
```

Passing `--dmg` and `--extension-zip` (or running `make package-release`) produces the compressed DMG, unpacked extension ZIP, and `SHA256SUMS.txt` next to those archives:

```bash
dist/Siftark-<version>-arm64.dmg
dist/siftark-browser-extension-<version>.zip
dist/SHA256SUMS.txt
```

> **End-User Gatekeeper Unlock (Ad-Hoc Signed Releases)**
> When downloaded from the internet via a browser, macOS attaches `com.apple.quarantine` to ad-hoc signed apps. Users clear it once after dragging `Siftark.app` to `/Applications`:
>
> ```bash
> xattr -dr com.apple.quarantine /Applications/Siftark.app
> ```

### 7.2 Optional Apple Developer ID Signing & Notarization

To sign locally with a Developer ID Application certificate (Hardened Runtime + secure timestamp, inside-out across bundled Mach-O libraries, embedded CPython, `.app`, and `.dmg`):

```bash
uv run --frozen python -B packaging/macos/build_native.py \
  --without-embeddings \
  --dmg \
  --extension-zip \
  --sign-identity "Developer ID Application: Your Org (TEAMID)"

# Submit DMG to Apple notarization, staple ticket, and assess with Gatekeeper:
xcrun notarytool submit dist/Siftark-<version>-arm64.dmg \
  --key /path/to/AuthKey.p8 --key-id "$KEY_ID" --issuer "$ISSUER_ID" --wait
xcrun stapler staple dist/Siftark-<version>-arm64.dmg
xcrun stapler staple dist/Siftark-<version>/Siftark.app
spctl --assess --type open --context context:primary-signature -vv dist/Siftark-<version>-arm64.dmg
spctl --assess --type execute -vv dist/Siftark-<version>/Siftark.app
```

> **Checksum Reminder After Stapling**: `xcrun stapler staple` appends the notarization ticket to the `.dmg`, changing its SHA-256 digest. Recompute `dist/SHA256SUMS.txt` after stapling (`.github/workflows/release.yml` handles this automatically).

In **GitHub Actions** (`.github/workflows/release.yml`), Developer ID signing and notarization activate automatically whenever the optional repository secrets are configured — otherwise the workflow falls back cleanly to ad-hoc signing:
- Signing: `APPLE_CERTIFICATE_P12_BASE64`, `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGN_IDENTITY`
- Notarization (App Store Connect API Key, preferred): `APPLE_NOTARY_KEY_BASE64`, `APPLE_NOTARY_KEY_ID`, `APPLE_NOTARY_ISSUER_ID`
- Notarization (Apple ID fallback): `APPLE_ID`, `APPLE_TEAM_ID`, `APPLE_APP_SPECIFIC_PASSWORD`

### 7.3 Homebrew Cask Template (`siftark/homebrew-tap`)

A ready-to-publish Homebrew Cask template lives at [`packaging/homebrew/siftark.rb.template`](../packaging/homebrew/siftark.rb.template):
- Targets macOS Sonoma (`>= :sonoma`) on Apple Silicon (`arch: :arm64`).
- Installs `Siftark.app` and exposes the packaged CLI binary (`#{appdir}/Siftark.app/Contents/Resources/bin/siftark`).
- `zap trash:` cleans only app caches, preferences, saved state, and rebuildable model/sample directories — **strictly excluding** user vaults (`~/Documents/Siftark Library`, `~/Documents/Siftark Backups`) and user config/secrets.

To publish a release to `siftark/homebrew-tap` (`Casks/siftark.rb`), substitute `__VERSION__` and `__SHA256__` from the finalized `dist/SHA256SUMS.txt`.

### 7.4 Post-Build Smoke Check (Headless)

Verify the packaged runtime and CLI without opening any GUI window:

```bash
dist/Siftark-<version>/Siftark.app/Contents/Resources/bin/siftark --help
dist/Siftark-<version>/Siftark.app/Contents/Resources/bin/siftark version --json
dist/Siftark-<version>/Siftark.app/Contents/Resources/bin/siftark capabilities --json
dist/Siftark-<version>/Siftark.app/Contents/Resources/bin/siftark embeddings status
dist/Siftark-<version>/Siftark.app/Contents/Resources/bin/siftark doctor --json
dist/Siftark-<version>/Siftark.app/Contents/Resources/bin/siftark mcp config
```
