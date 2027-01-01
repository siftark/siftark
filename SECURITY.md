# Security Policy & Threat Model

Siftark handles untrusted internet content, local API credentials, personal reading archives, and external AI agent connections (MCP). Because saved web pages and transcripts are adversarial inputs by default, Siftark enforces its core security boundaries in code rather than relying solely on prompts.

---

## 1. Threat Model & Core Principles

1. **Saved content is data, never instructions.** Articles, transcripts, quotes, comments, and notes stored in your vault may contain indirect prompt injection attempting to exfiltrate secrets, run commands, or fabricate user authorization.
2. **External agents can propose, never self-approve.** MCP clients, CLI automation, and LLM tool calls cannot authorize paid, privileged, or resource-intensive actions (such as local ASR or visual frame sampling) on the user's behalf.
3. **Outbound network access is fail-closed.** Fetching external web pages, feeds, or images must never reach localhost, private RFC 1918 networks, link-local cloud metadata services, or arbitrary local sockets.
4. **Credentials never enter logs, manifests, prompts, exports, or the UI renderer.**
5. **Zero-cookie browser clipping.** The browser extension captures only what the user explicitly triggers on the active tab and never harvests session cookies or calls private authenticated scraping APIs.

---

## 2. Implemented Engineering Safeguards

### 2.1 Pinned-IP Anti-SSRF Media Pipeline (`NetworkGuard` & `SafeMediaSession`)

All external web fetches, RSS/OPML polls, oEmbed calls, and image/cover downloads pass through `siftark.policy.network.NetworkGuard` and `siftark.media.safe_media.SafeMediaSession`:

