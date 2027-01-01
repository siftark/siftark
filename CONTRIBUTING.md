# Contributing to Siftark (纸燕)

Thank you for your interest in contributing to **Siftark**. This guide covers local prerequisites, verification gates, architectural invariants, and how to decide between a core PR and a plugin.

---

## 1. Prerequisites

| Tool | Required For | Version / Notes |
| --- | --- | --- |
| **Python + [`uv`](https://docs.astral.sh/uv/)** | Core engine, CLI, MCP server, tests | Python `3.12+` (managed via `uv sync`) |
| **Rust toolchain (`rustup`)** | Native macOS desktop (`desktop-native/`) | Stable Rust supporting Edition 2024 |
| **Node.js** | Browser extension syntax & unit tests | Node.js `22.7+` (built-in `node --test`) |
| **macOS (Apple Silicon)** | Desktop app build & headless Metal QA | CLI, MCP, and Python `make gate` also run on Linux |
| **Docker (optional)** | Air-gapped container gate (`make gate-offline`) | Requires BuildKit |
| **`yt-dlp` & `ffmpeg` (optional)** | Local media/YouTube live tests & local ASR | Not required for offline unit tests |

---

## 2. Repository Layout

```text
siftark/
├── src/siftark/          # Python core engine, adapters, search, AI agent, CLI, MCP server
├── desktop-native/       # Rust + GPUI + Metal macOS desktop application
├── browser-extension/    # Manifest V3 browser clipper (Chrome/Arc/Brave/Edge/Vivaldi/Chromium)
├── packaging/macos/      # Reproducible macOS .app / DMG bundler & pinned embedding verifier
├── scripts/              # Architecture checker, offscreen QA harness, verification helpers
├── tests/                # Offline Python pytest suite + Node.js browser clipper tests
└── docs/                 # MCP, build, plugin, and architecture documentation
```

---

## 3. Local Development & Verification Gates

Install Python dependencies first:

```bash
make install   # runs `uv sync`
```

Before opening a pull request, run the relevant gates locally:

```bash
# 1. Python architecture boundary check + ruff lint + offline pytest suite
make gate

# 2. Rust formatting, clippy (-D warnings), and unit + ui-test suites (macOS)
make native-check

# 3. Browser extension ESM syntax check + Node.js unit tests (zero browser launch)
make clipper-check
```

Additional useful targets:

```bash
make format            # Auto-format Python code with ruff
make native            # Release build of desktop-native (Rust + GPUI)
make native-offscreen  # Headless Metal/GPUI regression against a temp vault (never opens a GUI window)
make gate-offline      # Air-gapped Docker run of `make gate` on committed HEAD
make test-live         # Manual live-network tests (never run automatically in offline CI)
```

> **Background / Headless Testing Discipline**
> Never substitute GUI window launches or desktop screenshots for headless regression checks. `make native-offscreen` builds with `--no-default-features --features ui-test` and runs `TestPlatform` + `MetalHeadlessRenderer` in an isolated temp vault without popping up any window.

---

## 4. Architecture Rules (Mechanically Enforced)

`make architecture` (backed by `scripts/architecture.py --check`) runs inside `make gate` and enforces the following invariants statically across all runtime imports (including function-local lazy imports):

1. **Zero Runtime Import Cycles**: The Python module graph under `src/siftark/` must contain **0 strongly connected components** of size > 1.
2. **Strict Core vs. Entrypoint Direction**: Core packages (`adapters`, `agent`, `application`, `asr`, `catalog`, `contracts`, `export`, `identity`, `jobs`, `media`, `objects`, `policy`, `qa`, `search`, `service`, `summarize`, `usage`, `vision`) must **never** import application entry points (`cli`, `desktop`, `mcp_server`).
3. **No Cross-Platform Adapter Coupling**: One platform adapter must never import another platform's `pipeline` module. Shared helpers belong outside platform pipelines (for example, `adapters/video_completeness.py` or `adapters/local_video.py`).
4. **Presentation-Only Desktop Shell**: `desktop-native/` must never open SQLite directly, perform arbitrary network fetches, or receive plaintext API credentials. All backend operations cross the explicit allowlisted stdio bridge (`desktop/bridge.py` ↔ `desktop-native/src/protocol.rs`).
5. **Security Invariants**: Never weaken `NetworkGuard` / `SafeMediaSession` anti-SSRF checks, bypass the human approval queue for ASR/VLM/privileged jobs, or introduce personal paths/fixtures into tests.

---

## 5. Core PR vs. Plugin Extension

Siftark's open-source core intentionally maintains a **minimalist, compliant scope** (Generic Web, GitHub, RSS/OPML, X oEmbed + active-tab clipper, YouTube public subtitles + `youtube-nocookie.com` embed, and local file import).

- **Contribute to Core** when fixing bugs, hardening security/redaction/translation, improving GPUI desktop UX or English i18n, strengthening MCP/CLI ergonomics, or improving the plugin seams themselves.
- **Build a Plugin** when adding site-specific extractors, regional/proprietary platform adapters, custom browsers, or specialized external archive integrations. Siftark exposes three zero-fork extension seams (`siftark.plugins`, data-driven Rust `Nav` capabilities, and `browser-extension/collectors.local.js`) — see **[docs/PLUGINS.md](./docs/PLUGINS.md)**.
- **Out of Scope for Core**: Cookie harvesters, credential-based private API scrapers, DRM circumvention, and anti-bot bypass tools will not be accepted into the core repository.

---

## 6. Pull Request Checklist

- [ ] Target a focused problem; avoid unrelated refactors or unrequested features.
- [ ] Add or update automated tests for core business logic, state transitions, security guards, and bug fixes.
- [ ] Run `make gate` (and `make native-check` / `make clipper-check` when touching Rust or browser extension files).
- [ ] Ensure tests and fixtures contain **zero personal paths, real API keys, private tokens, or third-party copyrighted dumps**.
- [ ] Confirm your contribution is your own work and can be licensed under the **[Apache License 2.0](./LICENSE)** (inbound = outbound).
