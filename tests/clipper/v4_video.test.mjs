// Unit and integration tests for v4 video_ingest, YouTube built-in collector,
// readRichPage noise filtering, independent ping, badge expiry, queue controls,
// keyboard shortcut routing, and Shadow-DOM toast feedback.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {afterEach, beforeEach, test} from "node:test";
import {fileURLToPath} from "node:url";

const extensionId = "lelolfnjjhaojeebbomcagliehhmninm";
const extension = `chrome-extension://${extensionId}/`;
const local = {};
const session = {};
const delivered = [];
const alarms = new Map();
const badgeLog = [];
const titleLog = [];
const scriptCalls = [];
let status;
let dispatch;
let contextClick;
let commandListener;
let activeTab;
let scriptHandler;

function area(store) {
  return {
    async get(keys) {
      return structuredClone(Object.fromEntries([keys].flat().map(k => [k, store[k]])));
    },
    async set(update) { Object.assign(store, structuredClone(update)); },
    async remove(key) { delete store[key]; },
    async setAccessLevel() {},
  };
}

const event = {addListener() {}};
globalThis.chrome = {
  runtime: {
    id: extensionId,
    getURL: p => extension + p,
    onMessage: {addListener(fn) { dispatch = fn; }},
    onInstalled: event,
    onStartup: event,
    async sendNativeMessage(_host, message) {
      delivered.push(message);
      if (status === "offline") throw new Error("host unreachable");
      const reply = typeof status === "function" ? status(message) : status;
      return typeof reply === "object" && reply !== null ? reply : {v: 1, status: reply};
    },
  },
  tabs: {
    async query() {
      return activeTab ? [activeTab] : [];
    },
  },
  commands: {
    onCommand: {addListener(fn) { commandListener = fn; }},
  },
  storage: {local: area(local), session: area(session)},
  contextMenus: {
    onClicked: {addListener(fn) { contextClick = fn; }},
    async removeAll() {},
    create() {},
  },
  scripting: {
    async executeScript(spec) {
      scriptCalls.push(spec);
      if (scriptHandler) return scriptHandler(spec);
      return [{result: null}];
    },
  },
  action: {
    async setBadgeBackgroundColor(c) { badgeLog.push({color: c.color}); },
    async setBadgeText(t) { badgeLog.push({text: t.text}); },
    async setTitle(t) { titleLog.push(t.title); },
  },
  alarms: {
    onAlarm: event,
    get: name => alarms.has(name),
    create: (name, opts) => { alarms.set(name, opts); },
    clear: name => alarms.delete(name),
  },
};

await import("../../browser-extension/posts.js");
await import("../../browser-extension/raster.js");
await import("../../browser-extension/background.js");
const {
  cleanTitleWithCollectors,
  clipKindFor,
  collectorHintFor,
  collectorLabelFor,
  matchCollector,
  setCollectorsForTest,
} = await import("../../browser-extension/collectors.js");
const {readRichPage, readVideoMeta} = await import("../../browser-extension/capture.js");
const {allowedUrl, canonicalizeClipUrl, payload, samePageUrl} = await import("../../browser-extension/validation.js");
const {
  discardItem,
  drain,
  enqueue,
  getBlockedDraft,
  listQueue,
  overview,
  pingHost,
  reconcileBadge,
  retryItem,
  switchSync,
  waitForFeedback,
} = await import("../../browser-extension/outbox.js");

const popupSender = {id: extensionId, url: extension + "popup.html", frameId: 0};
const sendPopup = data => new Promise(resolve => dispatch(data, popupSender, resolve));

beforeEach(async () => {
  await drain();
  for (const store of [local, session]) for (const key of Object.keys(store)) delete store[key];
  delivered.length = 0;
  alarms.clear();
  badgeLog.length = 0;
  titleLog.length = 0;
  scriptCalls.length = 0;
  status = "saved";
  activeTab = null;
  scriptHandler = null;
  setCollectorsForTest();
});

afterEach(() => {
  setCollectorsForTest();
});

function makeEl(tag, attrs = {}, children = [], extra = {}) {
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    attrs,
    childNodes: [],
    style: {
      display: "block",
      visibility: "visible",
      opacity: "1",
      contentVisibility: "visible",
      fontSize: "16px",
      ...(extra.style || {}),
    },
    getAttribute: k => attrs[k] ?? null,
    matches(sel) {
      if (sel.includes("[hidden]") && "hidden" in attrs) return true;
      if (sel.includes("aria-hidden=true") && attrs["aria-hidden"] === "true") return true;
      return sel.split(",").map(s => s.trim().toLowerCase()).includes(tag.toLowerCase());
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (cur.matches?.(sel)) return cur;
        cur = cur.parentNode || null;
      }
      return null;
    },
    querySelectorAll() { return []; },
    checkVisibility: () => true,
    ...(extra.props || {}),
  };
  if (extra.rect) el.getBoundingClientRect = () => extra.rect;
  for (const c of children) {
    if (typeof c === "string") el.childNodes.push({nodeType: 3, nodeValue: c, parentNode: el});
    else { c.parentNode = el; el.childNodes.push(c); }
  }
  return el;
}

