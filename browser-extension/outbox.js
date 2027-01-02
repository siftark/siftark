import {collectorLabelFor, extraShortLinkHosts} from "./collectors.js";
import {HOST_NAME} from "./host_config.js";
import {DEFAULT_LOCALE, normalizeLocale, t} from "./i18n.js";
import {payload} from "./validation.js";

const host = HOST_NAME;
const clock = "deliver-clips";
const badgeAlarm = "clear-badge";
const storage = chrome.storage.local;
const BADGE_CLEAR_MS = 6_000;
const FEEDBACK_HISTORY_LIMIT = 30;
const RECENT_FEEDBACK_CACHE_LIMIT = 20;
const MAX_DRAFTS = 20;
const QUEUE_LIST_LIMIT = 50;
const PING_TIMEOUT_MS = 2_500;
let lightReplyTimeoutMs = 12_000;
let richReplyTimeoutMs = 45_000;

export function setNativeTimeoutsForTest({lightMs, richMs} = {}) {
  lightReplyTimeoutMs = Number.isFinite(lightMs) && lightMs > 0 ? Math.round(lightMs) : 12_000;
  richReplyTimeoutMs = Number.isFinite(richMs) && richMs > 0 ? Math.round(richMs) : 45_000;
}

const terminal = new Set(["saved", "updated", "exists", "kept", "linked", "excerpt",
  "annotated", "file_registered", "needs_content", "removed", "blocked"]);
const attention = new Set(["blocked", "needs_content", "removed", "queue_full",
  "too_long", "empty", "unsupported", "not_ready", "retry", "offline",
  "upgrade_required", "protocol_error"]);
const validSavedAs = new Set(["video_ingest", "page_rich", "post_rich", "selection", "link"]);
const opAllowedStatuses = {
  ping: new Set(["ready", "not_ready", "retry", "blocked"]),
  capabilities: new Set(["v2", "v3", "v3_social", "v4_video", "v4_receipt", "blocked", "not_ready", "retry"]),
  claim_bookmarks: new Set(["enable_visible_bookmarks", "no_setup", "not_ready", "retry", "blocked"]),
  confirm_bookmarks: new Set(["confirmed", "no_setup", "not_ready", "retry", "blocked"]),
  save: new Set([...terminal, "not_ready", "retry"]),
};

function titleStatusLabel(status, locale) {
  const key = `action.status.${status}`;
  const translated = t(locale, key);
  return translated !== key ? translated : t(locale, "action.attentionFallback");
}

// No content script may read other pages' clips or notes.
const isolated = storage.setAccessLevel({accessLevel: "TRUSTED_CONTEXTS"});
let changes = Promise.resolve();
let running;
let badgeTimer = null;
const feedbackWaiters = new Map();
const recentFeedbacks = new Map();

function atomic(operation) {
  const result = changes.then(() => isolated).then(operation);
  changes = result.catch(() => {});
  return result;
}

const PORT_IDLE_MS = 15_000;
const cacheableCaps = new Set(["v2", "v3", "v3_social", "v4_video", "v4_receipt"]);
let activePortState = null;
let verifyNextV1 = false;

function defaultSavedAsForMode(mode) {
  if (mode === "video_ingest") return "video_ingest";
  if (mode === "page_rich" || mode === "page") return "page_rich";
  if (mode === "post_rich" || mode === "bookmark_rich" ||
      mode === "bookmark" || mode === "bookmark_visible" ||
      mode === "post" || mode === "post_visible") {
    return "post_rich";
  }
  if (mode === "selection") return "selection";
  return "link";
}

function emptyReply(status, protocolV = 0) {
  return {status, savedAs: "", queuedCapture: false, imagesSaved: 0, imagesFailed: 0, protocolV};
}

function safeNonNegInt(value) {
  return Number.isInteger(value) && value >= 0 ? value : 0;
}

function normalizeReply(packet, result) {
  const allowed = opAllowedStatuses[packet?.op];
  if (packet?.op === "save" && packet?.v === 4) {
    if (result?.v !== 4 || !allowed?.has(result.status)) {
      return emptyReply("protocol_error", typeof result?.v === "number" ? result.v : 0);
    }
    const expectedSavedAs = defaultSavedAsForMode(packet.mode);
    const savedAs = typeof result.saved_as === "string" && validSavedAs.has(result.saved_as)
      ? result.saved_as
      : "";
    if (!savedAs || savedAs !== expectedSavedAs) {
      return emptyReply("protocol_error", 4);
    }
    return {
      status: result.status,
      savedAs,
      queuedCapture: result.queued_capture === true,
      imagesSaved: safeNonNegInt(result.images_saved),
      imagesFailed: safeNonNegInt(result.images_failed),
      protocolV: 4,
    };
  }
  if (packet?.op === "save" && result?.v === 4) {
    if (allowed?.has(result.status)) {
      const savedAs = typeof result.saved_as === "string" && validSavedAs.has(result.saved_as)
        ? result.saved_as
        : "";
      return {
        status: result.status,
        savedAs,
        queuedCapture: result.queued_capture === true,
        imagesSaved: safeNonNegInt(result.images_saved),
        imagesFailed: safeNonNegInt(result.images_failed),
        protocolV: 4,
      };
    }
    return emptyReply("protocol_error", 4);
  }
  if (result?.v === 1 && allowed?.has(result.status)) {
    return emptyReply(result.status, 1);
  }
  if (result?.v === 1 && packet?.op === "save") {
    return emptyReply("protocol_error", 1);
  }
  return emptyReply("offline", 0);
}

function capabilityCacheKey(packet) {
  return packet?.op === "capabilities" ? (packet.target ?? "default") : null;
}

function clearPortIdle(state) {
  if (state.idleTimer !== null) {
    clearTimeout(state.idleTimer);
    state.idleTimer = null;
  }
}

function schedulePortIdle(state) {
  clearPortIdle(state);
  if (state.closed || state.pending.length > 0) return;
  const timer = setTimeout(() => teardownPort(state), PORT_IDLE_MS);
  timer?.unref?.();
  state.idleTimer = timer;
}

function replyTimeoutFor(packet) {
  if (packet?.op === "save" && (
    (packet.v >= 2 && packet.mode !== "video_ingest") ||
    ["page_rich", "post_rich", "bookmark_rich", "page", "post", "bookmark"].includes(packet.mode)
  )) {
    return richReplyTimeoutMs;
  }
  return lightReplyTimeoutMs;
}

function clearEntryTimer(entry) {
  if (entry && entry.timer !== null && entry.timer !== undefined) {
    clearTimeout(entry.timer);
    entry.timer = null;
  }
}

function teardownPort(state, failStatus = "offline") {
  if (!state || state.closed) return;
  state.closed = true;
  clearPortIdle(state);
  state.caps.clear();
  state.v4ReceiptAttempted = false;
  if (activePortState === state) activePortState = null;
  const waiting = state.pending.splice(0);
  try { state.port.disconnect?.(); } catch { /* Already disconnected. */ }
  for (const entry of waiting) {
    clearEntryTimer(entry);
    if (!entry.settled) {
      entry.settled = true;
      entry.resolve(emptyReply(failStatus, 0));
    }
  }
}

