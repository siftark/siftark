import {extraShortLinkHosts} from "./collectors.js";
import {HOST_NAME} from "./host_config.js";
import {payload} from "./validation.js";

const host = HOST_NAME;
const clock = "deliver-clips";
const storage = chrome.storage.local;
const terminal = new Set(["saved", "updated", "exists", "kept", "linked", "excerpt",
  "annotated", "file_registered", "needs_content", "removed", "blocked"]);
const attention = new Set(["blocked", "needs_content", "removed", "queue_full",
  "too_long", "empty", "unsupported", "not_ready", "retry", "offline", "upgrade_required"]);

// No content script may read other pages' clips or notes.
const isolated = storage.setAccessLevel({accessLevel: "TRUSTED_CONTEXTS"});
let changes = Promise.resolve();
let running;
function atomic(operation) {
  const result = changes.then(() => isolated).then(operation);
  changes = result.catch(() => {});
  return result;
}

export async function native(packet) {
  try {
    const result = await chrome.runtime.sendNativeMessage(host, packet);
    if (result?.v === 1 && ["ready", "not_ready", "retry", "no_setup", "confirmed",
      "v2", "v3", "v3_social", "enable_visible_bookmarks", ...terminal].includes(result.status)) {
      return result.status;
    }
  } catch { /* Browser offline or host not linked. The pending item is durable. */ }
  return "offline";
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

function richKey(packet) {
  const id = packet.url.split("/").pop();
  const canonical = JSON.stringify({
    scope: packet.scope || "card",
    main: [packet.main?.text || "", packet.main?.expanded !== false],
    quote: packet.quote
      ? [packet.quote.id || "", packet.quote.url || "", packet.quote.text || ""]
      : null,
    replies: (packet.replies || []).map(r => [r.id, r.text]),
    comments: (packet.comments || []).map(c => [c.id, c.text]),
    media: (packet.media || []).map(m => [m.owner, m.role, m.url]),
    has_video: packet.has_video === true,
    truncated: packet.truncated === true,
  });
  return `${id}:${digestText(canonical)}`;
}

// Paused items retain their original consent. A mode change must not release
// previously queued public requests or a catch-up batch without its switch.
function canSend(row, {enabled, catchUp, visibleOnly = false, richCapture = false}) {
  const needsCatchUp = Boolean(row.requiresCatchUp || row.batchID);
  return !row.auto || (enabled && (!needsCatchUp || catchUp) &&
    row.packet.mode === expectedAutoMode({visibleOnly, richCapture}));
}

async function badge() {
  const state = await storage.get(["queue", "last", "enabled", "catchUp", "visibleOnly", "richCapture"]);
  const {queue = [], last} = state;
  const pending = queue.filter(row => canSend(row, state)).length;
  const issue = attention.has(last?.status);
  const text = pending ? String(pending) : (issue ? "!" : (last ? "✓" : ""));
  await chrome.action.setBadgeBackgroundColor({color: issue ? "#AA5822" : "#27795C"});
  await chrome.action.setBadgeText({text});
  if (!pending) await chrome.alarms.clear(clock);
}

async function armAlarm() {
  if (!await chrome.alarms.get(clock)) {
    await chrome.alarms.create(clock, {periodInMinutes: 1});
  }
}

export async function overview() {
  await isolated;
  const {queue = [], enabled = false, visibleOnly = false, richCapture = false, catchUp = false, last, batch} =
    await storage.get(["queue", "enabled", "visibleOnly", "richCapture", "catchUp", "last", "batch"]);
  const paused = queue.filter(row => !canSend(row, {enabled, catchUp, visibleOnly, richCapture})).length;
  return {enabled, visibleOnly, richCapture, catchUp, last, pending: queue.length - paused, paused, batch};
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

export function enqueue(items, {ticket, batch = false, detailEnrich = false} = {}) {
  const checked = items.map(payload);
  const prepared = checked.filter(item => item.packet);
  const rejected = checked.length - prepared.length;
  if (!prepared.length) return record(checked[0].error);
  return atomic(async () => {
    const {queue = [], enabled, catchUp, visibleOnly = false, richCapture = false, ticket: current} =
      await storage.get(["queue", "enabled", "catchUp", "visibleOnly", "richCapture", "ticket"]);
    const expected = expectedAutoMode({visibleOnly, richCapture});
    if (ticket !== undefined && (!enabled || !current || ticket !== current ||
        ((batch || detailEnrich) && !catchUp) ||
        items.some(item => item.mode !== expected))) {
      return {status: "paused"};
    }
    const automaticBatch = batch && ticket !== undefined;
    const {received = [], richReceived = []} = ticket !== undefined
      ? await chrome.storage.session.get(["received", "richReceived"]) : {};
    const batchID = batch ? crypto.randomUUID() : null;
    const requiresCatchUp = Boolean(batch || detailEnrich);
    let added = 0;
    for (const {packet} of prepared) {
      if (packet.v === 2 && packet.mode === "bookmark_rich" && ticket !== undefined) {
        if (richReceived.includes(richKey(packet))) continue;
      } else if (automaticBatch && received.includes(packet.url.split("/").pop())) {
        continue;
      }
      if (packet.mode.startsWith("bookmark") && queue.some(row =>
        row.packet.mode === packet.mode && row.packet.url === packet.url &&
        (packet.v !== 2 || richKey(row.packet) === richKey(packet)) &&
        canSend(row, {enabled, catchUp, visibleOnly, richCapture}))) {
        continue;
      }
      queue.push({id: crypto.randomUUID(), packet, auto: !!ticket, batchID, requiresCatchUp});
      added++;
    }
    if (ticket !== undefined && !added && !rejected) return {status: "exists"};
    if (queue.length > 500 || new TextEncoder().encode(JSON.stringify(queue)).length > 7_500_000) {
      await storage.set({last: {status: "queue_full", at: Date.now()}});
      await badge();
      return {status: "queue_full"};
    }
    // Arm before committing to avoid losing a wake-up on service worker termination.
    await armAlarm();
    const update = {queue};
    if (batch) {
      update.batch = {id: batchID, total: added, done: 0, partial: 0, rejected,
        skipped: prepared.length - added};
    }
    await storage.set(update);
    await badge();
    return {status: "queued", count: added};
  }).then(result => {
    if (result.status === "queued") drain(!ticket);
    return result;
  });
}

async function deliver(force) {
  const skippedIncompatible = new Set();
  while (true) {
    const row = await atomic(async () => {
      const state = await storage.get(["queue", "enabled", "retryAt", "visibleOnly", "richCapture", "catchUp"]);
      const {queue = [], retryAt} = state;
      const next = queue.find(item => !skippedIncompatible.has(item.id) && canSend(item, state));
      if (!next) {
        await badge();
        return null;
      }
      await armAlarm();
      return !force && retryAt > Date.now() ? null : next;
    });
    if (!row) return;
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
        // Re-check queue presence and live consent after the async capability round-trip.
        const stillAllowed = await atomic(async () => {
          const state = await storage.get(["queue", "enabled", "visibleOnly", "richCapture", "catchUp"]);
          const liveRow = (state.queue || []).find(item => item.id === row.id);
          return Boolean(liveRow && canSend(liveRow, state));
        });
        if (!stillAllowed) continue;
        status = await native(row.packet);
      } else if (
        cap === "blocked" ||
        (needsSocial && (cap === "v2" || cap === "v3")) ||
        (row.packet.v === 3 && cap === "v2")
      ) status = "upgrade_required";
      else status = cap;
    } else {
      status = await native(row.packet);
    }
    const done = terminal.has(status);
    await atomic(async () => {
      const {queue = [], batch, catchUp, failures = 0} =
        await storage.get(["queue", "batch", "catchUp", "failures"]);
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
        if (row.batchID && batch?.id === row.batchID) {
          update.batch = {...batch, done: batch.done + 1,
            partial: batch.partial + Number(attention.has(status))};
        }
      } else if (status === "upgrade_required") {
        // Keep v2 items queued without blocking later compatible v1 records.
        update.failures = 0;
        update.retryAt = 0;
      } else {
        update.failures = Math.min(6, failures + 1);
        update.retryAt = Date.now() + Math.min(30, 2 ** failures) * 60000;
      }
      await storage.set(update);
      await badge();
    });
    if (!done) {
      if (status === "upgrade_required") {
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