test("built-in YouTube collector routes watch/shorts/live/youtu.be to video_ingest and ignores non-video pages", () => {
  const expected = "https://www.youtube.com/watch?v=dQw4w9WgXcQ";
  for (const raw of [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s&si=shareToken",
    "https://m.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123",
    "https://youtube.com/shorts/dQw4w9WgXcQ?feature=share",
    "https://www.youtube.com/live/dQw4w9WgXcQ?si=xyz",
    "https://youtu.be/dQw4w9WgXcQ?t=99",
  ]) {
    assert.equal(clipKindFor(raw), "video_ingest", raw);
    assert.equal(collectorLabelFor(raw), "YouTube 视频", raw);
    assert.ok(collectorHintFor(raw).length > 5, raw);
    assert.equal(canonicalizeClipUrl(raw), expected, raw);
    assert.equal(cleanTitleWithCollectors("Awesome Demo - YouTube", raw), "Awesome Demo", raw);
  }

  // Non-video YouTube pages stay regular pages.
  for (const page of [
    "https://www.youtube.com/",
    "https://www.youtube.com/@examplechannel",
    "https://www.youtube.com/results?search_query=rust",
    "https://www.youtube.com/shorts",
  ]) {
    assert.equal(matchCollector(page), null, page);
    assert.equal(clipKindFor(page), null, page);
  }

  // Unsafe credential params must NOT be laundered away by YouTube canonicalizer.
  const tainted = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&token=SECRET123";
  assert.equal(canonicalizeClipUrl(tainted), tainted);
  assert.equal(allowedUrl(tainted), false);

  // Declarative function-valued collector fields work cleanly.
  setCollectorsForTest([{
    id: "fn-video",
    hosts: ["video.example.org"],
    clipKind: u => (u.includes("/watch/") ? "video_ingest" : "page_rich"),
    label: u => (u.includes("/watch/") ? "示例视频" : "示例文章"),
    hint: u => (u.includes("/watch/") ? "视频提示" : "文章提示"),
    cleanTitle: t => t.replace(/\s*\|\s*Example$/i, ""),
    canonicalize(raw) {
      const u = new URL(raw);
      const p = u.searchParams.get("p");
      u.search = p ? `?p=${p}` : "";
      return u.toString();
    },
  }]);
  assert.equal(clipKindFor("https://video.example.org/watch/123?p=2&t=55"), "video_ingest");
  assert.equal(collectorLabelFor("https://video.example.org/watch/123"), "示例视频");
  assert.equal(collectorHintFor("https://video.example.org/watch/123"), "视频提示");
  assert.equal(canonicalizeClipUrl("https://video.example.org/watch/123?p=2&t=55"), "https://video.example.org/watch/123?p=2");
  assert.equal(cleanTitleWithCollectors("Talk | Example", "https://video.example.org/watch/123"), "Talk");
  assert.equal(clipKindFor("https://video.example.org/article/9"), "page_rich");
  assert.equal(collectorLabelFor("https://video.example.org/article/9"), "示例文章");
});

test("samePageUrl ignores playback-timestamp query drift while preserving multi-part ?p=N", () => {
  assert.equal(
    samePageUrl("https://video.example.org/v/abc?t=12", "https://video.example.org/v/abc?t=99"),
    true,
  );
  assert.equal(
    samePageUrl("https://video.example.org/v/abc?p=2&start=15", "https://video.example.org/v/abc?p=2&start=120"),
    true,
  );
  assert.equal(
    samePageUrl("https://video.example.org/v/abc?p=1&t=12", "https://video.example.org/v/abc?p=2&t=12"),
    false,
  );
  assert.equal(
    samePageUrl("https://youtu.be/dQw4w9WgXcQ?t=10", "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=80"),
    true,
  );
});

test("v4 video_ingest packet omits body fields, strips unsafe cover, and allows has_video page_rich with title", () => {
  const checked = payload({
    mode: "video_ingest",
    url: "https://youtu.be/dQw4w9WgXcQ?t=30",
    title: "Deep Dive Talk - YouTube",
    cover_preview_url: "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
    note: "Later watch",
    tags: ["systems"],
    text: "MUST_NOT_LEAK",
    blocks: [{type: "paragraph", text: "NO"}],
    media: [{ordinal: 1, role: "remote_image", url: "https://example.org/x.png"}],
    comments: [{id: "c1", text: "NO"}],
  });
  assert.ok(checked.packet);
  assert.equal(checked.packet.v, 4);
  assert.equal(checked.packet.op, "save");
  assert.equal(checked.packet.mode, "video_ingest");
  assert.equal(typeof checked.packet.delivery_id, "string");
  assert.ok(checked.packet.delivery_id.length >= 8);
  assert.equal(checked.packet.url, "https://www.youtube.com/watch?v=dQw4w9WgXcQ");
  assert.equal(checked.packet.title, "Deep Dive Talk");
  assert.equal(checked.packet.cover_preview_url, "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg");
  assert.equal(checked.packet.note, "Later watch");
  assert.deepEqual(checked.packet.tags, ["systems"]);
  assert.equal("text" in checked.packet, false);
  assert.equal("blocks" in checked.packet, false);
  assert.equal("media" in checked.packet, false);
  assert.equal("comments" in checked.packet, false);

  // Non-HTTPS, non-443 port, IPv6 loopback, or tokenized cover_preview_url is omitted without dropping the clip.
  for (const cover of [
    "http://i.ytimg.com/insecure.jpg",
    "https://cdn.example.org:8443/custom-port.jpg",
    "https://[::1]/loopback.jpg",
    "https://cdn.example.org/cover.jpg?access_token=TOPSECRET",
  ]) {
    const res = payload({
      mode: "video_ingest",
      url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
      title: "Cover Filter",
      cover_preview_url: cover,
    });
    assert.ok(res.packet, cover);
    assert.equal("cover_preview_url" in res.packet, false, cover);
  }

  // has_video: true with title + url passes page_rich validation; empty title fails empty.
  const videoRich = payload({
    mode: "page_rich",
    url: "https://example.org/clip",
    title: "Embedded Video Page",
    blocks: [],
    media: [],
    has_video: true,
  });
  assert.ok(videoRich.packet);
  assert.equal(videoRich.packet.has_video, true);
  assert.equal(videoRich.packet.title, "Embedded Video Page");

  const emptyVideoRich = payload({
    mode: "page_rich",
    url: "https://example.org/clip",
    title: "",
    blocks: [],
    media: [],
    has_video: true,
  });
  assert.deepEqual(emptyVideoRich, {error: "empty"});
});