function ensurePort() {
  if (activePortState && !activePortState.closed && activePortState.connector === chrome.runtime.connectNative) {
    return activePortState;
  }
  if (activePortState && !activePortState.closed) {
    teardownPort(activePortState);
  }
  const connector = chrome.runtime.connectNative;
  const port = connector(host);
  const state = {
    port,
    connector,
    pending: [],
    caps: new Map(),
    v4ReceiptAttempted: false,
    idleTimer: null,
    closed: false,
  };
  port.onMessage.addListener(msg => {
    if (state.closed) return;
    const entry = state.pending.shift();
    if (!entry) return;
    clearEntryTimer(entry);
    const reply = normalizeReply(entry.packet, msg);
    const capKey = capabilityCacheKey(entry.packet);
    if (capKey !== null) {
      if (cacheableCaps.has(reply.status)) state.caps.set(capKey, reply.status);
      if (capKey === "v4_receipt" && ["v4_receipt", "blocked", "v2", "v3", "v3_social"].includes(reply.status)) {
        state.v4ReceiptAttempted = true;
      }
    }
    if (state.pending.length === 0) schedulePortIdle(state);
    if (!entry.settled) {
      entry.settled = true;
      entry.resolve(reply);
    }
    if (reply.status === "retry") {
      verifyNextV1 = true;
      teardownPort(state);
    }
  });
  port.onDisconnect.addListener(() => teardownPort(state));
  activePortState = state;
  return state;
}

async function nativeReply(packet) {
  const timeoutMs = replyTimeoutFor(packet);
  if (typeof chrome.runtime.connectNative !== "function") {
    if (activePortState) teardownPort(activePortState);
    return new Promise(resolve => {
      let settled = false;
      const finish = reply => {
        if (settled) return;
        settled = true;
        if (timer !== null) {
          clearTimeout(timer);
          timer = null;
        }
        resolve(reply);
      };
      let timer = setTimeout(() => finish(emptyReply("retry", 0)), timeoutMs);
      timer?.unref?.();
      Promise.resolve()
        .then(() => chrome.runtime.sendNativeMessage(host, packet))
        .then(result => finish(normalizeReply(packet, result)))
        .catch(() => finish(emptyReply("offline", 0)));
    });
  }
  let state;
  try {
    state = ensurePort();
  } catch {
    return emptyReply("offline", 0);
  }
  const capKey = capabilityCacheKey(packet);
  if (capKey !== null && state.caps.has(capKey)) {
    return emptyReply(state.caps.get(capKey), 1);
  }
  return new Promise(resolve => {
    clearPortIdle(state);
    const entry = {packet, resolve, settled: false, timer: null};
    entry.timer = setTimeout(() => {
      if (entry.settled) return;
      entry.settled = true;
      verifyNextV1 = true;
      resolve(emptyReply("retry", 0));
      teardownPort(state, "retry");
    }, timeoutMs);
    entry.timer?.unref?.();
    state.pending.push(entry);
    try {
      state.port.postMessage(packet);
    } catch {
      teardownPort(state);
    }
  });
}

export async function native(packet) {
  return (await nativeReply(packet)).status;
}

// Reuse activePortState when idle (or warm it up for the immediately following clip)
// to save 100-150ms Python cold-start; fall back to an independent short-lived port
// whenever activePortState has an in-flight request to avoid head-of-line blocking.
export function pingHost({timeoutMs = PING_TIMEOUT_MS} = {}) {
  const packet = {v: 1, op: "ping"};
  const budget = Number.isFinite(timeoutMs) && timeoutMs > 0 ? Math.round(timeoutMs) : PING_TIMEOUT_MS;
  if (typeof chrome.runtime.connectNative === "function") {
    const busy = Boolean(
      activePortState &&
      !activePortState.closed &&
      activePortState.connector === chrome.runtime.connectNative &&
      activePortState.pending.length > 0
    );
    if (!busy) {
      let state;
      try {
        state = ensurePort();
      } catch {
        return Promise.resolve("offline");
      }
      return new Promise(resolve => {
        clearPortIdle(state);
        const entry = {
          packet,
          settled: false,
          timer: null,
          resolve(reply) {
            if (reply.status === "blocked") teardownPort(state);
            resolve(reply.status);
          },
        };
        entry.timer = setTimeout(() => {
          if (entry.settled) return;
          entry.settled = true;
          teardownPort(state);
          resolve("offline");
        }, budget);
        entry.timer?.unref?.();
        state.pending.push(entry);
        try {
          state.port.postMessage(packet);
        } catch {
          teardownPort(state);
        }
      });
    }
    return new Promise(resolve => {
      let settled = false;
      let port = null;
      let timer = null;
      const finish = status => {
        if (settled) return;
        settled = true;
        if (timer !== null) {
          clearTimeout(timer);
          timer = null;
        }
        try { port?.disconnect?.(); } catch { /* Already closed. */ }
        resolve(status);
      };
      timer = setTimeout(() => finish("offline"), budget);
      timer?.unref?.();
      try {
        port = chrome.runtime.connectNative(host);
        port.onMessage.addListener(msg => finish(normalizeReply(packet, msg).status));
        port.onDisconnect.addListener(() => finish("offline"));
        port.postMessage(packet);
      } catch {
        finish("offline");
      }
    });
  }
  return new Promise(resolve => {
    let settled = false;
    let timer = null;
    const finish = status => {
      if (settled) return;
      settled = true;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      resolve(status);
    };
    timer = setTimeout(() => finish("offline"), budget);
    timer?.unref?.();
    Promise.resolve()
      .then(() => chrome.runtime.sendNativeMessage(host, packet))
      .then(result => finish(normalizeReply(packet, result).status))
      .catch(() => finish("offline"));
  });
}

function expectedAutoMode({visibleOnly = false, richCapture = false}) {
  return richCapture ? "bookmark_rich" : (visibleOnly ? "bookmark_visible" : "bookmark");
}

function digestText(text) {
  let h1 = 0x811c9dc5;
  let h2 = 0x01000193;
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 0x01000193);
    h2 = Math.imul(h2 ^ ((c << 7) | (c >>> 9)), 0x85ebca6b);
  }
  return (h1 >>> 0).toString(16).padStart(8, "0") + (h2 >>> 0).toString(16).padStart(8, "0");
}

function canonicalTags(tags) {
  return [...(Array.isArray(tags) ? tags : [])].sort();
}

function canonicalV2(packet) {
  return JSON.stringify({
    scope: packet.scope || "card",
    main: [packet.main?.id || "", packet.main?.handle || "", packet.main?.author_name || "",
      packet.main?.text || "", packet.main?.expanded !== false],
    quote: packet.quote
      ? [packet.quote.id || "", packet.quote.url || "", packet.quote.handle || "",
         packet.quote.author_name || "", packet.quote.text || ""]
      : null,
    replies: (packet.replies || []).map(r => [r.id || "", r.url || "", r.handle || "", r.author_name || "", r.text || ""]),
    comments: (packet.comments || []).map(c => [c.id || "", c.url || "", c.handle || "", c.author_name || "", c.text || ""]),
    media: (packet.media || []).map(m => [m.owner || "", m.role || "", m.url || ""]),
    has_video: packet.has_video === true,
    truncated: packet.truncated === true,
    note: packet.note || "",
    tags: canonicalTags(packet.tags),
  });
}

