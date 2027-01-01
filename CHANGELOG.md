# Changelog

All notable changes to **Siftark (纸燕)** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## v0.1.1 (Build 2) — 2027-01-01

Full audit remediation release hardening security, storage integrity, adapters, AI/translation, CLI/MCP, browser extension, and native desktop UX.

### Fixed & Improved

- **Security, SSRF & Redaction**: Unified pinned-IP `NetworkGuard` / `SafeMediaSession` protections across image, favicon, feed, and video metadata fetches; fixed quadratic ReDoS patterns in redaction, manifest, and Markdown helpers; tightened macOS Seatbelt sandbox checks, secret-path handling, and two-stage URL/credential redaction across exports and MCP responses.
- **Storage, WAL & Backup Integrity**: Hardened SQLite Schema v9 + WAL lifecycle with fail-closed startup on schema mismatch (while keeping read-only inspection safe), consistent snapshot backups (`snapshot_library` + `restore_check`) before upgrades, backward-compatible `v0.1.0` backup validation, and post-commit journal hygiene.
- **Ingestion & Adapters**: Strengthened generic article extraction, GitHub README sanitization/link rewriting, RSS/OPML bounded polling & deduplication, X rich-post isolation, and YouTube subtitle/cover handling.
- **AI, Translation & Hybrid Search**: Exempted loopback local LLM endpoints (Ollama / LM Studio / oMLX) from public-host blocks, tightened citation verification and technical EN→ZH code/URL/numeric guards, and improved `Qwen3-Embedding-0.6B` cache validation.
- **CLI, MCP & Packaging**: Tightened `siftark` CLI and 19-tool MCP server redaction, config validation, and fail-closed schema checks; hardened `build_native.py` provenance manifests, overlay support, and `SHA256SUMS.txt` output; expanded CI checks.
- **MV3 Browser Extension**: Improved rich-page extraction, `<canvas>`/`<svg>` chart rasterization, X post/reply capture, dynamic collector unsafe-key redaction, and durable offline outbox draining/retry logic.
- **Native macOS Desktop (`desktop-native/`)**: Polished compact-viewport layouts, multi-file drag-and-drop intake queues, backup/upgrade UX, embedding status & pricing flows, Markdown rendering, and offscreen regression coverage (`34/34`).

---

## v0.1.0 (Build 1) — 2026-12-31

Initial public open-source release of **Siftark (纸燕)** under the **Apache License 2.0** with Trademark Reservation ([TRADEMARKS.md](./TRADEMARKS.md)).

### Highlights

- **Native macOS Desktop App (`desktop-native/`)**: Fast 3-pane workspace built with Rust, `gpui` (`0.3.0`), `gpui-component` (`1.1.0`), and Metal, supporting light & dark themes, **Library (`⌘1`)**, **Today (`⌘2`)**, **Passage Notebook (`⌘3`)**, **RSS/OPML Feed Inbox (`⌘4`)**, **Browser Clips (`⌘5`)**, and instant search (`⌘K`).
- **Built-in Sample Vault**: Zero-API-key 60-second showcase so new users can explore the full desktop workspace immediately after installation.
- **Immutable Local Archive & Schema v9**: Versioned content storage (`objects/` + SHA-256 manifests + SQLite `catalog.sqlite` Schema v9), consistent backup & restore verification (`siftark backup` / `restore-check` / `restore-backup`), and redacted Markdown/JSON export.
- **Minimalist Compliant Content Ingestion**:
  - **Generic Web**: Clean article extraction, explicit missing-image repair (`repair-images`), and browser-side `<canvas>`/`<svg>` chart PNG rasterization.
  - **GitHub Repositories**: Anonymous metadata & README repository profile cards with relative-link rewriting and HTML sanitization (no git clones or ZIP downloads).
  - **RSS / Atom & OPML Inbox**: Local vault OPML subscriptions, `NetworkGuard`-protected bounded polling, deduplication, and batch triage.
  - **X (Twitter)**: Public oEmbed capture plus user-initiated active-tab browser clipping (`v2` rich post capture with quotes, static images, author replies, and strictly isolated comments).
  - **YouTube**: Zero-cookie public single-video subtitles, Pinned-IP static covers, exact `?t=` cue jump, and ephemeral macOS `WKWebView` inline playback via `youtube-nocookie.com` (zero local video cache).
  - **Local Files & Media**: Import HTML, Markdown, images, audio, and video files with SHA-256 integrity checks.
