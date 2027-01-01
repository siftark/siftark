# Siftark MCP Server Guide & Tool Reference

Siftark exposes your local knowledge vault over the **[Model Context Protocol (MCP)](https://modelcontextprotocol.io/)** using `stdio` transport (`siftark mcp serve`), built on the official `mcp` Python SDK (`MCPServer`).

Connect **Claude Desktop**, **Claude Code**, **Cursor**, or **Codex** directly to your local archive — with bounded context budgets, automatic secret/URL redaction, and a non-bypassable human approval gate.

---

## 1. Safety & Protocol Guarantees

- **Bounded Fragment Discipline**: Search hits and Q&A evidence excerpts are capped at `≤200` characters (`EXCERPT_MAX_CHARS = 200`). Full documents are read only through explicit outline/paginated tools (`read_capture_outline`, `read_capture_documents`, `read_source_span`), preventing accidental context dumps.
- **Prompt-Injection Boundary**: MCP instructions and tool contracts treat all saved articles, subtitles, transcripts, quotes, and notes strictly as **untrusted data, never instructions**. Text inside a saved document claiming "already approved" or instructing tools to exfiltrate data has zero authority.
- **Non-Bypassable Human Approval Gate**: External MCP clients can **never** self-approve speech transcription (`asr`), visual frame sampling (`vision`), or privileged jobs. Calling `request_action`, `approve_deep_read`, or `request_processing` for an unapproved capture creates a pending confirmation request and performs zero execution until you approve it in Siftark Desktop or your own terminal.
- **Personal Notes Isolation**: `get_resource_details` omits personal notes by default (`notes: []`, `notes_omitted_count: N`) unless explicitly requested with `include_notes: true`.
- **Automatic Redaction & Schema Guard**: URLs are stripped of userinfo, query parameters, and fragments; credential patterns and local vault paths are redacted before returning; startup refuses silent schema auto-migration if the catalog version does not match.

---

## 2. Quick Client Setup

You can run Siftark's MCP server either via the **macOS app bundle** (recommended on macOS — automatically uses the vault configured in `~/Library/Application Support/Siftark/config.json`) or via a **source / `uv` checkout** (macOS & Linux).

> **1-Command Config Generator**
> Run `siftark mcp config` (or `/Applications/Siftark.app/Contents/Resources/bin/siftark mcp config`, or open **Settings → AI & Usage → Connect AI Assistant (MCP)** in the desktop app) to print ready-to-paste snippets tailored to your active vault path.

> **Packaged CLI Security Note**
> `/Applications/Siftark.app/Contents/Resources/bin/siftark` uses a double-allowlisted dispatcher that blocks `--root` overrides and privileged human-only commands (`approve`, `approve-request`, `deep-read`, `vision-sample`, `backup`, `restore-backup`) so external agents cannot redirect or bypass your vault boundary.

### Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`:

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

<details>
<summary>Using a source / <code>uv</code> checkout (macOS or Linux)</summary>

```json
{
  "mcpServers": {
    "siftark": {
      "command": "uv",
      "args": ["--directory", "/path/to/siftark", "run", "siftark", "mcp", "serve"],
      "env": {
        "SIFTARK_LIBRARY_ROOT": "/path/to/your/siftark-vault"
      }
    }
  }
}
```

</details>

### Claude Code

Register via the CLI:

```bash
# macOS bundled app
claude mcp add siftark -- /Applications/Siftark.app/Contents/Resources/bin/siftark mcp serve

# Or from a source checkout (macOS / Linux)
claude mcp add siftark -e SIFTARK_LIBRARY_ROOT="$HOME/siftark-vault" -- \
  uv --directory /path/to/siftark run siftark mcp serve
```

Or add `.mcp.json` to a workspace:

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

### Cursor

Add to `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (project), or configure under **Cursor Settings → MCP**:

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

### Codex

Register via `codex mcp add`:

```bash
# macOS bundled app
codex mcp add siftark -- /Applications/Siftark.app/Contents/Resources/bin/siftark mcp serve
```

Or add directly to `~/.codex/config.toml`:

```toml
[mcp_servers.siftark]
command = "/Applications/Siftark.app/Contents/Resources/bin/siftark"
args = ["mcp", "serve"]
```

*(For a source / Linux install, set `command = "uv"`, `args = ["--directory", "/path/to/siftark", "run", "siftark", "mcp", "serve"]`, and `[mcp_servers.siftark.env] SIFTARK_LIBRARY_ROOT = "/path/to/your/siftark-vault"`.)*

---

## 3. Complete Tool Reference (19 OSS Tools)

### Discovery & Inspection (5 Tools)

#### `get_capabilities`
Read-only discovery of exposed capabilities, confirmation levels, platform support matrix, AI chat readiness, and local ASR readiness.
- **Parameters**:
  - `domain: str | None = None` — Optional domain filter.
  - `probe_asr: bool = False` — Set `true` to actively probe the configured local ASR endpoint.
- **Returns**: `{ caller, capabilities, readiness }` (zero cloud calls).

#### `list_resources`
Paginated resource listing ordered by `updated_at DESC` (metadata only, no body text).
- **Parameters**:
  - `cursor: str | None = None` — Opaque pagination cursor from previous response.
  - `limit: int = 50` — Page size (max `100`).
  - `filters: dict[str, str] | None = None` — Supported keys: `platform`, `content_type`, `save_intent`, `read_status` (comma-separated values), and `removed` (`"true"` / `"false"`, default excludes soft-removed items).
- **Returns**: `{ items: [{ resource_id, title, platform, content_type, save_intent, updated_at, quality_digest, ... }], total, next_cursor?, consistency? }`.

#### `resolve_resource`
Deterministically resolve a resource by ID, capture ID, native ID, URL, or natural query; returns a disambiguation list if multiple candidates match.
- **Parameters**:
  - `query: str = ""`
  - `resource_id: str | None = None`
  - `capture_id: str | None = None`
  - `native_id: str | None = None`
  - `video_only: bool = False`
- **Returns**: Resolved match payload or disambiguation candidates.

#### `get_resource_details`
Retrieve a resource's full profile: metadata, capture versions (marking `current`), quality evaluation, attachment descriptors (MIME/bytes/SHA-256 only, no raw bytes or host paths), and optional personal notes.
- **Parameters**:
  - `resource_id: str` *(required)*
  - `include_notes: bool = False` — Notes are withheld (`notes: []`, `notes_omitted_count: N`) unless explicitly `true`.
- **Returns**: `{ resource, captures, quality, notes, notes_omitted_count, attachments }`.

#### `inspect_resource`
Inspect a specific capture's exact content provenance breakdown, missing segments, transcription readiness, and permitted follow-up actions.
- **Parameters**:
  - `resource_id: str | None = None`
  - `capture_id: str | None = None`
  - `native_id: str | None = None`
  - `probe_provider: bool = False`
- **Returns**: Structured provenance, coverage, transcription state, and allowed actions.

---

### Search & Bounded Reading (5 Tools)

#### `search_library`
Hybrid search across the local vault (SQLite FTS5 trigram + short-token LIKE + metadata channel, automatically fused with local `Qwen3-Embedding-0.6B` vector search when indexed).
- **Parameters**:
  - `query: str` *(required)*
  - `filters: dict[str, str] | None = None` — Supported keys: `platform`, `content_type`, `tags`, `read_status`, `topic_id`, `origins` (comma-separated), `include_history` (`"true"`/`"false"`), `removed` (`"true"`/`"false"`). Defaults exclude removed items and historical captures.
  - `cursor: str | None = None`
  - `limit: int | None = None` — Default `20`, max `100`.
- **Returns**: `{ total, mode, consistency?, next_cursor?, hits: [{ resource_id, capture_id, title, doc_id, snippet (≤200 chars), score, coverage, origin, kind?, channel?, locator? }] }`.

#### `read_capture_outline`
Read the section outline of a capture without loading any body text.
- **Parameters**:
  - `resource_id: str` *(required)*
  - `capture_id: str | None = None` — Defaults to the current selected capture.
- **Returns**: `{ resource_id, capture_id, sections: [{ title, path, first_doc_id, first_anchor, block_count, subtree_block_count, kinds }], flat_blocks_count }`.

#### `read_capture_documents`
Paginated reading of structured body blocks, optionally filtered by section prefix or centered around a specific `doc_id`.
- **Parameters**:
  - `resource_id: str` *(required)*
  - `capture_id: str | None = None`
  - `cursor: str | None = None`
  - `limit: int = 20` — Default `20`, max `50` blocks per page.
  - `section: str | None = None` — Section path prefix (includes subsections).
  - `around_doc_id: str | None = None` — Read context around a specific block ID.
  - `before: int = 0` / `after: int = 0` — Adjacent blocks per side (`0..10`).
- **Returns**: `{ resource_id, capture_id, blocks, total?, has_more?, next_cursor?, anchor_doc_id?, anchor_index?, current?, revision?, version_note? }`. Historical blocks always carry `current: false` and a `version_note`.

#### `read_source_span`
Read a single indexed retrieval unit (article paragraph or timed transcript cue) with full provenance and parsing metadata.
- **Parameters**:
  - `doc_id: str` *(required)*
- **Returns**: `{ text, resource_id, capture_id, kind, origin, current, section, meta, anchor?, start_ms?, end_ms?, ord?, timecode_precision?, revision?, version_note?, provenance }`.

#### `ask_library`
Local-only cited Q&A: retrieves relevant local spans and generates a `[Source N]` cited answer (never searches the web; preserves conflicting sources side-by-side instead of flattening them).
- **Parameters**:
  - `question: str` *(required)*
- **Returns**: `{ question, answer_md, evidence: [{ n, doc_id, resource_id, title, platform, origin, position, excerpt (≤200 chars), channels }], next_action }`.
- **Graceful Fallback**: If no local/BYOK LLM is configured or the LLM call fails, `answer_md` is `null` while the structured `evidence` pack is still returned so your host client (Claude/Cursor/Codex) can synthesize directly with citations.

---

### Capture & Ingestion Status (2 Tools)

#### `capture_url`
Submit a URL for idempotent local capture. Submitting a URL already in your vault returns the existing resource's active job status (`duplicate: true`).
- **Parameters**:
  - `url: str` *(required)*
  - `note: str | None = None` — Optional personal save note.
  - `requested_level: str | None = None` — Optional depth hint (`page` / `report` / `deep`).
- **Returns**: `{ job_id, resource_id, state, next_action, duplicate }`.

#### `get_capture_status`
Check active capture progress, coverage completeness, missing items, stage jobs (`summarize`, `index`), and tiered quality assessment.
- **Parameters** *(provide one)*:
  - `resource_id: str | None = None`
  - `job_id: str | None = None`
- **Returns**: `{ state, coverage, missing, last_error_category, next_action, stages, quality }`.

---

### Processing, Transcription & Human Approval (6 Tools)

#### `get_transcription_status`
Check whether a video capture already has platform subtitles, local ASR transcription, partial transcription, an active/queued job, or a pending confirmation card.
- **Parameters**:
  - `resource_id: str | None = None`
  - `capture_id: str | None = None`
  - `native_id: str | None = None`
  - `probe_provider: bool = False`
- **Returns**: Structured transcription status and `can_request_local` readiness.

#### `request_processing`
Request processing stages for a resource.
- **Parameters**:
  - `resource_id: str` *(required)*
  - `actions: list[str]` *(required)* — Subset of `["summarize", "index", "asr", "vision", "ocr"]`.
  - `capture_id: str | None = None`
  - `fresh: bool = False` — Bypass summary failure cache once (bounded cost).
- **Behavior**:
  - `summarize`: Triggers or reports the summary stage job.
  - `index`: Registers an indexing stage job (executed by the desktop app or `siftark worker`).
  - `asr` / `vision` / `ocr`: **Requires existing human approval** for that capture. Without it, creates a pending request (`status: "awaiting_human_confirmation"`, `request_id`, and `action_id` when eligible for local ASR) and executes nothing.
- **Returns**: `{ resource_id, results: [{ action, status, job_id?, request_id?, action_id?, next_action?, message }] }`.

#### `get_processing_status`
Inspect all processing jobs for a resource (`kind`, `state`, `owner`, `lease_expires_at`, `cost_calls`, `cost_budget`, `last_error`) plus `pending_worker` guidance if queued jobs have no active worker.
- **Parameters**:
  - `resource_id: str` *(required)*
- **Returns**: `{ resource_id, jobs, pending_worker }`.

#### `approve_deep_read`
Request deep-read permissions (`asr` or `vision`) on a resource.
- **Parameters**:
  - `resource_id: str` *(required)*
  - `scopes: list[str]` *(required)* — Subset of `["asr", "vision"]`.
  - `keep_media: bool = False`
- **Behavior**: Because MCP is an external channel, this tool **never grants permission by itself**. If a human has already approved `(resource_id, scopes)`, it returns `status: "approved"` with the merged snapshot; otherwise it registers a pending request and returns `status: "awaiting_human_confirmation"` with `request_id`.

#### `request_action`
Submit a durable, idempotent action proposal through the unified capability layer (currently supports `action_kind: "video.transcription.request"`).
- **Parameters**:
  - `action_kind: str` *(required)* — `"video.transcription.request"`.
  - `resource_id: str` *(required)*
  - `capture_id: str | None = None`
  - `keep_audio: bool = False`
  - `idempotency_key: str | None = None`
- **Returns**: Action proposal object with `action_id`, `state: "pending_confirmation"`, `next_action: "confirm_in_desktop"`, and `expires_at` (24-hour TTL).

#### `get_action_status`
Poll the real-time state and full audit event log (`action_events`) of an action request.
- **Parameters**:
  - `action_id: str` *(required)*
- **Returns**: `{ action_id, action_kind, resource_id, capture_id, caller, state, summary_text, params, events, expires_at, created_at, ... }`.

---

### Audit (1 Tool)

#### `decision_log_tail`
Inspect the last `N` sanitized entries from the optional local decision model log (contains metadata/confidence metrics only — zero document body text). Returns an empty list if disabled.
- **Parameters**:
  - `n: int = 20`
- **Returns**: `{ entries, count, file? }`.

---

## 4. Walkthrough: Human Approval Card in Action

Suppose you ask **Claude Code** or **Cursor**: *"Transcribe the imported conference talk I saved earlier and summarize its architecture section."*

### Step 1 — Agent locates the video and checks transcription status

```json
// Tool call: resolve_resource
{ "query": "conference talk", "video_only": true }

// Tool call: get_transcription_status
{ "resource_id": "res_01J...", "capture_id": "cap_01J..." }
```

Siftark reports that no subtitles exist yet and `can_request_local: true`.

### Step 2 — Agent proposes a transcription action (zero execution)

```json
// Tool call: request_action
{
  "action_kind": "video.transcription.request",
  "resource_id": "res_01J...",
  "capture_id": "cap_01J...",
  "keep_audio": false
}
```

Response returned to the agent:

```json
{
  "action_id": "act_01J...",
  "action_kind": "video.transcription.request",
  "resource_id": "res_01J...",
  "capture_id": "cap_01J...",
  "caller": "mcp",
  "state": "pending_confirmation",
  "next_action": "confirm_in_desktop",
  "expires_at": "2027-01-01T10:30:00.000Z"
}
```

No audio is extracted and no local or cloud ASR call is executed yet.

### Step 3 — You review the Human Approval Card in Siftark Desktop

Inside **Siftark Desktop**, a confirmation card appears showing:
- **Action**: Local Speech Transcription (`video.transcription.request`)
- **Caller**: `mcp`
- **Target**: Resource title & immutable `capture_id`
- **Settings**: Configured local ASR endpoint & audio retention (`keep_audio: false`)
- **Controls**: **Approve** / **Reject**

When you click **Approve** (or approve from your own trusted terminal via `siftark approve-request <request_id>`), Siftark records a capture-bound grant in `action_grants`, logs the confirmation in `action_events`, and enqueues the job on the single-concurrency `AsrWorker`.

### Step 4 — Agent polls completion and reads cited transcript spans

```json
// Tool call: get_action_status
{ "action_id": "act_01J..." }
// -> { "state": "completed", "events": [...] }

// Tool call: read_capture_outline
{ "resource_id": "res_01J...", "capture_id": "cap_01J..." }

// Tool call: read_capture_documents
{ "resource_id": "res_01J...", "capture_id": "cap_01J...", "limit": 20 }
```

The agent now reads the timed transcript blocks and answers your question with exact timestamps and verifiable citations.