function canonicalV3(packet) {
  return JSON.stringify({
    title: packet.title || "",
    author: packet.author || "",
    published_at: packet.published_at || "",
    blocks: (packet.blocks || []).map(b =>
      b.type === "figure"
        ? ["figure", b.ref, b.alt || ""]
        : [b.type, b.level || 0, b.language || "", b.text || ""]
    ),
    media: (packet.media || []).map(m =>
      m.role === "chart"
        ? [m.ordinal, m.role, m.alt || "", m.png_b64 || ""]
        : [m.ordinal, m.role, m.alt || "", m.url || ""]
    ),
    comments: (packet.comments || []).map(c =>
      [c.id || "", c.author_name || "", c.handle || "", c.url || "", c.text || ""]
    ),
    unavailable: (packet.unavailable || []).map(u => [u.ordinal, u.reason || ""]),
    has_video: packet.has_video === true,
    truncated: packet.truncated === true,
    note: packet.note || "",
    tags: canonicalTags(packet.tags),
  });
}

function richKey(packet) {
  const id = packet.url.split("/").pop();
  return `${id}:${digestText(canonicalV2(packet))}`;
}

// Never expose note/text/blocks/media/comments/ticket in feedback, toast, badge, or queue listing.
function safeItemMeta(row) {
  const p = row?.packet || {};
  return {
    id: row.id,
    rev: row.rev || 1,
    title: typeof p.title === "string" ? p.title.slice(0, 160) : "",
    mode: typeof p.mode === "string" ? p.mode : "",
    url: typeof p.url === "string" ? p.url : "",
  };
}

function buildFeedback(row, reply, at = Date.now()) {
  const meta = safeItemMeta(row);
  return {
    id: meta.id,
    rev: meta.rev,
    status: reply.status,
    savedAs: reply.savedAs || defaultSavedAsForMode(meta.mode),
    queuedCapture: Boolean(reply.queuedCapture),
    imagesSaved: safeNonNegInt(reply.imagesSaved),
    imagesFailed: safeNonNegInt(reply.imagesFailed),
    title: meta.title,
    mode: meta.mode,
    url: meta.url,
    at,
  };
}

const blockedDraftStatuses = new Set([
  "blocked", "removed", "tags", "too_long", "empty", "unsupported",
]);

function pruneDrafts(draftsObj) {
  const next = {...(draftsObj && typeof draftsObj === "object" ? draftsObj : {})};
  const keys = Object.keys(next);
  if (keys.length <= MAX_DRAFTS) return next;
  // Prefer keeping blocked drafts when trimming oldest entries.
  keys.sort((a, b) => {
    const ba = next[a]?.blocked ? 1 : 0;
    const bb = next[b]?.blocked ? 1 : 0;
    if (ba !== bb) return ba - bb;
    return (next[a]?.at || 0) - (next[b]?.at || 0);
  });
  for (const dropKey of keys.slice(0, keys.length - MAX_DRAFTS)) {
    delete next[dropKey];
  }
  return next;
}

function buildDraft(row, at = Date.now()) {
  const p = row?.packet || {};
  const note = typeof p.note === "string" ? p.note : "";
  const tags = Array.isArray(p.tags)
    ? p.tags.filter(t => typeof t === "string" && t).slice(0, 5).map(t => t.slice(0, 40))
    : [];
  if (!note && !tags.length) return null;
  return {
    id: row.id,
    rev: row.rev || 1,
    url: typeof p.url === "string" ? p.url : "",
    mode: typeof p.mode === "string" ? p.mode : "",
    title: typeof p.title === "string" ? p.title.slice(0, 300) : "",
    note: note.slice(0, 2000),
    tags,
    blocked: false,
    status: "",
    at,
  };
}

export async function getBlockedDraft(url, mode = "") {
  await isolated;
  if (typeof url !== "string" || !url) return null;
  const {drafts = {}} = await storage.get(["drafts"]);
  if (!drafts || typeof drafts !== "object") return null;
  const norm = raw => {
    try {
      const u = new URL(raw);
      u.hash = "";
      return `${u.origin}${u.pathname.replace(/\/+$/, "") || "/"}${u.search}`;
    } catch {
      return raw;
    }
  };
  const target = norm(url);
  const candidates = Object.values(drafts).filter(
    d => d && d.blocked === true && typeof d.url === "string" && norm(d.url) === target
  );
  if (!candidates.length) return null;
  candidates.sort((a, b) => {
    const ma = mode && a.mode === mode ? 1 : 0;
    const mb = mode && b.mode === mode ? 1 : 0;
    if (ma !== mb) return mb - ma;
    return (b.at || 0) - (a.at || 0);
  });
  return candidates[0];
}

export function clearDraft(id) {
  if (typeof id !== "string" || !id) return Promise.resolve({status: "not_found"});
  return atomic(async () => {
    const {drafts = {}} = await storage.get(["drafts"]);
    if (!drafts || typeof drafts !== "object" || !(id in drafts)) {
      return {status: "not_found"};
    }
    const next = {...drafts};
    delete next[id];
    await storage.set({drafts: next});
    return {status: "cleared", id};
  });
}

function storeFeedback(existingMap, entry) {
  const next = {...(existingMap && typeof existingMap === "object" ? existingMap : {})};
  next[entry.id] = entry;
  const keys = Object.keys(next);
  if (keys.length > FEEDBACK_HISTORY_LIMIT) {
    keys.sort((a, b) => (next[b]?.at || 0) - (next[a]?.at || 0));
    for (const staleKey of keys.slice(FEEDBACK_HISTORY_LIMIT)) {
      delete next[staleKey];
    }
  }
  return next;
}

function cacheRecentFeedback(key, snapshot) {
  if (recentFeedbacks.has(key)) recentFeedbacks.delete(key);
  recentFeedbacks.set(key, snapshot);
  while (recentFeedbacks.size > RECENT_FEEDBACK_CACHE_LIMIT) {
    const oldest = recentFeedbacks.keys().next().value;
    recentFeedbacks.delete(oldest);
  }
}

function resolveFeedbackWaiters(snapshot) {
  const key = `${snapshot.id}:${snapshot.rev}`;
  cacheRecentFeedback(key, snapshot);
  const list = feedbackWaiters.get(key);
  if (!list) return;
  feedbackWaiters.delete(key);
  for (const w of list) w(snapshot);
}

function cancelFeedbackWaiters(id, rev) {
  const key = `${id}:${rev || 1}`;
  recentFeedbacks.delete(key);
  const list = feedbackWaiters.get(key);
  if (!list) return;
  feedbackWaiters.delete(key);
  for (const w of list) w(null);
}

