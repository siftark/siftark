# Building & Packaging Siftark from Source

This guide covers reproducible source builds for both the cross-platform Python engine (`siftark` CLI & MCP server) and the native macOS Apple Silicon desktop application (`Siftark.app` + DMG), including embedding options and zero-fork plugin overlay builds.

---

## 1. Prerequisites

| Component | Requirement | Notes |
| --- | --- | --- |
| **OS (Desktop App)** | macOS on **Apple Silicon (`arm64`)** | Required for Metal + GPUI + `WKWebView` compilation |
| **OS (CLI & MCP)** | macOS or Linux | Full Python engine, CLI, and 19-tool MCP server (on Linux, embeddings use `$XDG_CACHE_HOME/siftark/...`; set `SIFTARK_LIBRARY_ROOT`, `SIFTARK_CONFIG_PATH`, and `SIFTARK_SECRETS_DIR` explicitly for config/secrets) |
| **Python & `uv`** | Python `3.12+` managed by [`uv`](https://docs.astral.sh/uv/) | macOS app bundling requires `uv`'s relocatable CPython (`libpython3.12.dylib`) |
| **Rust** | Stable toolchain (Edition 2024) | Locked via `desktop-native/Cargo.lock` |
| **Node.js** | `22.7+` | Used for `make clipper-check` (`node --test`) |
| **Xcode CLI Tools** | `xcode-select --install` | Provides `clang`, `codesign`, `swiftc`, `hdiutil` |

---

## 2. Running from Source (Development)

```bash
git clone https://github.com/siftark/siftark.git
cd siftark

# 1. Install locked Python environment
uv sync --frozen

# 2. Initialize a local vault (or set SIFTARK_LIBRARY_ROOT)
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

## 3. Running Quality & Offscreen Gates

Before packaging a release, run the full verification matrix:

```bash
# Python zero-cycle architecture check + ruff lint + offline pytest suite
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

## 4. Packaging `Siftark.app` (macOS Apple Silicon)

Siftark's bundler (`packaging/macos/build_native.py`) produces a self-contained `.app` bundle containing:
- The compiled Rust GPUI + Metal executable (`desktop-native/target/release/siftark-desktop`, packaged as `Contents/MacOS/Siftark`)
- The Origami Swallow icon (`Contents/Resources/AppIcon.icns`) plus `LICENSE`, `NOTICE`, and `THIRD_PARTY_NOTICES.txt`
- A relocatable `uv` CPython 3.12 runtime pre-compiled with `--checked-hash` bytecode (`Contents/Resources/runtime/`, zero `pywebview` or `PyObjC`)
- The double-allowlisted CLI entrypoint (`Contents/Resources/bin/siftark`)
- The MV3 browser extension (Extension ID `lelolfnjjhaojeebbomcagliehhmninm`) & Native Messaging host launcher (`Contents/Resources/browser/`)
- A reproducible `VERSION.json` build manifest with Git commit, build timestamp, and executable SHA-256

> **Clean Worktree Guard**: By default, `build_native.py` refuses to package a dirty git working tree and refuses to overwrite an existing output folder. Pass `--allow-dirty` only for local dev previews, and use `--out <dir>` to select a fresh output path.

### 4.1 Standard OSS Build (Default `--without-embeddings`, ~160 MiB DMG / ~285 MiB `.app`)

Wave 1 ships lightweight by default (`--without-embeddings` is the default): keyword search (SQLite FTS5) works immediately, and users can download the `Qwen3-Embedding-0.6B` ONNX model (`~1.2 GB`) on demand via Settings or `siftark embeddings download`, then run `siftark reindex` (or `siftark embeddings reindex`). Note that the base bundle currently includes `onnxruntime` (`~70 MiB`) because `fastembed` is a core dependency in `pyproject.toml`.

```bash
# Builds dist/Siftark-0.1.1/{Siftark.app,Siftark Demo.app,Siftark Clipper,VERSION.json}
# plus dist/Siftark-0.1.1-arm64.dmg, dist/siftark-browser-extension-0.1.1.zip, and SHA256SUMS.txt
make package-wave1

# Or invoke the bundler directly:
uv run --frozen python -B packaging/macos/build_native.py \
  --without-embeddings \
  --dmg \
  --extension-zip \
  --out dist/Siftark-0.1.1
```

### 4.2 Self-Contained Offline-Search Build (`--with-embeddings`, ~1.2 GB weights / ~1.5 GB `.app`)

To bundle local semantic search weights directly inside `Siftark.app/Contents/Resources/embeddings/` for fully offline machines:

```bash
# Downloads & SHA-256-verifies the 6 pinned ONNX files from Hugging Face (no HF token used)
uv run --frozen python -B packaging/macos/build_native.py \
  --with-embeddings \
  --out dist/Siftark-0.1.1-full
```

If you already have a verified local snapshot cache, reuse it offline with `--embedding-cache`:

```bash
uv run --frozen python -B packaging/macos/build_native.py \
  --embedding-cache "$FASTEMBED_CACHE_PATH" \
  --out dist/Siftark-0.1.1-full
```

#### Pinned Embedding Model Provenance

`packaging/macos/offline_model.py` pins and SHA-256-verifies every file before bundling:

- **Model**: [`Qwen/Qwen3-Embedding-0.6B`](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) (Apache-2.0)
- **ONNX Source**: [`Qdrant/Qwen3-Embedding-0.6B-onnx`](https://huggingface.co/Qdrant/Qwen3-Embedding-0.6B-onnx/tree/af95f2c416ffe9379369ad64f9113e865db6112c)
- **Pinned Revision**: `af95f2c416ffe9379369ad64f9113e865db6112c`
- **Bundled Files (6)**: `config.json`, `onnx/model.onnx`, `onnx/model.onnx_data`, `special_tokens_map.json`, `tokenizer.json`, `tokenizer_config.json`, plus `LICENSE.txt` and `NOTICE.txt`.

---

## 5. Building with Plugin Overlays (Zero-Fork Custom Builds)

You can assemble a single `.app` bundle combining the unmodified Siftark OSS core with third-party or private plugins using `build_native.py`'s overlay flags:

| Flag | Purpose |
| --- | --- |
| `--extra-package <wheel-or-dir>` | Installs an external Python wheel or package directory (exposing `siftark.plugins` entry points) into the bundled isolated Python runtime. Repeatable. |
| `--extension-overlay <dir>` | Copies overlay JS files (such as `collectors.local.js`, custom collector scripts, and optional `host_config.js`) into the packaged browser extension folder. |
| `--icons-overlay <dir>` | Copies additional single-segment `<key>.svg` platform icons into `Contents/Resources/plugins/icons/` for dynamic rendering by the unmodified Rust binary. |
| `--overlay-repo <dir>` | Optional overlay Git repository recorded as `overlay_git_commit` and `overlay_git_dirty` in `VERSION.json` (enforces clean tree unless `--allow-dirty` is set). |
| `--bundle-id <reverse-dns>` | Overrides `CFBundleIdentifier` (`app.siftark.desktop` by default; required when redistributing modified builds per [TRADEMARKS.md](../TRADEMARKS.md)). |
| `--host-name <reverse-dns>` | Overrides the Native Messaging Host identifier (`app.siftark.clipper` by default) to avoid collisions with official Siftark. |
| `--app-name <name>` | Overrides the macOS `.app` display/bundle name (`Siftark` by default; produces `<name>.app` and `<name> Demo.app`). |

Example custom overlay build:

```bash
uv run --frozen python -B packaging/macos/build_native.py \
  --without-embeddings \
  --extra-package ../my-siftark-plugin/dist/my_siftark_plugin-0.1.0-py3-none-any.whl \
  --extension-overlay ../my-siftark-plugin/extension-overlay \
  --icons-overlay ../my-siftark-plugin/icons \
  --app-name MyVault \
  --bundle-id com.example.myvault.desktop \
  --host-name com.example.myvault.clipper \
  --out dist/myvault-0.1.0
```

See **[docs/PLUGINS.md](./PLUGINS.md)** for the exact Python, Rust `Nav`, and extension contracts behind these flags.

---

## 6. Code Signing, DMG Packaging & Gatekeeper

### Ad-Hoc Signing (Wave 1 Default)

`build_native.py` signs the bundle locally with an ad-hoc signature and verifies bundle integrity:

```bash
codesign --force --sign - --timestamp=none dist/Siftark-0.1.1/Siftark.app
codesign --verify --deep --strict dist/Siftark-0.1.1/Siftark.app
```

Passing `--dmg` and `--extension-zip` (or running `make package-wave1`) automatically produces the compressed DMG, unpacked extension ZIP, and `SHA256SUMS.txt` next to those archives:

```bash
dist/Siftark-0.1.1-arm64.dmg
dist/siftark-browser-extension-0.1.1.zip
dist/SHA256SUMS.txt
```

> **End-User Gatekeeper Unlock (Ad-Hoc Signed Releases)**
> When downloaded from the internet via a browser, macOS attaches `com.apple.quarantine` to ad-hoc signed apps. Users clear it once after dragging `Siftark.app` to `/Applications`:
>
> ```bash
> xattr -dr com.apple.quarantine /Applications/Siftark.app
> ```

### Post-Build Smoke Check (Headless)

Verify the packaged runtime and CLI without opening any GUI window:

```bash
dist/Siftark-0.1.1/Siftark.app/Contents/Resources/bin/siftark --help
dist/Siftark-0.1.1/Siftark.app/Contents/Resources/bin/siftark doctor --json
dist/Siftark-0.1.1/Siftark.app/Contents/Resources/bin/siftark mcp config
dist/Siftark-0.1.1/Siftark.app/Contents/Resources/bin/siftark embeddings status
dist/Siftark-0.1.1/Siftark.app/Contents/Resources/bin/siftark version --json
dist/Siftark-0.1.1/Siftark.app/Contents/Resources/bin/siftark capabilities --json
```