- **Grounded AI, Verified Translation & Hybrid Search**:
  - Citation-checked companion Q&A and summaries powered by Pydantic AI + `OutputGuardrail`, preserving conflicting sources side-by-side.
  - Hardened EN→ZH technical translation with linear-time CommonMark code-fence/inline-code protection, URL boundary safety, numeric/unit validation (`10x+`, `2m31s`, `390px`, `v2.1.210`), and adaptive batching.
  - Hybrid SQLite FTS5 trigram + on-demand local **`Qwen3-Embedding-0.6B`** (`fastembed` + `sqlite-vec`, 1024-dim) semantic search.
  - Local LLM support (**Ollama**, **LM Studio**, **oMLX**) + cloud BYOK (**OpenAI**, **DeepSeek**, **Anthropic**, OpenAI-compatible) with per-model thinking/context settings and a local token/cost ledger.
  - Optional web search augmentation via user-configured **Tavily**, **Brave Search**, or **SearXNG** APIs.
- **Cross-Platform CLI & 19-Tool MCP Server**:
  - `siftark` CLI (`siftark doctor`, `siftark mcp config`, `siftark embeddings status|download`) and `siftark mcp serve` (stdio) running on **macOS and Linux**, ready for **Claude Desktop**, **Claude Code**, **Cursor**, and **Codex**.
  - Durable human-in-the-loop approval queue (`action_requests`, `action_grants`, `action_events`) with single-concurrency local `AsrWorker` (`permissions_default.asr = false`): external agents and packaged CLI calls can propose ASR/VLM jobs, never self-approve.
- **Multi-Browser MV3 Clipper (`browser-extension/`)**:
  - Zero-cookie active-tab clipping for **Chrome**, **Arc**, **Brave**, **Edge**, **Vivaldi**, and **Chromium** (deterministic Extension ID `lelolfnjjhaojeebbomcagliehhmninm`).
  - Durable offline queue (`TRUSTED_CONTEXTS` storage) and single-packet Native Messaging (`app.siftark.clipper`, ≤768 KiB, zero listening ports).
- **Security & Zero-Fork Extensibility**:
  - Pinned-IP anti-SSRF media fetcher (`NetworkGuard` + `SafeMediaSession`), two-stage credential/URL redaction (`redact.py` + `assert_no_leaks`), fail-closed macOS Seatbelt command sandbox (`/usr/bin/sandbox-exec`), and mechanically enforced zero-cycle Python architecture (`scripts/architecture.py --check`).
  - Three minimal plugin seams: `siftark.plugins` Python entry points, data-driven Rust `Nav` capabilities, and `browser-extension/collectors.local.js`, plus bundler overlay flags (`--extra-package`, `--extension-overlay`, `--icons-overlay`, `--bundle-id`, `--host-name`, `--app-name`).

### Known Limitations (Wave 1)

- **macOS Ad-Hoc Signing**: The Wave 1 DMG (`Siftark-0.1.0-arm64.dmg`, `~160 MiB` compressed; `~285 MiB` unpacked `.app`, incl. `~70 MiB` `onnxruntime`; optional `~1.2 GB` `Qwen3-Embedding-0.6B` ONNX download) is ad-hoc signed rather than notarized with Apple Developer ID; first-time installation requires `xattr -dr com.apple.quarantine /Applications/Siftark.app`. Apple notarization and a Homebrew Cask are planned for Wave 2.
- **Unpacked Browser Extension**: Distributed as an unpacked ZIP (`siftark-browser-extension-0.1.0.zip`) for 3-step developer-mode loading until Chrome Web Store publication in Wave 2.
- **Desktop UI Language**: The Wave 1 macOS desktop interface is in Simplified Chinese; full English desktop UI i18n is scheduled for Wave 2.
- **Platform Scope**: Native desktop UI targets macOS Apple Silicon (`arm64`); Python CLI and MCP server support macOS and Linux (embeddings use XDG cache on Linux; set `SIFTARK_LIBRARY_ROOT`, `SIFTARK_CONFIG_PATH`, and `SIFTARK_SECRETS_DIR` explicitly for non-macOS config/secrets paths).