export function waitForFeedback(id, rev = 1, timeoutMs = 12_000) {
  if (!id) return Promise.resolve(null);
  const key = `${id}:${rev || 1}`;
  if (recentFeedbacks.has(key)) {
    return Promise.resolve(recentFeedbacks.get(key));
  }
  return new Promise(resolve => {
    let settled = false;
    let timer = null;
    const finish = value => {
      if (settled) return;
      settled = true;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
      const list = feedbackWaiters.get(key);
      if (list) {
        const rest = list.filter(fn => fn !== finish);
        if (rest.length) feedbackWaiters.set(key, rest);
        else feedbackWaiters.delete(key);
      }
      resolve(value);
    };
    const list = feedbackWaiters.get(key) || [];
    list.push(finish);
    feedbackWaiters.set(key, list);
    timer = setTimeout(() => finish(null), timeoutMs);
    timer?.unref?.();
  });
}

function formatSuccessTitle(last, locale = DEFAULT_LOCALE) {
  if (!last) return t(locale, "action.defaultTitle");
  const mode = last.savedAs || last.mode || "";
  if (last.status === "exists") return t(locale, "action.exists");
  if (last.status === "annotated") return t(locale, "action.annotated");
  if (last.status === "kept") return t(locale, "action.kept");
  if (last.status === "file_registered") return t(locale, "action.file_registered");
  if (mode === "video_ingest") {
    const kind = collectorLabelFor(last.url || "", locale) || t(locale, "badge.video");
    return last.queuedCapture
      ? t(locale, "action.videoQueued", {kind})
      : t(locale, "action.videoSaved", {kind});
  }
  if (mode === "page_rich" && last.imagesSaved > 0) {
    return t(locale, "action.pageSavedImages", {saved: last.imagesSaved});
  }
  if (last.status === "excerpt") return t(locale, "action.excerpt");
  if (last.status === "linked") return t(locale, "action.linked");
  if (last.status === "updated") return t(locale, "action.updated");
  return t(locale, "action.saved");
}

function clearBadgeTimer() {
  if (badgeTimer !== null) {
    clearTimeout(badgeTimer);
    badgeTimer = null;
  }
}

async function setActionTitle(title) {
  if (typeof chrome.action?.setTitle === "function") {
    await chrome.action.setTitle({title});
  }
}

// Paused items retain their original consent. A mode change must not release
// previously queued public requests or a catch-up batch without its switch.
function canSend(row, {enabled, catchUp, visibleOnly = false, richCapture = false}) {
  const needsCatchUp = Boolean(row.requiresCatchUp || row.batchID);
  return !row.auto || (enabled && (!needsCatchUp || catchUp) &&
    row.packet.mode === expectedAutoMode({visibleOnly, richCapture}));
}

async function badge() {
  const state = await storage.get([
    "queue", "last", "badgeClearAt", "enabled", "catchUp", "visibleOnly", "richCapture", "retryAt", "ui_language",
  ]);
  const {queue = [], last, badgeClearAt = 0, retryAt = 0} = state;
  const locale = normalizeLocale(state.ui_language);
  const pendingRows = queue.filter(row => canSend(row, state));
  const pending = pendingRows.length;
  const hasUpgrade = pendingRows.some(row => row.lastStatus === "upgrade_required");
  const hasProtocolError = pendingRows.some(row => row.lastStatus === "protocol_error");
  const issue = hasUpgrade || hasProtocolError || attention.has(last?.status);
  const now = Date.now();

  clearBadgeTimer();
  let text = "";
  let color = "#27795C";
  let title = t(locale, "action.defaultTitle");
  let keepBadgeAlarm = false;

  if (pending > 0) {
    text = pending > 99 ? "99+" : String(pending);
    color = issue ? "#AA5822" : "#27795C";
    if (hasUpgrade) title = t(locale, "action.pendingUpgrade", {count: pending});
    else if (hasProtocolError) title = t(locale, "action.pendingProtocolError", {count: pending});
    else if (last?.status === "offline") title = t(locale, "action.pendingOffline", {count: pending});
    else if (last?.status === "not_ready") title = t(locale, "action.pendingNotReady", {count: pending});
    else title = t(locale, "action.pending", {count: pending});
    if (badgeClearAt) await storage.remove("badgeClearAt");
  } else if (issue) {
    text = "!";
    color = "#AA5822";
    const reason = titleStatusLabel(last?.status, locale);
    title = t(locale, "action.attention", {reason});
    if (badgeClearAt) await storage.remove("badgeClearAt");
  } else if (last && Number.isFinite(badgeClearAt) && badgeClearAt > now) {
    text = "✓";
    color = "#27795C";
    title = formatSuccessTitle(last, locale);
    keepBadgeAlarm = true;
    badgeTimer = setTimeout(() => {
      badgeTimer = null;
      badge().catch(() => {});
    }, badgeClearAt - now);
    badgeTimer?.unref?.();
  } else {
    text = "";
    color = "#27795C";
    title = t(locale, "action.defaultTitle");
    if (badgeClearAt) await storage.remove("badgeClearAt");
  }

  await chrome.action.setBadgeBackgroundColor({color});
  await chrome.action.setBadgeText({text});
  await setActionTitle(title);

  if (keepBadgeAlarm) {
    await chrome.alarms.create(badgeAlarm, {when: badgeClearAt});
  } else {
    await chrome.alarms.clear(badgeAlarm);
  }

  const schedulable = pendingRows.filter(row => !row.protocolError);
  if (!schedulable.length) {
    await chrome.alarms.clear(clock);
    return;
  }
  const nextAt = Math.min(...schedulable.map(row => Math.max(retryAt || 0, row.upgradeRetryAt || 0)));
  if (nextAt > now + 60000) {
    await chrome.alarms.clear(clock);
    await chrome.alarms.create(clock, {delayInMinutes: Math.max(1, Math.ceil((nextAt - now) / 60000))});
  } else {
    await armAlarm();
  }
}

export function reconcileBadge() {
  return atomic(() => badge());
}

async function armAlarm() {
  if (!await chrome.alarms.get(clock)) {
    await chrome.alarms.create(clock, {periodInMinutes: 1});
  }
}

function safeQueueItem(row, state) {
  const sendable = canSend(row, state);
  const status = row.lastStatus ||
    (row.protocolError ? "protocol_error" : (!sendable ? "paused" : "pending"));
  return {
    id: row.id,
    rev: row.rev || 1,
    mode: typeof row.packet?.mode === "string" ? row.packet.mode : "",
    url: typeof row.packet?.url === "string" ? row.packet.url : "",
    title: typeof row.packet?.title === "string" ? row.packet.title.slice(0, 120) : "",
    auto: Boolean(row.auto),
    paused: !sendable,
    status,
    retryAt: row.upgradeRetryAt || state.retryAt || 0,
    protocolError: Boolean(row.protocolError),
    queuedAt: row.queuedAt || 0,
  };
}