test("readVideoMeta extracts only title and safe HTTPS og:image/twitter:image", () => {
  const prevLocation = globalThis.location;
  const prevDoc = globalThis.document;
  globalThis.location = {href: "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12"};
  globalThis.document = {
    title: "Clean Video - YouTube",
    querySelector: sel => {
      if (sel === 'meta[property="og:image"]') {
        return {getAttribute: () => "https://cdn.example.org/cover.webp"};
      }
      return null;
    },
  };
  try {
    const meta = readVideoMeta();
    assert.deepEqual(meta, {
      url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12",
      title: "Clean Video - YouTube",
      cover_preview_url: "https://cdn.example.org/cover.webp",
    });

    globalThis.document.querySelector = sel => (
      sel === 'meta[property="og:image"]' ? {getAttribute: () => "http://insecure.example.org/c.jpg"}
        : sel === 'meta[name="twitter:image"]' ? {getAttribute: () => "https://cdn.example.org:8443/c.png"}
          : null
    );
    const metaNoCover = readVideoMeta();
    assert.equal("cover_preview_url" in metaNoCover, false);
  } finally {
    globalThis.location = prevLocation;
    globalThis.document = prevDoc;
  }
});

test("readRichPage filters tiny emojis, avatars, badges, and 576x96 sticker strips BEFORE ordinal/48 cap while keeping charts", async () => {
  const emojis = Array.from({length: 50}, (_, i) =>
    makeEl("img", {src: `https://cdn.example.org/emoji_${i}.png`, class: "emoji", width: "24", height: "24"})
  );
  const avatarLargeNaturalSmallRect = makeEl(
    "img",
    {src: "https://cdn.example.org/u1.png", alt: "User"},
    [],
    {props: {naturalWidth: 400, naturalHeight: 400}, rect: {width: 36, height: 36}},
  );
  const stickerStrip = makeEl(
    "img",
    {src: "https://cdn.example.org/strip.png", width: "576", height: "96"},
  );
  const tallStrip = makeEl(
    "img",
    {src: "https://cdn.example.org/tall.png", width: "96", height: "576"},
  );
  const badgeImg = makeEl(
    "img",
    {src: "https://cdn.example.org/badges/verified.png", width: "120", height: "120"},
  );
  const realDiagrams = Array.from({length: 48}, (_, i) =>
    makeEl("img", {
      src: `https://cdn.example.org/diagram_${i + 1}.png`,
      alt: `Diagram ${i + 1}`,
      width: "800",
      height: "450",
    })
  );
  const article = makeEl("article", {}, [
    makeEl("p", {}, ["Intro"]),
    ...emojis,
    avatarLargeNaturalSmallRect,
    stickerStrip,
    tallStrip,
    badgeImg,
    ...realDiagrams,
  ]);
  const prevLocation = globalThis.location;
  const prevDoc = globalThis.document;
  const prevGcs = globalThis.getComputedStyle;
  globalThis.location = {href: "https://example.org/diagrams"};
  globalThis.getComputedStyle = el => el.style;
  globalThis.document = {
    title: "Diagrams",
    body: article,
    querySelector: () => null,
    querySelectorAll: sel => (sel === "article" ? [article] : []),
  };
  try {
    const res = await readRichPage();
    assert.equal(res.media.length, 48);
    assert.equal(res.truncated, false);
    assert.equal(res.media[0].ordinal, 1);
    assert.equal(res.media[0].url, "https://cdn.example.org/diagram_1.png");
    assert.equal(res.media[47].ordinal, 48);
    assert.equal(res.media[47].url, "https://cdn.example.org/diagram_48.png");
  } finally {
    globalThis.location = prevLocation;
    globalThis.document = prevDoc;
    globalThis.getComputedStyle = prevGcs;
  }
});

