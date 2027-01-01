<p align="center">
  <img src="./docs/assets/readme-banner.png" alt="Siftark · 纸燕 — Local-First Native AI Knowledge Vault & MCP Memory" width="100%" />
</p>

<p align="center">
  <strong>English</strong> · <a href="./README_zh.md">简体中文</a>
</p>

<p align="center">
  <a href="./LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" /></a>
  <img alt="Desktop: macOS Apple Silicon" src="https://img.shields.io/badge/Desktop-macOS_Apple_Silicon-1A1816.svg" />
  <img alt="CLI & MCP: macOS / Linux" src="https://img.shields.io/badge/CLI_%26_MCP-macOS_%7C_Linux-27795C.svg" />
  <img alt="Release: v0.1.0" src="https://img.shields.io/badge/Release-v0.1.0-C93B2B.svg" />
</p>

# Siftark (纸燕)

**Siftark** is a local-first native AI knowledge vault and [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) memory built with **Rust (GPUI + Metal)** and **Python**.

Save web articles, GitHub repositories, RSS/OPML feeds, X posts, YouTube transcripts, and local files into an immutable, SHA-256-verified archive on your own disk. Search with hybrid FTS5 + local embeddings, read with citation-verified AI companion Q&A and technical EN→ZH translation, and connect your vault directly to **Claude Desktop**, **Claude Code**, **Cursor**, and **Codex** behind a non-bypassable human approval gate.

---

## Why Siftark?

Most open-source web clippers and bookmark vaults (such as self-hosted Docker stacks) trade local immediacy for server administration, or bolt generic LLM tagging onto scraped HTML. Siftark makes a different set of engineering trade-offs:

| Dimension | Typical Self-Hosted Docker Clippers | Siftark (`v0.1.0`) |
| --- | --- | --- |
| **Runtime & Footprint** | Docker Compose + database + reverse proxy + browser tab | Native macOS Metal desktop app (`~160 MiB` DMG / `~285 MiB` unpacked `.app`, incl. `~70 MiB` `onnxruntime`) + single SQLite catalog + plain files on disk |
| **Archive Integrity** | Mutable rows overwritten on re-fetch | Immutable, append-only versioned captures (`objects/` + SHA-256 manifests + SQLite Schema v9) |
| **AI & Hallucination Control** | Free-form summaries & auto-tags | Grounded Q&A & summaries validated by Pydantic AI `OutputGuardrail`, side-by-side conflict preservation, and verified EN→ZH technical translation |
| **Agent / MCP Safety** | Read-all exports or unguarded tool execution | 19 bounded MCP tools (≤200-char snippets, paginated reading) + **human-in-the-loop approval cards** — agents can request ASR/VLM jobs, never self-approve |
| **Security Posture** | General HTTP fetchers | Pinned-IP anti-SSRF media pipeline, two-stage credential/URL redaction, macOS Seatbelt command sandbox, zero-cookie MV3 DOM clipper |

> **Honest Wave 1 Trade-offs**
> - **Desktop UI**: Currently **macOS (Apple Silicon)** only, with a **Simplified Chinese** desktop interface. Full English desktop UI localization, Apple Developer ID notarization, Homebrew Cask, and Chrome Web Store publishing are scheduled for **Wave 2**.
> - **CLI & MCP**: The `siftark` Python engine, CLI, and 19-tool MCP server run on **macOS & Linux**. On Linux, embeddings use `$XDG_CACHE_HOME/siftark/...` (or `~/.cache/siftark/...`); set `SIFTARK_LIBRARY_ROOT`, `SIFTARK_CONFIG_PATH`, and `SIFTARK_SECRETS_DIR` explicitly until full XDG config/secrets defaults land.
> - **Sync & Mobile**: Local-first by design — no cloud account, telemetry, or mobile companion app in `v0.1.0`.

---

## Core Capabilities (Minimalist Compliant Core)