export async function listQueue() {
  await isolated;
  const state = await storage.get(["queue", "enabled", "visibleOnly", "richCapture", "catchUp", "retryAt"]);
  const {queue = []} = state;
  return queue.slice(0, QUEUE_LIST_LIMIT).map(row => safeQueueItem(row, state));
}

export async function overview() {
  await isolated;
  const state = await storage.get([
    "queue", "enabled", "visibleOnly", "richCapture", "catchUp",
    "last", "lastFeedback", "feedbacks", "badgeClearAt", "retryAt", "batch", "batchQueue",
  ]);
  const {
    queue = [], enabled = false, visibleOnly = false, richCapture = false,
    catchUp = false, last, lastFeedback = null, feedbacks = {},
    badgeClearAt = 0, batch, batchQueue = [],
  } = state;
  const sendable = queue.filter(row => canSend(row, {enabled, catchUp, visibleOnly, richCapture}));
  const paused = queue.length - sendable.length;
  const hasUpgradeRequired = sendable.some(row => row.lastStatus === "upgrade_required");
  if (badgeClearAt > 0 && Date.now() >= badgeClearAt) {
    reconcileBadge().catch(() => {});
  }
  return {
    enabled, visibleOnly, richCapture, catchUp, last, lastFeedback, feedbacks,
    pending: sendable.length, paused, batch,
    batchQueueCount: batchQueue.length,
    hasUpgradeRequired,
    queueItems: queue.slice(0, QUEUE_LIST_LIMIT).map(row => safeQueueItem(row, state)),
  };
}

export function record(status) {
  return atomic(async () => {
    const now = Date.now();
    const update = {last: {status, at: now}};
    if (!attention.has(status) && terminal.has(status)) {
      update.badgeClearAt = now + BADGE_CLEAR_MS;
    } else {
      await storage.remove("badgeClearAt");
    }
    await storage.set(update);
    await badge();
    return {status};
  });
}

// Only a fresh install can start this exchange. An interrupted reply can be
// replayed for the same installation. A user's later choice always wins.
export function installBookmarks(fresh = false) {
  return atomic(async () => {
    let {setupDelivery: delivery, enabled} = await storage.get(["setupDelivery", "enabled"]);
    if (!delivery) {
      if (!fresh || enabled !== undefined) return;
      delivery = crypto.randomUUID();
      await storage.set({setupDelivery: delivery});
    }
    if (enabled === undefined) {
      const claim = await native({v: 1, op: "claim_bookmarks", delivery});
      if (["offline", "retry", "not_ready"].includes(claim)) return;
      if (claim !== "enable_visible_bookmarks") return storage.remove("setupDelivery");
      await storage.set({enabled: true, visibleOnly: true, richCapture: false, catchUp: true, ticket: crypto.randomUUID()});
    }
    const state = await storage.get(["enabled", "visibleOnly", "richCapture", "catchUp", "ticket"]);
    if (state.enabled && state.visibleOnly && !state.richCapture && state.catchUp && state.ticket) {
      const reply = await native({v: 1, op: "confirm_bookmarks", delivery});
      if (["offline", "retry", "not_ready"].includes(reply)) return;
    }
    await storage.remove("setupDelivery");
  });
}

export function switchSync(enabled, visibleOnly, catchUp, richCapture = false) {
  const rich = richCapture === true;
  const visible = !rich && visibleOnly === true;
  return atomic(async () => {
    await storage.remove("setupDelivery");
    await storage.set({enabled, visibleOnly: visible, richCapture: rich, catchUp: enabled && catchUp,
      ticket: enabled ? crypto.randomUUID() : ""});
    await chrome.storage.session.remove("received");
    await chrome.storage.session.remove("richReceived");
    await chrome.storage.session.remove("waitingText");
    if (enabled) await armAlarm();
    await badge();
    return {enabled};
  }).then(state => {
    if (enabled) drain(true);
    return state;
  });
}

function sameQueuedPacket(existing, incoming) {
  if (existing.mode !== incoming.mode || existing.url !== incoming.url) return false;
  if (incoming.v === 2) return canonicalV2(existing) === canonicalV2(incoming);
  if (incoming.v === 3) return canonicalV3(existing) === canonicalV3(incoming);
  if (incoming.v === 4) {
    return (existing.title || "") === (incoming.title || "") &&
      (existing.cover_preview_url || "") === (incoming.cover_preview_url || "") &&
      (existing.note || "") === (incoming.note || "") &&
      JSON.stringify(canonicalTags(existing.tags)) === JSON.stringify(canonicalTags(incoming.tags));
  }
  return (existing.title || "") === (incoming.title || "") &&
    (existing.text || "") === (incoming.text || "") &&
    (existing.note || "") === (incoming.note || "") &&
    JSON.stringify(canonicalTags(existing.tags)) === JSON.stringify(canonicalTags(incoming.tags));
}

