import {extraShortLinkHosts} from "./collectors.js";
import {HOST_NAME} from "./host_config.js";
import {payload} from "./validation.js";

const host = HOST_NAME;
const clock = "deliver-clips";
const storage = chrome.storage.local;
const terminal = new Set(["saved", "updated", "exists", "kept", "linked", "excerpt",
  "annotated", "file_registered", "needs_content", "removed", "blocked"]);
const attention = new Set(["blocked", "needs_content", "removed", "queue_full",
  "too_long", "empty", "unsupported", "not_ready", "retry", "offline",
  "upgrade_required", "protocol_error"]);
const opAllowedStatuses = {
  ping: new Set(["ready", "not_ready", "retry", "blocked"]),
  capabilities: new Set(["v2", "v3", "v3_social", "blocked", "not_ready", "retry"]),
  claim_bookmarks: new Set(["enable_visible_bookmarks", "no_setup", "not_ready", "retry", "blocked"]),
  confirm_bookmarks: new Set(["confirmed", "no_setup", "not_ready", "retry", "blocked"]),
  save: new Set([...terminal, "not_ready", "retry"]),
};

// No content script may read other pages' clips or notes.
const isolated = storage.setAccessLevel({accessLevel: "TRUSTED_CONTEXTS"});
let changes = Promise.resolve();
let running;
function atomic(operation) {
  const result = changes.then(() => isolated).then(operation);
  changes = result.catch(() => {});
  return result;
}

const PORT_IDLE_MS = 15_000;
const cacheableCaps = new Set(["v2", "v3", "v3_social"]);
let activePortState = null;
let verifyNextV1 = false;