- **Clean Content Ingestion**
  - **Generic Web**: Clean readability extraction, lazy-loaded image recovery, and static PNG rasterization for `<canvas>` and `<svg>` charts via the browser extension.
  - **GitHub Repositories**: Anonymous metadata & README repository profile cards with relative-link rewriting and HTML sanitization (never clones or downloads ZIPs).
  - **RSS / Atom & OPML Inbox**: Local OPML subscription list, bounded public feed polling (`NetworkGuard`-protected), deduplication, and batch triage (`⌘4`).
  - **X (Twitter)**: Public oEmbed capture plus user-initiated active-tab browser clipping (`v2` rich post capture with expanded text, quotes, static images, author replies, and strictly isolated comments).
  - **YouTube**: Zero-cookie public single-video subtitles, Pinned-IP static covers, exact `?t=` timestamp jumping, and ephemeral macOS `WKWebView` inline playback via `youtube-nocookie.com` (zero local video caching).
  - **Local Files & Media**: Import local HTML, Markdown, images, audio, and video files with SHA-256 verification and explicit retention controls.
- **Native 3-Pane Metal Workspace (`desktop-native/`)**
  - Fast GPU-rendered light & dark themes built on `gpui` and `gpui-component`.
  - Five focused desks: **Library (`⌘1`)**, **Today (`⌘2`)**, **Passage Notebook (`⌘3`)**, **Feed Inbox (`⌘4`)**, and **Browser Clips (`⌘5`)**.
  - Companion Q&A sidebar locked to the active document or topic, passage highlights & side-by-side comparison, version history, and redacted Markdown/JSON export.
- **Search, Grounded AI & Technical Translation**
  - **Hybrid Search**: Instant SQLite FTS5 trigram + metadata keyword search out of the box, plus on-demand local semantic search using **`Qwen3-Embedding-0.6B`** (`fastembed` + `sqlite-vec`, 1024-dim).
  - **Local & Cloud LLMs**: Works with local OpenAI-compatible servers (**Ollama**, **LM Studio**, **oMLX**) and cloud BYOK (**OpenAI**, **DeepSeek**, **Anthropic**, or custom endpoints), with per-model context windows, reasoning effort controls, and a local token/cost ledger.
  - **Optional Web Search API**: Opt-in **Tavily**, **Brave Search**, or self-hosted **SearXNG** augmentation (clearly labeled separately from local vault citations; zero HTML search scraping).
  - **Verified EN→ZH Technical Translation**: Preserves CommonMark code fences, inline code, URLs, numbers, and technical units (`10x+`, `2m31s`, `390px`, `v2.1.210`), with adaptive batching and original/translation switching.
- **Human-in-the-Loop Action Queue**
  - Local speech transcription (`AsrWorker`, concurrency = 1) and visual frame sampling are **off by default** (`permissions_default.asr = false`).
  - Any request from MCP, CLI automation, or chat creates a version-bound confirmation card in the desktop app (`action_requests` / `action_grants` / `action_events`) that only the human user can approve or reject.
- **Multi-Browser MV3 Clipper**
  - Supports **Chrome**, **Arc**, **Brave**, **Edge**, **Vivaldi**, and **Chromium**.
  - Zero-cookie active-tab DOM clipping, durable offline queue (`TRUSTED_CONTEXTS` storage), and strict single-packet Native Messaging (`app.siftark.clipper`, no listening HTTP port).

---

## 5-Minute Quickstart

### 1. Install the macOS Desktop App (Apple Silicon)