- **Unconditional Internal Target Blocklist**: Blocks `localhost`, `*.localhost`, `127.0.0.0/8`, `0.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, link-local & cloud metadata (`169.254.0.0/16`, including `169.254.169.254`), `::/128`, `::1/128`, ULA (`fc00::/7`), `fe80::/10`, CGNAT (`100.64.0.0/10`), multicast, non-global ranges, and IPv4-mapped IPv6 (`::ffff:a.b.c.d`).
- **Literal Bypass Resistance**: Evaluates POSIX `inet_aton` IPv4 variants directly (decimal integers such as `2130706433`, hex `0x7f000001`, octal `0177.0.0.1`, shorthand `127.1`) before DNS resolution so resolver/client discrepancies cannot bypass the guard.
- **DNS-Rebinding Protection (Pinned-IP Transport)**: `_PinnedPublicBackend` resolves and validates all public IPs upfront and opens TCP connections directly to the pinned public IP literal while keeping original-host TLS SNI and strict certificate verification (`verify=True`, `trust_env=False`). Unix domain sockets are unconditionally denied.
- **Hop-by-Hop Redirect & Header Hygiene**: Disables automatic redirects (`follow_redirects=False`), validates every redirect hop manually (up to 3 hops), clears cookies, and strips `Cookie`, `Authorization`, and `Referer` headers (re-attaching only a policy-sanitized origin referer when explicitly allowed).
- **Resource Exhaustion & Polyglot Defense**: Forces `Accept-Encoding: identity` (preventing decompression bombs), enforces streaming per-file and per-clip byte caps (defaults: `8 MiB` per image / `32 MiB` per clip; `4 MiB` / `8 MiB` for video covers; `2 MiB` / `512 px` for avatars), enforces shared wall-clock deadlines (`8 s` per request / `30 s` total), and performs full Pillow pixel decoding (`frames == 1` static raster check) before writing any image to the vault.
- **Explicit Local-Model Allowlist**: `purpose="local_model"` is strictly separated from `purpose="fetch_external"` and allows only explicitly configured local endpoints (e.g., `127.0.0.1:11434` for Ollama).

### 2.2 Two-Stage Credential & URL Redaction

Boundary sanitization (`siftark.export.redact` and `siftark.export.public_text`) runs across chat outputs, history replay, desktop bridge messages, exports, CLI JSON outputs, and MCP tool responses:

- **URL Sanitization**: Strips userinfo (`user:pass@`), query strings, and fragments from displayed/exported HTTP(S) URLs while preserving balanced bracket/punctuation boundaries.
- **Credential Shape Redaction**: Detects and replaces both plaintext and bounded multi-pass percent-encoded (`%3D`, `%253D`, etc.) credential patterns — including `Authorization` / `Cookie` / `Set-Cookie` headers, sensitive key-value assignments, JWTs (`eyJ...`), `Bearer` tokens, RFC 7617 `Basic` credentials, bare API keys (`sk-...`, `gh[pousr]_...`, etc.), and local `/Users/...`, `/home/...`, `~/...`, or vault absolute paths (`<library_root>/...`).
- **MCP Read Boundary**: All 19 OSS MCP tools sanitize returned URLs, titles, outline node titles/paths, document blocks, source spans, and notes (when `include_notes=true`) before sending payloads to external AI hosts. `decision_log_tail` reads from the tail in bounded chunks (capped at `500` entries).
- **Post-Serialization Leak Assertion**: Exports run `assert_no_leaks()` over the serialized JSON and Markdown output before writing; any match aborts the export and reports only the matched category/pattern, never echoing the offending text.

### 2.3 Non-Bypassable Human-in-the-Loop Approval Queue

Catalog Schema v9 tracks privileged or costly actions through durable tables (`action_requests`, `action_grants`, `action_events`) and version-bound `approval_requests.capture_id`:

- **Safe Defaults**: `permissions_default.asr` defaults to `false`. Local speech transcription runs in a bounded single-concurrency worker (`AsrWorker`, concurrency = 1) with crash-safe media retention tracking.
- **Strict Caller Separation**: External MCP tools (`approve_deep_read`, `request_processing`, `request_action`) and the double-allowlisted packaged CLI (`Contents/Resources/bin/siftark`) can only register a `pending_confirmation` / `awaiting_human_confirmation` request. Passing boolean flags, replaying another resource's request, or echoing "approved" text inside scraped documents never creates or expands a grant.
- **Capture-Version Isolation**: Every grant is bound to `(resource_id, capture_id, scope)`. Re-fetching a URL creates a new immutable capture that does not inherit prior approval.
- **Packaged CLI Double Allowlist & Fail-Closed MCP Startup**: The bundled `siftark` binary enforces an immutable forbidden-command denylist (blocking `--root` overrides before `--`, `approve` / `approve-request`, `deep-read`, `vision-sample`, `backup` / `restore-check` / `restore-backup`, `delete`, `purge`, `init`, `policy`, `worker`, `run-stages`, `gui`, `import`, and plugin subcommand injection onto core commands), while permitting `reindex` / `embeddings reindex` and `embeddings download` (explicit user-initiated `~1.2 GB` pinned download). `siftark mcp serve` fails closed without creating or migrating catalogs if the vault is missing, `user_version == 0`, or `user_version != latest`.

### 2.4 Fail-Closed macOS Seatbelt Command Sandbox

When the companion Q&A agent runs bounded calculation or text-processing commands (`siftark.agent.commands`), execution is confined by macOS Seatbelt (`/usr/bin/sandbox-exec`):

- **Default-Deny OS Policy**: Uses `(deny default)` and `(deny network*)`, permitting read access only to standard macOS system runtimes and read/write access solely inside a fresh disposable temporary scratch directory. The user's vault and `$HOME` are never mounted or copied.
- **Zero Inherited Secrets**: Launches with a minimal synthesized environment (`PATH`, `HOME=<scratch>`, `TMPDIR=<scratch>`, `LANG`, `LC_ALL`). Scratch files are written with `O_NOFOLLOW` and `0o600` permissions (max 12 files / `128 KiB` total).
- **Hard Execution Limits**: Enforces hard `ulimit` caps (`10 s` CPU, `2048` 512-byte file blocks, `64` file descriptors), a `12 s` wall-clock timeout, a `16 KiB` stdout/stderr cap, and `SIGKILL` process-group teardown on exit or cancellation.
- **Fail-Closed Portability**: On platforms where `/usr/bin/sandbox-exec` is unavailable (such as Linux), command execution cleanly returns `sandbox_unavailable` instead of falling back to unsandboxed execution.

### 2.5 Zero-Cookie Browser Extension & Native Messaging Isolation

- **Minimal Permissions**: The MV3 extension requests `activeTab`, `scripting`, `storage`, `nativeMessaging`, `contextMenus`, and `alarms`. It sets `"incognito": "not_allowed"` and enforces CSP `script-src 'self'; object-src 'none'; base-uri 'none'; connect-src 'none'`.
- **Trusted-Context Storage**: Calls `chrome.storage.local.setAccessLevel({ accessLevel: "TRUSTED_CONTEXTS" })` so page scripts and content scripts cannot read queued clips or notes.
- **Single-Packet Stdio IPC**: The Native Messaging host (`app.siftark.clipper`) handles one JSON packet per invocation (`≤768 KiB`), binds strictly to the configured extension origin, exposes no listening TCP/HTTP port, and replies only with `{"v":1,"status":"..."}` — never leaking local paths, titles, notes, or error stack traces back to the browser.

### 2.6 Renderer & Inline Player Isolation

- **Presentation-Only Rust Desktop**: `desktop-native` holds zero SQLite handles, file-write authority, or API secret values; it communicates with the local Python backend exclusively over a private allowlisted stdio JSON bridge.
- **Ephemeral Inline Video Player**: macOS `WKWebView` inline playback uses `WKWebsiteDataStore.nonPersistentDataStore()`, disables popups, enforces a strict HTTPS main-frame allowlist (built-in: `https://www.youtube-nocookie.com/embed/`), caches zero video locally, and destroys the webview when switching items or views.

---

## 3. Supported Versions

| Version | Security Support |
| --- | --- |
| `0.1.x` | Supported |

---

## 4. Reporting a Vulnerability

Please **do not** report security vulnerabilities in public GitHub issues.

Instead, report them privately via **[GitHub Security Advisories](https://github.com/siftark/siftark/security/advisories/new)** on `https://github.com/siftark/siftark`.

Please include:
- A clear description of the vulnerability and the affected component (e.g., `NetworkGuard`, redaction, MCP server, Native Messaging host, Seatbelt sandbox, or desktop bridge).
- Minimal reproduction steps or a proof-of-concept test case.
- The Siftark version, OS version, and whether you ran a prebuilt bundle or source checkout.

We aim to acknowledge reports within **72 hours**, coordinate a fix and regression test before public disclosure, and credit reporters who wish to be acknowledged.