function normalizeReply(packet, result) {
  const allowed = opAllowedStatuses[packet?.op];
  if (result?.v === 1 && allowed?.has(result.status)) {
    return result.status;
  }
  if (result?.v === 1 && packet?.op === "save") {
    return "protocol_error";
  }
  return "offline";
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

function teardownPort(state) {
  if (!state || state.closed) return;
  state.closed = true;
  clearPortIdle(state);
  state.caps.clear();
  if (activePortState === state) activePortState = null;
  const waiting = state.pending.splice(0);
  try { state.port.disconnect?.(); } catch { /* Already disconnected. */ }
  for (const entry of waiting) entry.resolve("offline");
}

function ensurePort() {
  if (activePortState && !activePortState.closed) return activePortState;
  const port = chrome.runtime.connectNative(host);
  const state = {port, pending: [], caps: new Map(), idleTimer: null, closed: false};
  port.onMessage.addListener(msg => {
    if (state.closed) return;
    const entry = state.pending.shift();
    if (!entry) return;
    const reply = normalizeReply(entry.packet, msg);
    const capKey = capabilityCacheKey(entry.packet);
    if (capKey !== null && cacheableCaps.has(reply)) {
      state.caps.set(capKey, reply);
    }
    if (state.pending.length === 0) schedulePortIdle(state);
    entry.resolve(reply);
    if (reply === "retry") {
      verifyNextV1 = true;
      teardownPort(state);
    }
  });
  port.onDisconnect.addListener(() => teardownPort(state));
  activePortState = state;
  return state;
}

export async function native(packet) {
  if (typeof chrome.runtime.connectNative !== "function") {
    if (activePortState) teardownPort(activePortState);
    try {
      const result = await chrome.runtime.sendNativeMessage(host, packet);
      return normalizeReply(packet, result);
    } catch { /* Browser offline or host not linked. The pending item is durable. */ }
    return "offline";
  }
  let state;
  try {
    state = ensurePort();
  } catch {
    return "offline";
  }
  const capKey = capabilityCacheKey(packet);
  if (capKey !== null && state.caps.has(capKey)) {
    return state.caps.get(capKey);
  }
  return new Promise(resolve => {
    clearPortIdle(state);
    state.pending.push({packet, resolve});
    try {
      state.port.postMessage(packet);
    } catch {
      teardownPort(state);
    }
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
        : [b.type, b.level || 0, b.text || ""]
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

// Paused items retain their original consent. A mode change must not release
// previously queued public requests or a catch-up batch without its switch.
function canSend(row, {enabled, catchUp, visibleOnly = false, richCapture = false}) {
  const needsCatchUp = Boolean(row.requiresCatchUp || row.batchID);
  return !row.auto || (enabled && (!needsCatchUp || catchUp) &&
    row.packet.mode === expectedAutoMode({visibleOnly, richCapture}));
}

async function badge() {
  const state = await storage.get(["queue", "last", "enabled", "catchUp", "visibleOnly", "richCapture", "retryAt"]);
  const {queue = [], last, retryAt = 0} = state;
  const pendingRows = queue.filter(row => canSend(row, state));
  const pending = pendingRows.length;
  const hasUpgrade = pendingRows.some(row => row.lastStatus === "upgrade_required");
  const hasProtocolError = pendingRows.some(row => row.lastStatus === "protocol_error");
  const issue = hasUpgrade || hasProtocolError || attention.has(last?.status);
  const text = pending ? String(pending) : (issue ? "!" : (last ? "✓" : ""));
  await chrome.action.setBadgeBackgroundColor({color: issue ? "#AA5822" : "#27795C"});
  await chrome.action.setBadgeText({text});
  const schedulable = pendingRows.filter(row => !row.protocolError);
  if (!schedulable.length) {
    await chrome.alarms.clear(clock);
    return;
  }
  const now = Date.now();
  const nextAt = Math.min(...schedulable.map(row => Math.max(retryAt || 0, row.upgradeRetryAt || 0)));
  if (nextAt > now + 60000) {
    await chrome.alarms.clear(clock);
    await chrome.alarms.create(clock, {delayInMinutes: Math.max(1, Math.ceil((nextAt - now) / 60000))});
  } else {
    await armAlarm();
  }
}

async function armAlarm() {
  if (!await chrome.alarms.get(clock)) {
    await chrome.alarms.create(clock, {periodInMinutes: 1});
  }
}

export async function overview() {
  await isolated;
  const state = await storage.get([
    "queue", "enabled", "visibleOnly", "richCapture", "catchUp", "last", "batch", "batchQueue",
  ]);
  const {queue = [], enabled = false, visibleOnly = false, richCapture = false,
    catchUp = false, last, batch, batchQueue = []} = state;
  const sendable = queue.filter(row => canSend(row, {enabled, catchUp, visibleOnly, richCapture}));
  const paused = queue.length - sendable.length;
  const hasUpgradeRequired = sendable.some(row => row.lastStatus === "upgrade_required");
  return {
    enabled, visibleOnly, richCapture, catchUp, last,
    pending: sendable.length, paused, batch,
    batchQueueCount: batchQueue.length,
    hasUpgradeRequired,
  };
}

export function record(status) {
  return atomic(async () => {
    await storage.set({last: {status, at: Date.now()}});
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
  return (existing.title || "") === (incoming.title || "") &&
    (existing.text || "") === (incoming.text || "") &&
    (existing.note || "") === (incoming.note || "") &&
    JSON.stringify(canonicalTags(existing.tags)) === JSON.stringify(canonicalTags(incoming.tags));
}

export function enqueue(items, {ticket, batch = false, detailEnrich = false} = {}) {
  const checked = items.map(payload);
  const prepared = checked.filter(item => item.packet);
  const rejected = checked.length - prepared.length;
  if (!prepared.length) return record(checked[0].error);
  return atomic(async () => {
    const state = await storage.get([
      "queue", "enabled", "catchUp", "visibleOnly", "richCapture", "ticket", "batch", "batchQueue",
    ]);
    const {queue = [], enabled, catchUp, visibleOnly = false, richCapture = false,
      ticket: current, batch: existingBatch, batchQueue = []} = state;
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
            queue[matchIdx] = {
              ...queue[matchIdx],
              packet,
              id: queue[matchIdx].id,
              rev: (queue[matchIdx].rev || 1) + 1,
              lastStatus: undefined,
              protocolError: false,
            };
            upgraded++;
          }
          continue;
        }
      } else if (packet.mode.startsWith("bookmark")) {
        if (queue.some(row =>
          row.packet.mode === packet.mode && row.packet.url === packet.url &&
          (packet.v !== 2 || richKey(row.packet) === richKey(packet)) &&
          canSend(row, {enabled, catchUp, visibleOnly, richCapture}))) {
          continue;
        }
      } else if (queue.some(row => sameQueuedPacket(row.packet, packet))) {
        continue;
      }
      queue.push({id: crypto.randomUUID(), rev: 1, packet, auto: !!ticket, batchID, requiresCatchUp});
      added++;
    }
    if (!added && !upgraded && !rejected) return {status: "exists", count: 0};
    if (queue.length > 500 || new TextEncoder().encode(JSON.stringify(queue)).length > 7_500_000) {
      await storage.set({last: {status: "queue_full", at: Date.now()}});
      await badge();
      return {status: "queue_full"};
    }
    // Arm before committing to avoid losing a wake-up on service worker termination.
    await armAlarm();
    const update = {queue};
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
    return {status: "queued", count: added + upgraded};
  }).then(result => {
    if (result.status === "queued") drain(!ticket);
    return result;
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
        if (force) return true;
        if (item.protocolError) return false;
        if ((item.upgradeRetryAt || 0) > now) return false;
        return !(retryAt > now);
      });
      if (!next) {
        await badge();
        return null;
      }
      await armAlarm();
      return {row: next, reverifyV1: verifyNextV1 || last?.status === "retry"};
    });
    if (!selected) return;
    const {row, reverifyV1} = selected;
    // Do not hold the queue while launching the host. More tabs can enqueue.
    // Negotiate v2/v3 capability before sending structured packets so older hosts
    // never reject and drop queued rich snapshots.
    let status;
    const shortLinkHosts = extraShortLinkHosts();
    let needsShortV1 = false;
    if (row.packet.v === 1 && typeof row.packet.url === "string") {
      try {
        const h = new URL(row.packet.url).hostname.toLowerCase().replace(/\.$/, "");
        needsShortV1 = shortLinkHosts.has(h);
      } catch { needsShortV1 = false; }
    }
    if (row.packet.v === 2 || row.packet.v === 3 || needsShortV1) {
      const needsSocial = needsShortV1 || (row.packet.v === 3 &&
        (Boolean(row.packet.comments?.length) || row.packet.has_video === true));
      const probe = needsSocial
        ? {v: 1, op: "capabilities", target: "v3_social"}
        : row.packet.v === 3
          ? {v: 1, op: "capabilities", target: "v3"}
          : {v: 1, op: "capabilities"};
      const expectedCap = needsSocial ? "v3_social" : (row.packet.v === 3 ? "v3" : "v2");
      const cap = await native(probe);
      if (cap === expectedCap) {
        // Re-check queue presence, revision, and live consent after the async capability round-trip.
        const stillAllowed = await atomic(async () => {
          const state = await storage.get(["queue", "enabled", "visibleOnly", "richCapture", "catchUp"]);
          const liveRow = (state.queue || []).find(item => item.id === row.id);
          return Boolean(liveRow && (liveRow.rev || 1) === (row.rev || 1) && canSend(liveRow, state));
        });
        if (!stillAllowed) continue;
        status = await native(row.packet);
      } else if (
        cap === "blocked" ||
        (needsSocial && (cap === "v2" || cap === "v3")) ||
        (row.packet.v === 3 && cap === "v2")
      ) status = "upgrade_required";
      else status = cap;
    } else if (reverifyV1 && typeof chrome.runtime.connectNative === "function") {
      // After a mid-session retry (or worker restart with last=retry), verify the
      // fresh port handshake before sending a plain v1 save so a revoked origin
      // stays durable as retry instead of being deleted as terminal blocked.
      const probeStatus = await native({v: 1, op: "ping"});
      if (probeStatus !== "ready") {
        if (probeStatus === "blocked" && activePortState) teardownPort(activePortState);
        verifyNextV1 = true;
        status = probeStatus === "blocked" ? "retry" : probeStatus;
      } else {
        verifyNextV1 = false;
        const stillAllowed = await atomic(async () => {
          const state = await storage.get(["queue", "enabled", "visibleOnly", "richCapture", "catchUp"]);
          const liveRow = (state.queue || []).find(item => item.id === row.id);
          return Boolean(liveRow && (liveRow.rev || 1) === (row.rev || 1) && canSend(liveRow, state));
        });
        if (!stillAllowed) continue;
        status = await native(row.packet);
      }
    } else {
      status = await native(row.packet);
    }
    const done = terminal.has(status);
    let superseded = false;
    await atomic(async () => {
      const liveState = await storage.get([
        "queue", "batch", "batchQueue", "enabled", "visibleOnly", "richCapture", "catchUp", "failures",
      ]);
      const {queue = [], batch, batchQueue = [], catchUp, failures = 0} = liveState;
      const liveRow = queue.find(item => item.id === row.id);
      if (liveRow && (liveRow.rev || 1) !== (row.rev || 1)) {
        // The row was upgraded in place while this receipt was in flight. Preserve the
        // newer revision and ignore the stale receipt so upgraded text is never dropped.
        superseded = true;
        if (done) {
          await storage.set({failures: 0, retryAt: 0});
        }
        await badge();
        return;
      }
      const update = {last: {status, at: Date.now()}};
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
          update.last = {status: "upgrade_required", at: Date.now()};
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
        update.queue = queue.map(item => {
          if (item.id !== row.id) return item;
          const nextFails = Math.min(9, (item.upgradeFailures || 0) + 1);
          const delayMin = Math.min(360, 2 ** nextFails);
          return {
            ...item,
            lastStatus: "upgrade_required",
            upgradeFailures: nextFails,
            upgradeRetryAt: Date.now() + delayMin * 60000,
          };
        });
      } else if (status === "protocol_error") {
        // Non-terminal/unexpected save reply (e.g. "ready"): stop spin-retrying and keep durable.
        update.queue = queue.map(item =>
          item.id === row.id ? {...item, lastStatus: "protocol_error", protocolError: true} : item
        );
      } else {
        update.failures = Math.min(6, failures + 1);
        update.retryAt = Date.now() + Math.min(30, 2 ** failures) * 60000;
      }
      await storage.set(update);
      await badge();
    });
    if (superseded) {
      force = false;
      continue;
    }
    if (!done) {
      if (status === "upgrade_required" || status === "protocol_error") {
        skippedIncompatible.add(row.id);
        continue;
      }
      return;
    }
    force = false;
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
});
chrome.runtime.onStartup.addListener(async () => {
  await installBookmarks();
  await drain(true);
});