Download the latest `Siftark-0.1.0-arm64.dmg` (`~160 MiB` compressed; `~285 MiB` unpacked `.app`) from [GitHub Releases](https://github.com/siftark/siftark/releases) and drag **Siftark.app** into `/Applications`. Verify integrity against the accompanying `SHA256SUMS.txt`.

> **macOS Gatekeeper Note (Wave 1 Ad-Hoc Signing)**
> Wave 1 builds are free, ad-hoc signed locally rather than notarized with a paid Apple Developer ID certificate. macOS will quarantine newly downloaded ad-hoc apps until you clear the quarantine attribute once:
>
> ```bash
> xattr -dr com.apple.quarantine /Applications/Siftark.app
> ```
>
> Apple Developer ID notarization and a Homebrew Cask are planned for Wave 2. Prefer not to run a prebuilt binary? See [docs/BUILD.md](./docs/BUILD.md) to build reproducibly from source.

### 2. Explore the Built-in Sample Vault (60 Seconds, Zero API Keys)

Launch **Siftark** and open the built-in **Sample Vault** on the welcome screen (or choose your own vault folder; preferences are stored in `~/Library/Application Support/Siftark/config.json`).

Without entering any API key or downloading embeddings, you can immediately try the 3-pane Metal desk, Today picks (`⌘2`), Passage Notebook (`⌘3`), OPML Feed Inbox (`⌘4`), instant keyword search (`⌘K`), and version inspection.

### 3. Connect a Local Model (Ollama / LM Studio / oMLX) or Cloud BYOK

Open **Settings → AI & Usage** inside Siftark:

- **Local (zero cloud cost)**: Select **Ollama** (`http://127.0.0.1:11434/v1`), **LM Studio** (`http://127.0.0.1:1234/v1`), or **oMLX** and pick your local model ID.
- **Cloud BYOK**: Add your own **OpenAI**, **DeepSeek**, **Anthropic**, or OpenAI-compatible API key, configure per-model context/thinking options, and optionally set per-million-token prices to track estimated local spend.
- **Optional Semantic Search**: When you want vector search in addition to FTS5, trigger the on-demand download of `Qwen3-Embedding-0.6B` (`~1.2 GB` ONNX weights, pinned & SHA-256-verified) in Settings or run `siftark embeddings download` (check cache state with `siftark embeddings status`, then run `siftark reindex` or `siftark embeddings reindex`).

### 4. Pair the Browser Extension (3 Steps)

Download `siftark-browser-extension-0.1.0.zip` from the Release page and unzip it into a permanent folder (for example, `~/Library/Application Support/Siftark/extension`). The extension embeds a pinned public key for deterministic Extension ID `lelolfnjjhaojeebbomcagliehhmninm`.

1. Open Siftark, press **`⌘5` (Browser Clips)**, choose your browser (**Chrome**, **Arc**, **Brave**, **Edge**, **Vivaldi**, or **Chromium**), and click **Register Native Host** (`app.siftark.clipper`).
2. Open your browser's extensions page (`chrome://extensions`, `arc://extensions`, `brave://extensions`, or `edge://extensions`), enable **Developer mode**, and click **Load unpacked** pointing to the unzipped folder (confirm ID `lelolfnjjhaojeebbomcagliehhmninm`).
3. Click the **Siftark** toolbar icon to verify the green **Connected** badge and clip your first article or X post.

### 5. Connect Claude, Cursor, or Codex via MCP

Generate ready-to-paste configs for your installed vault with `siftark mcp config` (or open **Settings → AI & Usage → Connect AI Assistant (MCP)** inside Siftark). Example for **Claude Desktop** (`~/Library/Application Support/Claude/claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "siftark": {
      "command": "/Applications/Siftark.app/Contents/Resources/bin/siftark",
      "args": ["mcp", "serve"]
    }
  }
}
```

See **[docs/MCP.md](./docs/MCP.md)** for ready-to-copy snippets for **Claude Code**, **Cursor**, and **Codex**, all **19 MCP tools**, and an approval-card walkthrough.

### Headless CLI & MCP Install (macOS & Linux)

If you only want the Python engine, CLI, and MCP server on macOS or Linux:

```bash
git clone https://github.com/siftark/siftark.git
cd siftark
uv sync --frozen

export SIFTARK_LIBRARY_ROOT="$HOME/siftark-vault"
uv run siftark init
uv run siftark doctor
uv run siftark capture "https://example.com/article"
uv run siftark search "sqlite"
uv run siftark ask "What are the key trade-offs?"
uv run siftark mcp config
uv run siftark mcp serve
```

---

## Keyboard Shortcuts (macOS Desktop)

| Shortcut | Action | Shortcut | Action |
| --- | --- | --- | --- |
| `⌘1` | Library | `⌘K` / `⌘F` | Search clips |
| `⌘2` | Today reading desk | `⌘⇧K` | Chat history |
| `⌘3` | Passage Notebook | `⌘N` | Add single clip |
| `⌘4` | RSS / OPML Feed Inbox | `⌘⇧B` | Batch add URLs |
| `⌘5` | Browser Clips & pairing | `⌘⇧N` | New chat |
| `⌘B` | Toggle sidebar | `⌘[` / `⌘]` | Back / Forward |
| `⌘R` | Refresh view | `Esc` | Close modal / panel |

---

## Architecture & Security

```mermaid
flowchart LR
    Ext["MV3 Browser Extension\n(Chrome / Arc / Brave / Edge / Vivaldi)"] -->|Single-packet stdio\napp.siftark.clipper| Host["Native Messaging Host\n(no listening port)"]
    UI["Siftark Desktop\nRust + GPUI + Metal"] -->|Private stdio JSON RPC\n(no DB or secrets in UI)| Bridge["Python Bridge & App Layer"]
    MCP["Claude / Cursor / Codex\n(MCP stdio · 19 tools)"] --> Core
    CLI["siftark CLI"] --> Core
    Host --> Core
    Bridge --> Core["Siftark Core (src/siftark/)\nZero-cycle Python Engine"]
    Core --> Vault["Immutable Archive\nobjects/ (SHA-256) + catalog.sqlite (v9)"]
    Core --> AI["Pydantic AI + OutputGuardrail\nLocal (Ollama/LM Studio/oMLX) or BYOK"]
    Core --> Search["Hybrid Search\nFTS5 + Qwen3-Embedding-0.6B"]
```

Security is treated as an architectural boundary rather than an afterthought:

- **Pinned-IP Anti-SSRF Media Pipeline**: Resolves and pins public IPs before TCP connect (blocking loopback, RFC 1918, cloud metadata `169.254.169.254`, CGNAT, and `inet_aton` literal bypasses), re-validates every redirect hop, strips auth/cookie headers, disables compressed-bomb responses (`Accept-Encoding: identity`), and fully pixel-decodes every image with Pillow.
- **Two-Stage Credential & URL Redaction**: Strips URL userinfo/queries/fragments and redacts plaintext or percent-encoded tokens, headers, JWTs, API keys, and local paths across chat, bridge, CLI, MCP, and exports — followed by a post-serialization leak assertion.
- **Non-Bypassable Human Approval Gate**: External agents and packaged CLI subcommands can propose ASR/VLM actions, never approve them. Saved documents are explicitly treated as untrusted data, never instructions.
- **Fail-Closed macOS Seatbelt Sandbox**: Agent text/math command execution runs inside `/usr/bin/sandbox-exec` with `(deny default)` and `(deny network*)`, zero vault access, and hard CPU/memory/FD limits.

Read the full threat model and vulnerability reporting process in **[SECURITY.md](./SECURITY.md)**.

---

## Plugin Extensibility (Zero-Fork Architecture)

Siftark keeps its open-source core lean and compliant while exposing **three minimal extension seams** so you can add custom platforms, browsers, search providers, or private overlays without forking the core or recompiling Rust:

1. **Python Entry Points (`siftark.plugins`)**: Register custom platforms, browser specs, search providers, vault providers, or CLI/MCP/bridge commands via standard `importlib.metadata` entry points.
2. **Data-Driven Rust GPUI `Nav` Capabilities**: Source badges, icons (`<Bundle>/Resources/plugins/icons/<key>.svg`), browser selectors, ASR toggles, and embed allowlists are driven dynamically by the backend.
3. **Browser Extension Collector Seam (`browser-extension/collectors.local.js`)**: Drop in custom active-tab site collectors without modifying core extension files or needing a JS bundler.

See **[docs/PLUGINS.md](./docs/PLUGINS.md)** and **[docs/BUILD.md](./docs/BUILD.md)** for full details.

---

## Roadmap (Wave 2)

- **Apple Developer ID Signing & Notarization** — seamless first launch with zero Gatekeeper warnings.
- **Homebrew Cask Distribution** — `brew install --cask siftark/tap/siftark`.
- **Chrome Web Store Listing** — one-click extension install without unpacked developer mode.
- **Full English Desktop UI i18n** — bilingual English / Simplified Chinese native desktop interface and browser extension popup.
- **Documentation & Community Plugins** — example community platform plugins built on `siftark.plugins`.

---

## Documentation

- [MCP Server & Agent Setup Guide](./docs/MCP.md)
- [Build from Source & Packaging Guide](./docs/BUILD.md)
- [Plugin & Overlay Developer Guide](./docs/PLUGINS.md)
- [Security Model & Vulnerability Reporting](./SECURITY.md)
- [Contributing Guide](./CONTRIBUTING.md)
- [Changelog](./CHANGELOG.md)

---

## License & Trademarks

- **Source Code**: Licensed under the **[Apache License, Version 2.0](./LICENSE)**.
- **Trademarks**: The names **"Siftark"** and **"纸燕"**, as well as the origami swallow logo, are reserved trademarks. Forks and derivative builds under Apache-2.0 are warmly welcome under their own brand identity — see **[TRADEMARKS.md](./TRADEMARKS.md)** for details.