export function enqueue(items, {ticket, batch = false, detailEnrich = false, sourceDraftId = ""} = {}) {
  const checked = items.map(payload);
  const prepared = checked.filter(item => item.packet);
  const rejected = checked.length - prepared.length;
  if (!prepared.length) return record(checked[0].error);
  const cleanSourceDraftId = (!ticket && typeof sourceDraftId === "string" && sourceDraftId.trim())
    ? sourceDraftId.trim().slice(0, 80)
    : "";
  return atomic(async () => {
    const state = await storage.get([
      "queue", "drafts", "enabled", "catchUp", "visibleOnly", "richCapture", "ticket", "batch", "batchQueue",
    ]);
    const {queue = [], drafts = {}, enabled, catchUp, visibleOnly = false, richCapture = false,
      ticket: current, batch: existingBatch, batchQueue = []} = state;
    let nextDrafts = drafts && typeof drafts === "object" ? {...drafts} : {};
    let draftsChanged = false;
    const expected = expectedAutoMode({visibleOnly, richCapture});
    if (ticket !== undefined && (!enabled || !current || ticket !== current ||
        ((batch || detailEnrich) && !catchUp) ||
        items.some(item => item.mode !== expected))) {
      return {status: "paused"};
    }
    const automaticBatch = batch && ticket !== undefined;
    const {received = [], richReceived = [], waitingText = []} = ticket !== undefined
      ? await chrome.storage.session.get(["received", "richReceived", "waitingText"]) : {};
    const batchID = batch ? crypto.randomUUID() : null;
    const requiresCatchUp = Boolean(batch || detailEnrich);
    let added = 0;
    let upgraded = 0;
    let matchedQueued = null;
    const queuedItems = [];
    const now = Date.now();
    for (const {packet} of prepared) {
      const id = packet.url.split("/").pop();
      const hasBody = typeof packet.text === "string" && packet.text.trim().length > 0;
      const needsBody = waitingText.includes(id);
      if (packet.v === 2 && packet.mode === "bookmark_rich" && ticket !== undefined) {
        if (richReceived.includes(richKey(packet))) continue;
      } else if (automaticBatch && received.includes(id) &&
          !(packet.mode === "bookmark_visible" && hasBody && needsBody)) {
        continue;
      }
      if (packet.mode === "bookmark_visible") {
        const matchIdx = queue.findIndex(row =>
          row.packet.mode === packet.mode && row.packet.url === packet.url &&
          canSend(row, {enabled, catchUp, visibleOnly, richCapture}));
        if (matchIdx >= 0) {
          const existingHasBody = typeof queue[matchIdx].packet.text === "string" &&
            queue[matchIdx].packet.text.trim().length > 0;
          if (!existingHasBody && hasBody) {
            const nextRow = {
              ...queue[matchIdx],
              packet,
              id: queue[matchIdx].id,
              rev: (queue[matchIdx].rev || 1) + 1,
              lastStatus: undefined,
              protocolError: false,
              queuedAt: now,
            };
            queue[matchIdx] = nextRow;
            recentFeedbacks.delete(`${nextRow.id}:${nextRow.rev}`);
            queuedItems.push(safeItemMeta(nextRow));
            upgraded++;
          } else {
            matchedQueued = queue[matchIdx];
          }
          continue;
        }
      } else if (packet.mode.startsWith("bookmark")) {
        const existingRow = queue.find(row =>
          row.packet.mode === packet.mode && row.packet.url === packet.url &&
          (packet.v !== 2 || richKey(row.packet) === richKey(packet)) &&
          canSend(row, {enabled, catchUp, visibleOnly, richCapture}));
        if (existingRow) {
          matchedQueued = existingRow;
          continue;
        }
      } else {
        const existingRow = queue.find(row => sameQueuedPacket(row.packet, packet));
        if (existingRow) {
          matchedQueued = existingRow;
          continue;
        }
      }
      const nextRow = {
        id: crypto.randomUUID(),
        rev: 1,
        packet,
        auto: !!ticket,
        batchID,
        requiresCatchUp,
        ...(cleanSourceDraftId ? {sourceDraftId: cleanSourceDraftId} : {}),
        queuedAt: now,
      };
      queue.push(nextRow);
      recentFeedbacks.delete(`${nextRow.id}:${nextRow.rev}`);
      if (!ticket) {
        const draft = buildDraft(nextRow, now);
        if (draft) {
          nextDrafts[draft.id] = draft;
          draftsChanged = true;
        }
      }
      queuedItems.push(safeItemMeta(nextRow));
      added++;
    }
    if (!added && !upgraded && !rejected) {
      if (matchedQueued) {
        const meta = safeItemMeta(matchedQueued);
        return {
          status: "already_queued",
          count: 0,
          item: meta,
          items: [meta],
          pendingStatus: matchedQueued.lastStatus || (matchedQueued.protocolError ? "protocol_error" : "pending"),
        };
      }
      return {status: "exists", count: 0};
    }
    if (queue.length > 500 || new TextEncoder().encode(JSON.stringify(queue)).length > 7_500_000) {
      await storage.remove("badgeClearAt");
      await storage.set({last: {status: "queue_full", at: Date.now()}});
      await badge();
      return {status: "queue_full"};
    }
    // Arm before committing to avoid losing a wake-up on service worker termination.
    await armAlarm();
    const update = {queue};
    if (draftsChanged) update.drafts = pruneDrafts(nextDrafts);
    if (batch && (added > 0 || rejected > 0)) {
      const nextBatch = {
        id: batchID, total: added, done: 0, partial: 0, rejected,
        skipped: Math.max(0, prepared.length - added - upgraded),
      };
      const hasActiveBatch = existingBatch &&
        queue.some(row => row.batchID === existingBatch.id && canSend(row, state));
      if (hasActiveBatch) {
        if (added > 0) update.batchQueue = [...batchQueue, nextBatch];
      } else {
        update.batch = nextBatch;
      }
    }
    await storage.set(update);
    await badge();
    return {
      status: "queued",
      count: added + upgraded,
      items: queuedItems,
      ...(queuedItems.length === 1 ? {item: queuedItems[0]} : {}),
    };
  }).then(result => {
    if (result.status === "queued") drain(!ticket);
    return result;
  });
}

export function retryItem(id) {
  if (typeof id !== "string" || !id) return Promise.resolve({status: "not_found"});
  return atomic(async () => {
    const state = await storage.get(["queue", "enabled", "visibleOnly", "richCapture", "catchUp"]);
    const {queue = []} = state;
    const row = queue.find(item => item.id === id);
    if (!row) return {status: "not_found"};
    if (!canSend(row, state)) return {status: "paused"};
    const nextQueue = queue.map(item =>
      item.id === id
        ? {
            ...item,
            lastStatus: undefined,
            protocolError: false,
            upgradeRetryAt: 0,
            forceRetry: true,
          }
        : item
    );
    await storage.set({queue: nextQueue, retryAt: 0, failures: 0});
    await badge();
    return {status: "queued", id};
  }).then(res => {
    if (res.status === "queued") drain(false);
    return res;
  });
}

export function discardItem(id) {
  if (typeof id !== "string" || !id) return Promise.resolve({status: "not_found"});
  return atomic(async () => {
    const state = await storage.get([
      "queue", "drafts", "batch", "batchQueue", "last", "enabled", "visibleOnly", "richCapture", "catchUp",
    ]);
    const {queue = [], drafts = {}, batch, batchQueue = [], last} = state;
    const target = queue.find(item => item.id === id);
    if (!target) return {status: "not_found"};
    const nextQueue = queue.filter(item => item.id !== id);
    const update = {queue: nextQueue};
    if (drafts && typeof drafts === "object" && id in drafts) {
      const nextDrafts = {...drafts};
      delete nextDrafts[id];
      update.drafts = nextDrafts;
    }
    if (target.batchID && batch?.id === target.batchID) {
      const stillInBatch = nextQueue.some(item => item.batchID === target.batchID);
      if (!stillInBatch && batchQueue.length) {
        const [promoted, ...rest] = batchQueue;
        update.batch = promoted;
        update.batchQueue = rest;
      } else if (!stillInBatch) {
        update.batch = null;
      } else {
        update.batch = {...batch, total: Math.max(batch.done, (batch.total || 0) - 1)};
      }
    } else if (target.batchID && batchQueue.some(b => b.id === target.batchID)) {
      update.batchQueue = batchQueue
        .map(b => b.id === target.batchID
          ? {...b, total: Math.max(b.done, (b.total || 0) - 1)}
          : b)
        .filter(b => nextQueue.some(item => item.batchID === b.id));
    }
    const hasAttentionQueued = nextQueue.some(item =>
      canSend(item, state) &&
      ["upgrade_required", "protocol_error", "offline", "not_ready", "retry"].includes(item.lastStatus)
    );
    const lastMatchesDiscarded = last?.id && last.id === id;
    const lastIsQueueError = ["upgrade_required", "protocol_error", "offline", "not_ready", "retry"].includes(last?.status);
    if (lastMatchesDiscarded || (lastIsQueueError && !hasAttentionQueued)) {
      await storage.remove("badgeClearAt");
      update.last = null;
    }
    await storage.set(update);
    await badge();
    cancelFeedbackWaiters(target.id, target.rev);
    return {status: "discarded", id};
  });
}