test("v4 negotiation never downgrades video_ingest on older hosts and records v4 receipts without note leakage", async () => {
  status = msg => {
    if (msg.op === "capabilities" && msg.target === "v4_video") return {v: 1, status: "v3"};
    return {v: 1, status: "saved"};
  };
  const enq = await enqueue([
    {mode: "video_ingest", url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ", title: "Hold Video", note: "PRIVATE_NOTE_1"},
    {mode: "link", url: "https://example.org/still-works", title: "Plain Link"},
  ]);
  assert.equal(enq.status, "queued");
  await drain(false);
  assert.equal(local.queue.length, 1);
  assert.equal(local.queue[0].packet.v, 4);
  assert.equal(local.queue[0].packet.mode, "video_ingest");
  assert.equal(local.queue[0].lastStatus, "upgrade_required");
  assert.equal(local.last.status, "upgrade_required");
  assert.ok(delivered.some(m => m.v === 1 && m.mode === "link"));
  assert.ok(!delivered.some(m => m.v === 3 && m.url?.includes("youtube.com")));

  // Upgraded host replies with v4_video + v4_receipt structured receipt ONLY for v === 4 packets.
  status = msg => {
    if (msg.op === "capabilities" && msg.target === "v3") return {v: 1, status: "v3"};
    if (msg.op === "capabilities" && msg.target === "v4_video") return {v: 1, status: "v4_video"};
    if (msg.op === "capabilities" && msg.target === "v4_receipt") return {v: 1, status: "v4_receipt"};
    if (msg.op === "save" && msg.v === 4 && msg.mode === "video_ingest") {
      return {
        v: 4,
        status: "saved",
        saved_as: "video_ingest",
        queued_capture: true,
        images_saved: 0,
        images_failed: 0,
      };
    }
    if (msg.op === "save" && msg.v === 4 && msg.mode === "page_rich") {
      return {
        v: 4,
        status: "saved",
        saved_as: "page_rich",
        queued_capture: false,
        images_saved: 3,
        images_failed: 1,
      };
    }
    return {v: 1, status: "saved"};
  };
  delivered.length = 0;
  await drain(true);
  assert.equal(local.queue.length, 0);
  const videoFb = local.lastFeedback;
  assert.equal(videoFb.status, "saved");
  assert.equal(videoFb.savedAs, "video_ingest");
  assert.equal(videoFb.queuedCapture, true);
  assert.equal(videoFb.title, "Hold Video");
  assert.equal("note" in videoFb, false);
  assert.ok(!JSON.stringify(local.feedbacks).includes("PRIVATE_NOTE_1"));
  assert.ok(!titleLog.join(" ").includes("PRIVATE_NOTE_1"));
  assert.equal(badgeLog.findLast(e => "text" in e)?.text, "✓");
  assert.ok(titleLog.at(-1)?.includes("YouTube 视频"));

  // Over a persistent connectNative port with v4_receipt, page_rich wraps as v: 4 over the wire
  // and records imagesSaved/imagesFailed (while keeping local.queue durable packet at v: 3).
  const prevConnect = globalThis.chrome.runtime.connectNative;
  const sentOnPort = [];
  let port;
  globalThis.chrome.runtime.connectNative = () => {
    const msgListeners = [];
    const discListeners = [];
    let closed = false;
    port = {
      onMessage: {addListener(fn) { msgListeners.push(fn); }},
      onDisconnect: {addListener(fn) { discListeners.push(fn); }},
      postMessage(msg) {
        sentOnPort.push(msg);
        const reply = status(msg);
        queueMicrotask(() => !closed && msgListeners.forEach(fn => fn(reply)));
      },
      disconnect() {
        if (closed) return;
        closed = true;
        discListeners.forEach(fn => fn());
      },
    };
    return port;
  };
  try {
    const pageEnq = await enqueue([{
      mode: "page_rich",
      url: "https://example.org/illustrated",
      title: "With Images",
      blocks: [{type: "paragraph", text: "Hello"}],
      media: [],
    }]);
    assert.equal(local.queue[0].packet.v, 3);
    await drain(true);
    const wireSave = sentOnPort.find(m => m.op === "save");
    assert.equal(wireSave.v, 4);
    assert.equal(wireSave.mode, "page_rich");
    const pageFb = (await overview()).feedbacks[pageEnq.item.id];
    assert.equal(pageFb.savedAs, "page_rich");
    assert.equal(pageFb.imagesSaved, 3);
    assert.equal(pageFb.imagesFailed, 1);

    // Mismatched saved_as or v:1 reply to a v:4 packet becomes protocol_error and stays queued.
    status = msg => {
      if (msg.op === "capabilities" && msg.target === "v4_video") return {v: 1, status: "v4_video"};
      if (msg.op === "capabilities" && msg.target === "v4_receipt") return {v: 1, status: "v4_receipt"};
      if (msg.op === "save" && msg.v === 4) {
        return {v: 4, status: "saved", saved_as: "link", queued_capture: false, images_saved: 0, images_failed: 0};
      }
      return {v: 1, status: "saved"};
    };
    const badReceipt = await enqueue([{
      mode: "video_ingest",
      url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
      title: "Bad Receipt",
    }]);
    await drain(true);
    assert.equal(local.queue.length, 1);
    assert.equal(local.queue[0].id, badReceipt.item.id);
    assert.equal(local.queue[0].protocolError, true);
    assert.equal(local.last.status, "protocol_error");
  } finally {
    port?.disconnect();
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
  }
});

test("pingHost avoids head-of-line blocking behind a stalled deliver() port and times out cleanly", async () => {
  const prevConnect = globalThis.chrome.runtime.connectNative;
  let releaseSlowSave;
  const slowSaveStarted = new Promise(resolve => {
    releaseSlowSave = resolve;
  });
  let finishSave;
  let portIndex = 0;
  const ports = [];
  globalThis.chrome.runtime.connectNative = host => {
    assert.equal(host, "app.siftark.clipper");
    const myIdx = ++portIndex;
    const msgListeners = [];
    const discListeners = [];
    let closed = false;
    const port = {
      id: myIdx,
      disconnected: false,
      onMessage: {addListener(fn) { msgListeners.push(fn); }},
      onDisconnect: {addListener(fn) { discListeners.push(fn); }},
      postMessage(msg) {
        if (msg.op === "capabilities") {
          queueMicrotask(() => !closed && msgListeners.forEach(fn => fn({v: 1, status: "v4_receipt"})));
          return;
        }
        if (msg.op === "save") {
          releaseSlowSave();
          finishSave = () => !closed && msgListeners.forEach(fn => fn({
            v: 4, status: "saved", saved_as: "link", queued_capture: false, images_saved: 0, images_failed: 0,
          }));
          return;
        }
        if (msg.op === "ping") {
          queueMicrotask(() => !closed && msgListeners.forEach(fn => fn({v: 1, status: "ready"})));
        }
      },
      disconnect() {
        if (closed) return;
        closed = true;
        port.disconnected = true;
        discListeners.forEach(fn => fn());
      },
    };
    ports.push(port);
    return port;
  };
  try {
    await enqueue([{mode: "link", url: "https://example.org/slow"}]);
    await slowSaveStarted;
    // Ping resolves immediately on a separate port while save is still blocked.
    const pingRes = await sendPopup({kind: "ping"});
    assert.equal(pingRes.status, "ready");
    assert.equal(ports.length, 2);
    assert.equal(ports[1].disconnected, true);
    finishSave();
    await drain();
    assert.equal(local.queue.length, 0);

    // Timeout path returns offline when ping port never replies.
    globalThis.chrome.runtime.connectNative = () => ({
      onMessage: {addListener() {}},
      onDisconnect: {addListener() {}},
      postMessage() {},
      disconnect() {},
    });
    assert.equal(await pingHost({timeoutMs: 30}), "offline");
  } finally {
    for (const p of ports) p.disconnect();
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
  }
});

test("badge auto-clears after badgeClearAt expiry and resets title on worker wake", async () => {
  status = "saved";
  await enqueue([{mode: "link", url: "https://example.org/badge-ok", title: "Clean Title"}]);
  await drain(true);
  assert.ok(local.badgeClearAt > Date.now());
  assert.equal(badgeLog.findLast(e => "text" in e)?.text, "✓");

  // Simulate worker waking after the 6s expiry timestamp has passed.
  local.badgeClearAt = Date.now() - 1000;
  await reconcileBadge();
  assert.equal(local.badgeClearAt, undefined);
  assert.equal(badgeLog.findLast(e => "text" in e)?.text, "");
  assert.equal(titleLog.at(-1), "收进纸燕");
});

test("duplicate unsent save returns already_queued; retryItem and discardItem only affect undelivered items", async () => {
  status = "offline";
  const first = await enqueue([{mode: "link", url: "https://example.org/dup-item", title: "Dup Link", note: "SECRET_NOTE"}]);
  await drain(false);
  assert.equal(first.status, "queued");
  const second = await enqueue([{mode: "link", url: "https://example.org/dup-item", title: "Dup Link", note: "SECRET_NOTE"}]);
  assert.equal(second.status, "already_queued");
  assert.equal(second.item.id, first.item.id);

  const items = await listQueue();
  assert.equal(items.length, 1);
  assert.equal(items[0].id, first.item.id);
  assert.equal("note" in items[0], false);
  assert.ok(!JSON.stringify(items).includes("SECRET_NOTE"));

  // retryItem unblocks and delivers cleanly.
  status = "saved";
  const retried = await retryItem(first.item.id);
  assert.equal(retried.status, "queued");
  await drain();
  assert.equal(local.queue.length, 0);

  // discardItem cannot affect already-delivered items and sends zero host deletes.
  delivered.length = 0;
  assert.deepEqual(await discardItem(first.item.id), {status: "not_found"});
  assert.equal(delivered.length, 0);

  // discardItem removes undelivered outbox items cleanly and clears stale offline/upgrade badge.
  status = msg => (msg.op === "capabilities" && msg.target === "v4_video" ? {v: 1, status: "v2"} : {v: 1, status: "saved"});
  const v = await enqueue([{mode: "video_ingest", url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ", title: "Drop Me"}]);
  await drain(false);
  assert.equal(local.last.status, "upgrade_required");
  assert.deepEqual(await discardItem(v.item.id), {status: "discarded", id: v.item.id});
  assert.equal(local.queue.length, 0);
  assert.equal((await overview()).hasUpgradeRequired, false);
  assert.equal(badgeLog.findLast(e => "text" in e)?.text, "");

  status = "offline";
  const off = await enqueue([{mode: "link", url: "https://example.org/offline-drop"}]);
  await drain(false);
  assert.equal(local.last.status, "offline");
  assert.deepEqual(await discardItem(off.item.id), {status: "discarded", id: off.item.id});
  assert.equal(local.last, null);
  assert.equal(badgeLog.findLast(e => "text" in e)?.text, "");
});

test("discarding a row mid-probe aborts v1 send, ignoring late receipts, and waitForFeedback catches fast replies", async () => {
  const prevConnect = globalThis.chrome.runtime.connectNative;
  let releaseCap;
  let capStartedResolve;
  const capStarted = new Promise(resolve => { capStartedResolve = resolve; });
  let saveCalls = 0;
  let port;
  globalThis.chrome.runtime.connectNative = () => {
    const msgListeners = [];
    const discListeners = [];
    let closed = false;
    port = {
      onMessage: {addListener(fn) { msgListeners.push(fn); }},
      onDisconnect: {addListener(fn) { discListeners.push(fn); }},
      postMessage(msg) {
        if (msg.op === "capabilities" && msg.target === "v4_receipt") {
          capStartedResolve();
          releaseCap = () => !closed && msgListeners.forEach(fn => fn({v: 1, status: "blocked"}));
          return;
        }
        if (msg.op === "save") {
          saveCalls++;
          queueMicrotask(() => !closed && msgListeners.forEach(fn => fn({v: 1, status: "saved"})));
        }
      },
      disconnect() {
        if (closed) return;
        closed = true;
        discListeners.forEach(fn => fn());
      },
    };
    return port;
  };
  try {
    const item = await enqueue([{mode: "link", url: "https://example.org/discard-mid-probe"}]);
    await capStarted;
    assert.deepEqual(await discardItem(item.item.id), {status: "discarded", id: item.item.id});
    releaseCap();
    await drain();
    assert.equal(saveCalls, 0);
    assert.equal(local.last ?? null, null);
  } finally {
    port?.disconnect();
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
  }

  // Late receipt for an already-discarded item in flight must not overwrite local.last/badge.
  let releaseSave;
  let saveStartedResolve;
  const saveStarted = new Promise(resolve => { saveStartedResolve = resolve; });
  const prevSend = globalThis.chrome.runtime.sendNativeMessage;
  globalThis.chrome.runtime.sendNativeMessage = async (_host, msg) => {
    if (msg.op === "save") {
      saveStartedResolve();
      await new Promise(resolve => { releaseSave = resolve; });
      return {v: 1, status: "saved"};
    }
    return {v: 1, status: "saved"};
  };
  try {
    const item = await enqueue([{mode: "link", url: "https://example.org/discard-in-flight"}]);
    await saveStarted;
    assert.deepEqual(await discardItem(item.item.id), {status: "discarded", id: item.item.id});
    releaseSave();
    await drain();
    assert.equal(local.last ?? null, null);
    assert.equal(local.lastFeedback, undefined);
    assert.equal(badgeLog.findLast(e => "text" in e)?.text, "");
  } finally {
    globalThis.chrome.runtime.sendNativeMessage = prevSend;
  }

  // Fast receipt already settled before waitForFeedback() is called is returned immediately.
  status = "saved";
  const fast = await enqueue([{mode: "link", url: "https://example.org/fast-receipt"}]);
  await drain();
  const cachedFb = await waitForFeedback(fast.item.id, fast.item.rev, 50);
  assert.ok(cachedFb);
  assert.equal(cachedFb.status, "saved");
  assert.equal(cachedFb.id, fast.item.id);
});

test("link_only collectors never invoke readRichPage or raster.js on context menu or shortcut", async () => {
  setCollectorsForTest([{
    id: "only-link",
    hosts: ["feed.example.org"],
    clipKind: "link_only",
    label: "示例链接",
    cleanTitle: t => t.replace(/\s*-\s*Feed$/i, ""),
  }]);
  scriptHandler = spec => {
    if (spec.func === readRichPage || spec.files?.includes("raster.js")) {
      throw new Error("readRichPage/raster.js must never run on link_only URLs");
    }
    return [{result: null}];
  };
  activeTab = {id: 55, url: "https://feed.example.org/explore", title: "Explore - Feed", incognito: false};
  await commandListener("clip-current-page");
  await drain();
  assert.ok(!scriptCalls.some(c => c.func === readRichPage));
  assert.ok(!scriptCalls.some(c => c.files?.includes("raster.js")));
  assert.ok(delivered.some(m => m.v === 1 && m.mode === "link" && m.title === "Explore"));

  delivered.length = 0;
  await contextClick(
    {menuItemId: "page", frameId: 0, editable: false, pageUrl: "https://feed.example.org/explore"},
    activeTab,
  );
  await drain();
  assert.ok(delivered.some(m => m.v === 1 && m.mode === "link"));
});

test("context menu and keyboard shortcut route YouTube videos to readVideoMeta + v4 + Shadow-DOM toast", async () => {
  status = msg => {
    if (msg.op === "capabilities" && msg.target === "v3") return {v: 1, status: "v3"};
    if (msg.op === "capabilities" && msg.target === "v4_video") return {v: 1, status: "v4_video"};
    if (msg.op === "capabilities" && msg.target === "v4_receipt") return {v: 1, status: "v4_receipt"};
    if (msg.op === "save" && msg.mode === "video_ingest") {
      return {v: 4, status: "saved", saved_as: "video_ingest", queued_capture: true, images_saved: 0, images_failed: 0};
    }
    return {v: 1, status: "saved"};
  };
  scriptHandler = spec => {
    if (spec.func === readVideoMeta) {
      return [{result: {
        url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=77",
        title: "Shortcut Video - YouTube",
        cover_preview_url: "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
      }}];
    }
    if (spec.func === readRichPage || spec.files?.includes("raster.js")) {
      throw new Error("readRichPage/raster.js must never run on video_ingest URLs");
    }
    return [{result: null}];
  };

  activeTab = {id: 42, url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12", title: "Shortcut Video - YouTube", incognito: false};
  await commandListener("clip-current-page");
  await drain();
  assert.ok(scriptCalls.some(c => c.func === readVideoMeta));
  assert.ok(!scriptCalls.some(c => c.func === readRichPage));
  assert.ok(!scriptCalls.some(c => c.files?.includes("raster.js")));
  assert.ok(scriptCalls.some(c => c.args?.[0]?.tone === "saving"));
  const goodToast = scriptCalls.find(c => c.args?.[0]?.tone === "good");
  assert.ok(goodToast?.args?.[0]?.message.includes("YouTube 视频"));
  assert.equal(goodToast.args[0].expectedOrigin, "https://www.youtube.com");
  assert.equal(goodToast.args[0].expectedPath, "/watch");
  assert.equal("sub" in goodToast.args[0], false);
  assert.ok(delivered.some(m => m.v === 4 && m.mode === "video_ingest" && m.title === "Shortcut Video"));

  // Context menu on video URL also uses readVideoMeta, never readRichPage.
  scriptCalls.length = 0;
  delivered.length = 0;
  await contextClick(
    {menuItemId: "page", frameId: 0, editable: false, pageUrl: "https://youtu.be/dQw4w9WgXcQ?t=5"},
    activeTab,
  );
  await drain();
  assert.ok(scriptCalls.some(c => c.func === readVideoMeta));
  assert.ok(!scriptCalls.some(c => c.func === readRichPage));
  assert.ok(delivered.some(m => m.v === 4 && m.mode === "video_ingest"));
});

test("R2-B4: delayed blocked receipt preserves persisted draft for popup reopen without leaking into feedbacks/toast", async () => {
  // Simulate popup submitting a manual clip while offline/delayed.
  let releaseSave;
  let saveStartedResolve;
  const saveStarted = new Promise(resolve => { saveStartedResolve = resolve; });
  const prevSend = globalThis.chrome.runtime.sendNativeMessage;
  let callNum = 0;
  globalThis.chrome.runtime.sendNativeMessage = async (_host, msg) => {
    delivered.push(msg);
    if (msg.op === "save") {
      callNum++;
      if (callNum === 1) {
        saveStartedResolve();
        await new Promise(resolve => { releaseSave = resolve; });
        return {v: 4, status: "blocked", saved_as: "video_ingest", queued_capture: false, images_saved: 0, images_failed: 0};
      }
      return {v: 4, status: "saved", saved_as: "video_ingest", queued_capture: true, images_saved: 0, images_failed: 0};
    }
    return {v: 1, status: msg.target === "v4_video" ? "v4_video" : "v4_receipt"};
  };
  try {
    const url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ";
    const fullTags = Array.from({length: 5}, (_, i) => `t${i}_${"x".repeat(37)}`);
    assert.ok(fullTags.every(t => t.length === 40));
    const enq = await enqueue([{
      mode: "video_ingest",
      url,
      title: "Draft Video",
      note: "PRIVATE_DRAFT_NOTE",
      tags: fullTags,
    }]);
    assert.equal(enq.status, "queued");
    await saveStarted;
    // Delayed blocked receipt arrives after popup has already closed.
    releaseSave();
    await drain();
    assert.equal(local.queue.length, 0);
    assert.equal(local.last.status, "blocked");
    // Feedback, queue listing, and action title NEVER contain note/tags.
    assert.ok(!JSON.stringify(local.feedbacks).includes("PRIVATE_DRAFT_NOTE"));
    assert.ok(!JSON.stringify(local.feedbacks).includes(fullTags[0]));
    assert.ok(!titleLog.join(" ").includes("PRIVATE_DRAFT_NOTE"));

    // An independent shortcut/context-menu clip succeeding on the same URL+mode
    // MUST NOT delete the unrelated blocked manual draft!
    scriptHandler = spec => {
      if (spec.func === readVideoMeta) {
        return [{result: {url, title: "Draft Video - YouTube"}}];
      }
      return [{result: null}];
    };
    activeTab = {id: 77, url, title: "Draft Video - YouTube", incognito: false};
    await commandListener("clip-current-page");
    await drain();
    const afterShortcut = await sendPopup({kind: "getBlockedDraft", url});
    assert.ok(afterShortcut?.draft);
    assert.equal(afterShortcut.draft.id, enq.item.id);
    assert.equal(afterShortcut.draft.blocked, true);
    assert.equal(afterShortcut.draft.note, "PRIVATE_DRAFT_NOTE");
    assert.deepEqual(afterShortcut.draft.tags, fullTags);
    assert.equal(afterShortcut.draft.mode, "video_ingest");

    // Reopening popup passes sourceDraftId on resubmission; sourceDraftId never hits wire packet/overview.
    delivered.length = 0;
    const resub = await sendPopup({
      kind: "save",
      clip: {
        mode: "video_ingest",
        url,
        title: "Draft Video",
        note: "UPDATED_NOTE",
        tags: [fullTags[0]],
      },
      sourceDraftId: afterShortcut.draft.id,
    });
    assert.equal(resub.status, "queued");
    assert.ok(!("sourceDraftId" in (await listQueue())[0]));
    await drain();
    const wireSave = delivered.find(m => m.op === "save");
    assert.equal("sourceDraftId" in wireSave, false);
    assert.equal(await getBlockedDraft(url), null);
    assert.deepEqual(local.drafts, {});

    // Explicit discard also removes the queued draft cleanly.
    status = "offline";
    globalThis.chrome.runtime.sendNativeMessage = async () => { throw new Error("offline"); };
    const off = await enqueue([{
      mode: "link",
      url: "https://example.org/discard-draft",
      note: "TEMP_NOTE",
      tags: ["tmp"],
    }]);
    await drain(false);
    assert.ok(local.drafts[off.item.id]);
    await discardItem(off.item.id);
    assert.equal(local.drafts[off.item.id], undefined);
  } finally {
    globalThis.chrome.runtime.sendNativeMessage = prevSend;
  }
});

test("R2-B5: v4 needs_content dequeues without blocking next clip and keeps bookmark_visible waitingText", async () => {
  const prevConnect = globalThis.chrome.runtime.connectNative;
  const ports = [];
  globalThis.chrome.runtime.connectNative = () => {
    const msgListeners = [];
    const discListeners = [];
    let closed = false;
    const port = {
      onMessage: {addListener(fn) { msgListeners.push(fn); }},
      onDisconnect: {addListener(fn) { discListeners.push(fn); }},
      postMessage(msg) {
        delivered.push(msg);
        let reply = {v: 1, status: "saved"};
        if (msg.op === "capabilities") {
          reply = {v: 1, status: msg.target === "v3_social" ? "v3_social" : "v4_receipt"};
        } else if (msg.op === "save" && msg.v === 4 && msg.mode === "page_rich") {
          reply = {
            v: 4, status: "needs_content", saved_as: "page_rich",
            queued_capture: false, images_saved: 0, images_failed: 0,
          };
        } else if (msg.op === "save" && msg.v === 4 && msg.mode === "link") {
          reply = {
            v: 4, status: "saved", saved_as: "link",
            queued_capture: false, images_saved: 0, images_failed: 0,
          };
        } else if (msg.op === "save" && msg.v === 4 && msg.mode === "bookmark_visible") {
          reply = {
            v: 4, status: "needs_content", saved_as: "post_rich",
            queued_capture: false, images_saved: 0, images_failed: 0,
          };
        }
        queueMicrotask(() => !closed && msgListeners.forEach(fn => fn(reply)));
      },
      disconnect() {
        if (closed) return;
        closed = true;
        discListeners.forEach(fn => fn());
      },
    };
    ports.push(port);
    return port;
  };
  try {
    // (a) has_video empty-body page_rich returning v4 needs_content dequeues cleanly and unblocks next clip.
    await enqueue([
      {mode: "page_rich", url: "https://example.org/empty-video", title: "Empty Video", blocks: [], media: [], has_video: true},
      {mode: "link", url: "https://example.org/next-clip", title: "Next Clip"},
    ]);
    await drain(true);
    assert.equal(local.queue.length, 0);
    assert.equal(local.failures || 0, 0);
    assert.ok(delivered.some(m => m.op === "save" && m.v === 4 && m.mode === "link"));
    assert.equal(local.last.status, "saved");

    // (b) Auto bookmark_visible returning v4 needs_content retains post ID in session.waitingText.
    await switchSync(true, true, true, false);
    const {ticket} = local;
    await enqueue([{mode: "bookmark_visible", url: "https://x.com/alice/status/555123", text: ""}], {ticket, batch: true});
    await drain(true);
    assert.equal(local.queue.length, 0);
    assert.ok(Array.isArray(session.waitingText) && session.waitingText.includes("555123"));
  } finally {
    for (const p of ports) p.disconnect();
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
  }
});

test("manifest commands and popup static hygiene checks", () => {
  const here = path.dirname(fileURLToPath(import.meta.url));
  const extDir = path.resolve(here, "../../browser-extension");
  const manifest = JSON.parse(fs.readFileSync(path.join(extDir, "manifest.json"), "utf8"));
  assert.ok(manifest.commands?.["clip-current-page"]);
  assert.equal(manifest.commands["clip-current-page"].suggested_key.default, "Alt+Shift+S");

  const popupHtml = fs.readFileSync(path.join(extDir, "popup.html"), "utf8");
  assert.match(popupHtml, /id="auto-section"[^>]*hidden/);
  assert.match(popupHtml, /id="kind-badge"/);
  assert.match(popupHtml, /id="feedback-card"/);
  assert.match(popupHtml, /id="queue-panel"/);

  const popupJs = fs.readFileSync(path.join(extDir, "popup.js"), "utf8");
  assert.ok(!popupJs.includes("innerHTML"));
  assert.match(popupJs, /chosen === "video"/);
  assert.match(popupJs, /readVideoMeta/);
  assert.match(popupJs, /already_queued/);
  assert.match(popupJs, /restrictedPageErrorRe/);
  assert.match(popupJs, /clipKind === "link_only"/);
  assert.match(popupJs, /restoreDraftIfEmpty/);
  assert.match(popupJs, /restorePersistedBlockedDraft\(canonicalUrl\)/);
  assert.match(popupJs, /sourceDraftId:\s*draftToClear/);
});
