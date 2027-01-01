# Siftark (纸燕) — Engineering & Agent Guide

Siftark is an open-source (Apache-2.0), local-first native AI knowledge vault and
MCP memory for macOS (Apple Silicon) with a cross-platform (macOS/Linux) Python
engine, CLI, MCP server, and Chromium MV3 browser clipper extension.

## Repository Layout

- `src/siftark/` — Python engine, SQLite/FTS5/`sqlite-vec` catalog, immutable
  capture archive (`objects/`), policy/network guardrails, grounded Q&A agent,
  verified EN->ZH translation, MCP server, CLI (`siftark`), and plugin seam
  (`src/siftark/plugins.py`).
- `desktop-native/` — Native macOS desktop UI built with Rust, GPUI, Metal, and
  an embedded `WKWebView` video player communicating with Python over a private
  line-delimited JSON stdio bridge (`siftark.desktop.bridge`).
- `browser-extension/` — Vanilla ES-module Chromium MV3 browser clipper paired
  via Native Messaging (`app.siftark.clipper`).
- `packaging/macos/` — Reproducible macOS `.app` bundle and offline embedding
  cache builders.
- `scripts/` — Architecture import-cycle guard (`architecture.py`), offscreen UI
  verification, and offline container gate scripts.
- `tests/` — Offline pytest suite and Node.js browser-extension unit tests.

## Core Invariants

1. **Zero runtime import cycles and strict entry-point boundaries**:
   Core packages (`catalog`, `objects`, `identity`, `policy`, `adapters`,
   `service`, `application`, `search`, `summarize`, `qa`, `agent`, `plugins`)
   must never import entry points (`cli`, `desktop`, `mcp_server`). Platform
   adapters must not import another platform's `pipeline.py`. Enforced by
   `uv run python -B scripts/architecture.py --check`.
2. **Local-first safety & explicit human approval**:
   - External URL and media fetches pass through SSRF-hardened network guards
     (`siftark.policy.network` and `siftark.media.safe_media`).
   - Privileged or paid operations (ASR transcription, vision sampling, cloud
     processing) require explicit human consent; CLI, MCP, and Agent callers can
     only create requests, never self-approve.
   - Never log, echo, or commit real API keys, cookies, or personal vault paths.
3. **Clean plugin boundary (`siftark.plugins`)**:
   - Optional third-party or private platform adapters, extra browser clients,
     external vault providers, and search providers attach via Python
     `importlib.metadata.entry_points(group="siftark.plugins")` defined in
     `src/siftark/plugins.py`.
   - `src/siftark/plugins.py` must remain stdlib-only so any core or entrypoint
     module can import it without creating cycles.
4. **Offline-first deterministic tests**:
   - Default `pytest` runs strictly offline (`-m "not live"`) using `tmp_path`
     vaults; never read or mutate a developer's real vault directory.
   - Use `SIFTARK_LIBRARY_ROOT` (with `CLIP_LIBRARY_ROOT` as legacy fallback)
     when pointing CLI/desktop commands at a custom vault directory.

## Standard Verification Commands

```bash
make install        # Sync Python dependencies with uv
make architecture   # Static zero-cycle & boundary check
make lint           # ruff lint across src, tests, scripts, packaging/macos
make test           # Offline pytest suite
make gate           # architecture + lint + test
make clipper-check  # Node.js syntax & unit tests for browser-extension
make native-check   # cargo fmt, clippy (desktop + ui-test), and cargo test
```