async function maybeProbeV4Receipt() {
  if (typeof chrome.runtime.connectNative !== "function") return null;
  let portState;
  try {
    portState = ensurePort();
  } catch {
    return emptyReply("offline", 0);
  }
  if (!portState || portState.closed || portState.v4ReceiptAttempted) {
    return null;
  }
  const cap = await nativeReply({v: 1, op: "capabilities", target: "v4_receipt"});
  if (["offline", "retry", "not_ready"].includes(cap.status)) {
    return cap;
  }
  if (activePortState === portState && !portState.closed) {
    portState.v4ReceiptAttempted = true;
  }
  return null;
}

function packetForActivePort(packet) {
  if (packet.v !== 4 &&
      activePortState &&
      !activePortState.closed &&
      activePortState.caps.get("v4_receipt") === "v4_receipt") {
    return {...packet, v: 4};
  }
  return packet;
}

function stillSendable(row) {
  return atomic(async () => {
    const state = await storage.get(["queue", "enabled", "visibleOnly", "richCapture", "catchUp"]);
    const liveRow = (state.queue || []).find(item => item.id === row.id);
    return Boolean(liveRow && (liveRow.rev || 1) === (row.rev || 1) && canSend(liveRow, state));
  });
}

function capabilityMatchesPacket(capStatus, packet) {
  if (!packet) return false;
  if (capStatus === "v4_video") return packet.v === 4;
  if (capStatus === "v3_social") return packet.v <= 3;
  if (capStatus === "v3") {
    return packet.v === 2 || (packet.v === 3 && !packet.comments?.length && packet.has_video !== true);
  }
  if (capStatus === "v2") return packet.v === 2;
  return false;
}

function clearUpgradeBackoffFor(capStatus) {
  return atomic(async () => {
    const {queue = []} = await storage.get(["queue"]);
    let changed = false;
    const nextQueue = queue.map(item => {
      if ((item.upgradeRetryAt || item.upgradeFailures || item.lastStatus === "upgrade_required") &&
          capabilityMatchesPacket(capStatus, item.packet)) {
        changed = true;
        return {
          ...item,
          upgradeRetryAt: 0,
          upgradeFailures: 0,
          ...(item.lastStatus === "upgrade_required" ? {lastStatus: undefined} : {}),
        };
      }
      return item;
    });
    if (changed) await storage.set({queue: nextQueue});
  });
}

async function deliver(force) {
  const skippedIncompatible = new Set();
  while (true) {
    const selected = await atomic(async () => {
      const state = await storage.get(["queue", "enabled", "retryAt", "last", "visibleOnly", "richCapture", "catchUp"]);
      const {queue = [], retryAt = 0, last} = state;
      const now = Date.now();
      const next = queue.find(item => {
        if (skippedIncompatible.has(item.id) || !canSend(item, state)) return false;
        if (force || item.forceRetry) return true;
        if (item.protocolError) return false;
        if ((item.upgradeRetryAt || 0) > now) return false;
        return !(retryAt > now);
      });
      if (!next) {
        await badge();
        return null;
      }
      if (next.forceRetry) {
        const cleaned = queue.map(item =>
          item.id === next.id ? {...item, forceRetry: false} : item
        );
        await storage.set({queue: cleaned});
      }
      await armAlarm();
      return {row: next, reverifyV1: verifyNextV1 || last?.status === "retry"};
    });
    if (!selected) return;
    const {row, reverifyV1} = selected;
    // Do not hold the queue while launching the host. More tabs can enqueue.
    // Negotiate capability before sending v2/v3/v4 packets so older hosts
    // never reject and drop queued rich snapshots or video ingests.
    let reply;
    const shortLinkHosts = extraShortLinkHosts();
    let needsShortV1 = false;
    if (row.packet.v === 1 && typeof row.packet.url === "string") {
      try {
        const h = new URL(row.packet.url).hostname.toLowerCase().replace(/\.$/, "");
        needsShortV1 = shortLinkHosts.has(h);
      } catch { needsShortV1 = false; }
    }
    if (row.packet.v === 4) {
      const cap = await nativeReply({v: 1, op: "capabilities", target: "v4_video"});
      if (cap.status === "v4_video") {
        await clearUpgradeBackoffFor("v4_video");
        const receiptBlock = await maybeProbeV4Receipt();
        if (receiptBlock) {
          reply = receiptBlock;
        } else {
          if (!(await stillSendable(row))) continue;
          reply = await nativeReply(row.packet);
        }
      } else if (["offline", "retry", "not_ready"].includes(cap.status)) {
        reply = cap;
      } else {
        // NEVER silently downgrade video_ingest to page_rich or link.
        reply = emptyReply("upgrade_required", 1);
      }
    } else if (row.packet.v === 2 || row.packet.v === 3 || needsShortV1) {
      const needsSocial = needsShortV1 || (row.packet.v === 3 &&
        (Boolean(row.packet.comments?.length) || row.packet.has_video === true));
      const probe = needsSocial
        ? {v: 1, op: "capabilities", target: "v3_social"}
        : row.packet.v === 3
          ? {v: 1, op: "capabilities", target: "v3"}
          : {v: 1, op: "capabilities"};
      const expectedCap = needsSocial ? "v3_social" : (row.packet.v === 3 ? "v3" : "v2");
      const cap = await nativeReply(probe);
      if (cap.status === expectedCap) {
        await clearUpgradeBackoffFor(expectedCap);
        const receiptBlock = await maybeProbeV4Receipt();
        if (receiptBlock) {
          reply = receiptBlock;
        } else {
          // Re-check queue presence, revision, and live consent after async capability probes.
          if (!(await stillSendable(row))) continue;
          reply = await nativeReply(packetForActivePort(row.packet));
        }
      } else if (
        cap.status === "blocked" ||
        (needsSocial && (cap.status === "v2" || cap.status === "v3")) ||
        (row.packet.v === 3 && cap.status === "v2")
      ) {
        reply = emptyReply("upgrade_required", 1);
      } else {
        reply = cap;
      }
    } else if (reverifyV1 && typeof chrome.runtime.connectNative === "function") {
      // After a mid-session retry (or worker restart with last=retry), verify the
      // fresh port handshake before sending a plain v1 save so a revoked origin
      // stays durable as retry instead of being deleted as terminal blocked.
      const probeReply = await nativeReply({v: 1, op: "ping"});
      if (probeReply.status !== "ready") {
        if (probeReply.status === "blocked" && activePortState) teardownPort(activePortState);
        verifyNextV1 = true;
        reply = emptyReply(probeReply.status === "blocked" ? "retry" : probeReply.status, 1);
      } else {
        verifyNextV1 = false;
        const receiptBlock = await maybeProbeV4Receipt();
        if (receiptBlock) {
          reply = receiptBlock;
        } else {
          if (!(await stillSendable(row))) continue;
          reply = await nativeReply(packetForActivePort(row.packet));
        }
      }
    } else {
      const receiptBlock = await maybeProbeV4Receipt();
      if (receiptBlock) {
        reply = receiptBlock;
      } else {
        if (!(await stillSendable(row))) continue;
        reply = await nativeReply(packetForActivePort(row.packet));
      }
    }

    const status = reply.status;
    const done = terminal.has(status);
    let superseded = false;
    let feedbackSnapshot = null;
    await atomic(async () => {
      const liveState = await storage.get([
        "queue", "drafts", "batch", "batchQueue", "enabled", "visibleOnly", "richCapture",
        "catchUp", "failures", "feedbacks",
      ]);
      const {queue = [], drafts = {}, batch, batchQueue = [], catchUp, failures = 0, feedbacks = {}} = liveState;
      const liveRow = queue.find(item => item.id === row.id);
      if (!liveRow) {
        // The row was discarded while this save was in flight; ignore the late receipt.
        superseded = true;
        await badge();
        return;
      }
      if ((liveRow.rev || 1) !== (row.rev || 1)) {
        // The row was upgraded in place while this receipt was in flight. Preserve the
        // newer revision and ignore the stale receipt so upgraded text is never dropped.
        superseded = true;
        if (done) {
          await storage.set({failures: 0, retryAt: 0});
        }
        await badge();
        return;
      }
      const now = Date.now();
      feedbackSnapshot = buildFeedback(row, reply, now);
      const update = {
        last: feedbackSnapshot,
        lastFeedback: feedbackSnapshot,
        feedbacks: storeFeedback(feedbacks, feedbackSnapshot),
      };
      if (!row.auto && drafts && typeof drafts === "object") {
        const nextDrafts = {...drafts};
        let draftsDirty = false;
        if (blockedDraftStatuses.has(status)) {
          const existingDraft = nextDrafts[row.id] || buildDraft(row, now);
          if (existingDraft) {
            nextDrafts[row.id] = {...existingDraft, blocked: true, status, at: now};
            draftsDirty = true;
          }
        } else if (done) {
          if (row.id in nextDrafts) {
            delete nextDrafts[row.id];
            draftsDirty = true;
          }
          if (row.sourceDraftId && row.sourceDraftId in nextDrafts) {
            delete nextDrafts[row.sourceDraftId];
            draftsDirty = true;
          }
        }
        if (draftsDirty) update.drafts = pruneDrafts(nextDrafts);
      }
      if (done) {
        update.queue = queue.filter(item => item.id !== row.id);
        if (catchUp && status !== "blocked" && row.packet.mode.startsWith("bookmark")) {
          // This small session-only cache avoids waking the host on every tab switch.
          const {received = [], richReceived = [], waitingText = []} =
            await chrome.storage.session.get(["received", "richReceived", "waitingText"]);
          const id = row.packet.url.split("/").pop();
          if (row.packet.v === 2 && row.packet.mode === "bookmark_rich") {
            if (["saved", "updated", "exists"].includes(status)) {
              const sig = richKey(row.packet);
              const nextRich = [sig, ...richReceived.filter(v => v !== sig)].slice(0, 150);
              await chrome.storage.session.set({richReceived: nextRich});
            }
          } else {
            const recent = [id, ...received.filter(v => v !== id)].slice(0, 100);
            const missing = waitingText.filter(v => v !== id && recent.includes(v));
            if (row.auto && row.packet.mode === "bookmark_visible" && status === "needs_content") {
              missing.push(id);
            }
            await chrome.storage.session.set({received: recent, waitingText: missing});
          }
        }
        update.failures = 0;
        update.retryAt = 0;
        const stillHasUpgrade = update.queue.some(item =>
          item.lastStatus === "upgrade_required" && canSend(item, liveState));
        if (stillHasUpgrade && !attention.has(status)) {
          update.last = {status: "upgrade_required", at: now};
          await storage.remove("badgeClearAt");
        } else if (!attention.has(status)) {
          update.badgeClearAt = now + BADGE_CLEAR_MS;
        } else {
          await storage.remove("badgeClearAt");
        }
        if (row.batchID && batch?.id === row.batchID) {
          const nextBatch = {...batch, done: batch.done + 1,
            partial: batch.partial + Number(attention.has(status))};
          const batchDone = !update.queue.some(item => item.batchID === row.batchID);
          if (batchDone && batchQueue.length) {
            const [promoted, ...rest] = batchQueue;
            update.batch = promoted;
            update.batchQueue = rest;
          } else {
            update.batch = nextBatch;
          }
        } else if (row.batchID && batchQueue.some(b => b.id === row.batchID)) {
          update.batchQueue = batchQueue.map(b => b.id === row.batchID
            ? {...b, done: b.done + 1, partial: b.partial + Number(attention.has(status))}
            : b);
        }
      } else if (status === "upgrade_required") {
        // Keep incompatible items queued with exponential backoff (2m..360m) without blocking v1.
        await storage.remove("badgeClearAt");
        update.queue = queue.map(item => {
          if (item.id !== row.id) return item;
          const nextFails = Math.min(9, (item.upgradeFailures || 0) + 1);
          const delayMin = Math.min(360, 2 ** nextFails);
          return {
            ...item,
            lastStatus: "upgrade_required",
            upgradeFailures: nextFails,
            upgradeRetryAt: now + delayMin * 60000,
          };
        });
      } else if (status === "protocol_error") {
        // Non-terminal/unexpected save reply (e.g. "ready"): stop spin-retrying and keep durable.
        await storage.remove("badgeClearAt");
        update.queue = queue.map(item =>
          item.id === row.id ? {...item, lastStatus: "protocol_error", protocolError: true} : item
        );
      } else {
        await storage.remove("badgeClearAt");
        update.queue = queue.map(item =>
          item.id === row.id ? {...item, lastStatus: status} : item
        );
        update.failures = Math.min(6, failures + 1);
        update.retryAt = now + Math.min(30, 2 ** failures) * 60000;
      }
      await storage.set(update);
      await badge();
    });
    if (feedbackSnapshot) {
      resolveFeedbackWaiters(feedbackSnapshot);
    } else if (superseded) {
      cancelFeedbackWaiters(row.id, row.rev);
    }
    if (superseded) {
      continue;
    }
    if (!done) {
      if (status === "upgrade_required" || status === "protocol_error") {
        skippedIncompatible.add(row.id);
        continue;
      }
      return;
    }
  }
}

let requested = false;
let retryNow = false;
export function drain(force = false) {
  // A click on Retry can race with the last empty or backed-off queue check.
  // Preserve the wakeup without launching a second concurrent native host.
  requested = true;
  retryNow ||= force;
  if (!running) {
    running = (async () => {
      try {
        while (requested) {
          requested = false;
          const immediate = retryNow;
          retryNow = false;
          await deliver(immediate);
        }
      } finally {
        running = null;
      }
    })();
  }
  return running;
}

chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === clock) drain();
  else if (alarm.name === badgeAlarm) reconcileBadge().catch(() => {});
});
chrome.runtime.onStartup.addListener(async () => {
  await reconcileBadge();
  await installBookmarks();
  await drain(true);
});
reconcileBadge().catch(() => {});
