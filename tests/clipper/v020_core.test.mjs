// Comprehensive v0.2.0 clipper-core regression and feature tests:
// lazy images, tall infographics, empty <article>, srcset preference, .katex-mathml,
// code block language, readVideoMeta coverPreview/coverUpgradeHosts/YouTube (N) prefix,
// raster computed SVG styles + <title> + blank canvas, outbox timeouts + drain(true) force
// + v4 status parity + pingHost reuse, 752 KiB graceful trimming + strict UUID + raw URL check,
// collectors CONTRACT_VERSION=2 host fast-path, and X Alt+Shift+S post_rich capture.
import assert from "node:assert/strict";
import {afterEach, beforeEach, test} from "node:test";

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
let commandListener;
let contextClick;
let activeTab;
let tabMessageHandler;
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

const noopEvent = {addListener() {}};
globalThis.chrome = {
  runtime: {
    id: extensionId,
    getURL: p => extension + p,
    onMessage: noopEvent,
    onInstalled: noopEvent,
    onStartup: noopEvent,
    async sendNativeMessage(_host, message) {
      delivered.push(message);
      const reply = typeof status === "function" ? status(message) : status;
      return typeof reply === "object" && reply !== null ? reply : {v: 1, status: reply};
    },
  },
  tabs: {
    async query() { return activeTab ? [activeTab] : []; },
    async sendMessage(tabId, msg, opts) {
      if (tabMessageHandler) return tabMessageHandler(tabId, msg, opts);
      throw new Error("no content script");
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
    onAlarm: noopEvent,
    get: name => alarms.has(name),
    create: (name, opts) => { alarms.set(name, opts); },
    clear: name => alarms.delete(name),
  },
};

await import("../../browser-extension/posts.js");
await import("../../browser-extension/raster.js");
await import("../../browser-extension/background.js");
const {
  CONTRACT_VERSION,
  cleanTitleWithCollectors,
  matchCollector,
  setCollectorsForTest,
  videoMetaConfigFor,
} = await import("../../browser-extension/collectors.js");
const {readRichPage, readTab, readVideoMeta} = await import("../../browser-extension/capture.js");
const {hasRawUnsafeQuery, payload} = await import("../../browser-extension/validation.js");
const {
  drain,
  enqueue,
  overview,
  pingHost,
  setNativeTimeoutsForTest,
  switchSync,
} = await import("../../browser-extension/outbox.js");

beforeEach(async () => {
  await drain();
  for (const store of [local, session]) for (const k of Object.keys(store)) delete store[k];
  delivered.length = 0;
  alarms.clear();
  badgeLog.length = 0;
  titleLog.length = 0;
  scriptCalls.length = 0;
  status = "saved";
  activeTab = null;
  tabMessageHandler = null;
  scriptHandler = null;
  setCollectorsForTest();
  setNativeTimeoutsForTest();
});

afterEach(() => {
  setCollectorsForTest();
  setNativeTimeoutsForTest();
});

function makeEl(tag, attrs = {}, children = [], extra = {}) {
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    attrs: {...attrs},
    childNodes: [],
    style: {
      display: "block",
      visibility: "visible",
      opacity: "1",
      contentVisibility: "visible",
      fontSize: "16px",
      ...(extra.style || {}),
    },
    getAttribute: k => el.attrs[k] ?? null,
    setAttribute(k, v) { el.attrs[k] = String(v); },
    removeAttribute(k) { delete el.attrs[k]; },
    get attributes() {
      return Object.entries(el.attrs).map(([name, value]) => ({name, value}));
    },
    get children() {
      return el.childNodes.filter(c => c.nodeType === 1);
    },
    get textContent() {
      return el.childNodes.map(c => c.nodeType === 3 ? (c.nodeValue || "") : c.textContent).join("");
    },
    get innerText() {
      return el.textContent;
    },
    matches(sel) {
      if (sel.includes("[hidden]") && "hidden" in el.attrs) return true;
      if (sel.includes("aria-hidden=true") && el.attrs["aria-hidden"] === "true") return true;
      if (sel.includes(".katex-mathml") && (el.attrs.class || "").split(/\s+/).includes("katex-mathml")) return true;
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
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    },
    querySelectorAll(sel) {
      const want = sel.split(",").map(s => s.trim().toLowerCase());
      const out = [];
      function walk(n) {
        for (const c of n.childNodes || []) {
          if (c.nodeType === 1) {
            if (want.includes(c.tagName.toLowerCase())) out.push(c);
            walk(c);
          }
        }
      }
      walk(this);
      return out;
    },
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

test("capture.js keeps un-scrolled lazy images, tall infographics, prefers high-res srcset, skips .katex-mathml, and handles empty <article>", async () => {
  const lazyPhoto = makeEl(
    "img",
    {
      "data-src": "https://cdn.example.org/lazy-full.jpg",
      src: "data:image/gif;base64,R0lGODlhAQABAAAAACw=",
      "data-w": "1080",
      "data-h": "720",
      alt: "Lazy Photo",
    },
    [],
    {props: {currentSrc: "data:image/gif;base64,R0lGODlhAQABAAAAACw=", naturalWidth: 1, naturalHeight: 1}},
  );
  const lazyTinyIcon = makeEl(
    "img",
    {
      "data-src": "https://cdn.example.org/lazy-tiny.png",
      src: "data:image/gif;base64,R0lGODlhAQABAAAAACw=",
      "data-w": "24",
      "data-h": "24",
    },
    [],
    {props: {currentSrc: "", naturalWidth: 1, naturalHeight: 1}},
  );
  const tallInfographic = makeEl(
    "img",
    {src: "https://cdn.example.org/infographic.png", width: "800", height: "3600", alt: "Tall Chart"},
    [],
    {props: {currentSrc: "https://cdn.example.org/infographic.png", naturalWidth: 800, naturalHeight: 3600}},
  );
  const responsiveImg = makeEl(
    "img",
    {
      src: "https://cdn.example.org/blurred-20w.jpg",
      srcset: "https://cdn.example.org/photo-400w.jpg 400w, https://cdn.example.org/photo-1600w.jpg 1600w",
      width: "800",
      height: "600",
      alt: "HiRes",
    },
    [],
    {props: {currentSrc: "https://cdn.example.org/blurred-20w.jpg", naturalWidth: 20, naturalHeight: 15}},
  );
  const katexWrap = makeEl("p", {}, [
    "Formula: ",
    makeEl("span", {class: "katex-mathml"}, ["HIDDEN_MATHML_DUPLICATE"], {style: {display: "inline"}}),
    makeEl("span", {class: "katex-visible"}, ["E = mc^2"], {style: {display: "inline"}}),
  ]);
  const codeBlock = makeEl("pre", {"data-lang": "Rust"}, [makeEl("code", {}, ["fn main() {}"])]);
  const emptyArticle = makeEl("article", {}, []);
  const mainContent = makeEl("main", {}, [
    makeEl("p", {}, ["A real main body with plenty of content. ".repeat(10)]),
    lazyPhoto,
    lazyTinyIcon,
    tallInfographic,
    responsiveImg,
    katexWrap,
    codeBlock,
  ]);

  const prevLocation = globalThis.location;
  const prevDoc = globalThis.document;
  const prevGcs = globalThis.getComputedStyle;
  globalThis.location = {href: "https://example.org/deep-article"};
  globalThis.getComputedStyle = el => el.style;
  globalThis.document = {
    title: "Deep Article",
    body: makeEl("body", {}, [emptyArticle, mainContent]),
    querySelector: () => null,
    querySelectorAll: sel => {
      if (sel === "article") return [emptyArticle];
      if (sel.includes("main")) return [mainContent];
      return [];
    },
  };
  try {
    const res = await readRichPage();
    assert.ok(!res.error, JSON.stringify(res));
    const urls = res.media.map(m => m.url);
    assert.ok(urls.includes("https://cdn.example.org/lazy-full.jpg"), "lazy photo kept");
    assert.ok(!urls.includes("https://cdn.example.org/lazy-tiny.png"), "tiny lazy icon dropped");
    assert.ok(urls.includes("https://cdn.example.org/infographic.png"), "800x3600 infographic kept");
    assert.ok(urls.includes("https://cdn.example.org/photo-1600w.jpg"), "high-res srcset preferred over placeholder src");
    assert.ok(!urls.includes("https://cdn.example.org/blurred-20w.jpg"));

    const allText = res.blocks.map(b => b.text || "").join("\n");
    assert.ok(allText.includes("E = mc^2"));
    assert.ok(!allText.includes("HIDDEN_MATHML_DUPLICATE"));

    const code = res.blocks.find(b => b.type === "code");
    assert.ok(code);
    assert.equal(code.language, "rust");

    // Validation preserves valid code language and drops unsafe/invalid language.
    const checked = payload({
      mode: "page_rich",
      url: "https://example.org/deep-article",
      blocks: [
        {type: "code", text: "fn main() {}", language: "Rust"},
        {type: "code", text: "echo hi", language: "sh\n```injected"},
      ],
      media: [],
    });
    assert.equal(checked.packet.blocks[0].language, "rust");
    assert.equal("language" in checked.packet.blocks[1], false);
  } finally {
    globalThis.location = prevLocation;
    globalThis.document = prevDoc;
    globalThis.getComputedStyle = prevGcs;
  }
});

test("readVideoMeta honors metaSelectors.coverPreview, coverUpgradeHosts, and strips YouTube (N) prefix", () => {
  const prevLocation = globalThis.location;
  const prevDoc = globalThis.document;
  try {
    // 1. YouTube notification count prefix stripped while preserving year-like titles.
    globalThis.location = {href: "https://www.youtube.com/watch?v=dQw4w9WgXcQ"};
    globalThis.document = {
      title: "(12) Great Engineering Talk - YouTube",
      querySelector: () => null,
    };
    const ytMeta = readVideoMeta();
    assert.equal(ytMeta.title, "Great Engineering Talk - YouTube");
    assert.equal(cleanTitleWithCollectors(ytMeta.title, ytMeta.url), "Great Engineering Talk");
    assert.equal(cleanTitleWithCollectors("(99+) Live Q&A - YouTube", ytMeta.url), "Live Q&A");
    assert.equal(cleanTitleWithCollectors("(2026) Year in Review - YouTube", ytMeta.url), "(2026) Year in Review");

    // 2. Declarative coverPreview + coverUpgradeHosts upgrades allowlisted HTTP cover to HTTPS.
    globalThis.location = {href: "https://video.example.org/v/42"};
    globalThis.document = {
      title: "Custom Video",
      querySelector: sel => {
        if (sel === 'meta[itemprop="image"]') {
          return {getAttribute: attr => (attr === "content" ? "http://img.cdn.example.org/cover.jpg" : null)};
        }
        return null;
      },
    };
    const upgraded = readVideoMeta({
      coverPreview: ['meta[itemprop="image"]'],
      coverUpgradeHosts: [".cdn.example.org"],
    });
    assert.equal(upgraded.cover_preview_url, "https://img.cdn.example.org/cover.jpg");

    // Non-allowlisted HTTP cover is still rejected.
    const blockedHttp = readVideoMeta({
      coverPreview: 'meta[itemprop="image"]',
      coverUpgradeHosts: ["other.example.net"],
    });
    assert.equal("cover_preview_url" in blockedHttp, false);

    // Internal IP is NEVER upgraded into a valid cover URL.
    globalThis.document.querySelector = () => ({getAttribute: () => "http://127.0.0.1/secret.jpg"});
    const blockedInternal = readVideoMeta({
      coverPreview: 'meta[itemprop="image"]',
      coverUpgradeHosts: ["127.0.0.1"],
    });
    assert.equal("cover_preview_url" in blockedInternal, false);

    // videoMetaConfigFor builds config cleanly from collector metadata.
    setCollectorsForTest([{
      id: "vid",
      hosts: ["video.example.org"],
      clipKind: "video_ingest",
      coverUpgradeHosts: [".cdn.example.org"],
      metaSelectors: {coverPreview: 'meta[itemprop="image"]'},
    }]);
    assert.deepEqual(videoMetaConfigFor("https://video.example.org/v/42"), {
      coverPreview: 'meta[itemprop="image"]',
      coverUpgradeHosts: [".cdn.example.org"],
    });
  } finally {
    globalThis.location = prevLocation;
    globalThis.document = prevDoc;
  }
});

test("raster.js inlines computed SVG styles, reads <svg><title>, and rejects uniform-color blank canvases", () => {
  const {chartAlt, inlineSvgComputedStyles, isBlankCanvas} = globalThis.JianRaster;

  const svgWithTitle = makeEl("svg", {width: "200", height: "200"}, [
    makeEl("title", {}, ["Quarterly Revenue Chart"]),
    makeEl("path", {d: "M0 0 L100 100"}),
  ]);
  assert.equal(chartAlt(svgWithTitle), "Quarterly Revenue Chart");

  const srcPath = makeEl("path", {d: "M0 0 L10 10"}, [], {
    style: {fill: "none", stroke: "rgb(54, 94, 184)", strokeWidth: "2px", color: "rgb(32, 33, 37)"},
  });
  const srcText = makeEl("text", {}, ["Axis"], {
    style: {fill: "rgb(32, 33, 37)", stroke: "none", fontFamily: "Inter", fontSize: "12px", fontWeight: "600"},
  });
  const srcSvg = makeEl("svg", {width: "300", height: "200"}, [srcPath, srcText], {
    style: {color: "rgb(32, 33, 37)", fontFamily: "sans-serif", fontSize: "14px"},
  });
  const dstPath = makeEl("path", {d: "M0 0 L10 10"});
  const dstText = makeEl("text", {}, ["Axis"]);
  const dstSvg = makeEl("svg", {width: "300", height: "200"}, [dstPath, dstText]);

  const prevGcs = globalThis.getComputedStyle;
  globalThis.getComputedStyle = el => el.style;
  try {
    inlineSvgComputedStyles(srcSvg, dstSvg);
    assert.ok(dstPath.getAttribute("style").includes("fill:none"));
    assert.ok(dstPath.getAttribute("style").includes("stroke:rgb(54, 94, 184)"));
    assert.ok(dstPath.getAttribute("style").includes("stroke-width:2px"));
    assert.ok(dstText.getAttribute("style").includes("font-family:Inter"));
    assert.ok(dstText.getAttribute("style").includes("font-weight:600"));
  } finally {
    globalThis.getComputedStyle = prevGcs;
  }

  // Uniform white canvas -> blank; canvas with a single drawn dark pixel -> not blank.
  const blankPixels = new Uint8ClampedArray(16 * 4).fill(255);
  assert.equal(isBlankCanvas({getImageData: () => ({data: blankPixels})}, 4, 4), true);
  const drawnPixels = new Uint8ClampedArray(16 * 4).fill(255);
  drawnPixels[20] = 20;
  assert.equal(isBlankCanvas({getImageData: () => ({data: drawnPixels})}, 4, 4), false);
});

test("validation.js enforces 752 KiB graceful tail-reply and tail-block trimming, strict UUID, and raw URL stripQueryKeys", () => {
  // 1. Strict UUID on delivery_id: invalid string gets replaced with UUID v4; valid UUID is kept.
  const validUuid = "550e8400-e29b-41d4-a716-446655440000";
  const keptId = payload({
    mode: "video_ingest",
    url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    title: "Demo",
    delivery_id: validUuid,
  });
  assert.equal(keptId.packet.delivery_id, validUuid);
  const badId = payload({
    mode: "video_ingest",
    url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    title: "Demo",
    delivery_id: "not-a-valid-uuid-string",
  });
  assert.match(badId.packet.delivery_id, /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
  assert.notEqual(badId.packet.delivery_id, "not-a-valid-uuid-string");

  // 2. richPayload gracefully trims tail replies (and their media) under 752 KiB with truncated=true.
  // Use 3-byte CJK chars so UTF-8 byte size exceeds 752 KiB while character counts stay within caps.
  const bigReplyText = "中".repeat(11_000); // ~33 KB UTF-8 each; 30 replies ~= 990 KB > 752 KiB
  const replies = Array.from({length: 30}, (_, i) => ({
    id: String(200 + i),
    url: `https://x.com/alice/status/${200 + i}`,
    handle: "alice",
    text: bigReplyText,
  }));
  const replyMedia = [
    {owner: "100", role: "photo", url: "https://pbs.twimg.com/media/main.jpg"},
    {owner: "229", role: "photo", url: "https://pbs.twimg.com/media/tail_reply.jpg"},
  ];
  const richX = payload({
    mode: "post_rich",
    snapshot: {
      url: "https://x.com/alice/status/100",
      scope: "detail",
      main: {id: "100", handle: "alice", author_name: "Alice", text: "主帖", expanded: true},
      replies,
      comments: [],
      media: replyMedia,
      has_video: false,
      truncated: false,
    },
  });
  assert.ok(richX.packet, "expected graceful tail-reply trim instead of too_long");
  assert.equal(richX.packet.truncated, true);
  assert.ok(richX.packet.replies.length > 0 && richX.packet.replies.length < 30);
  assert.ok(new TextEncoder().encode(JSON.stringify(richX.packet)).length <= 752 * 1024);
  // Popped reply's media must also be removed so server owner validation passes.
  assert.equal(richX.packet.media.some(m => m.owner === "229"), false);
  assert.equal(richX.packet.media.length, 1);

  // 3. richPagePayload gracefully trims tail blocks under 752 KiB with truncated=true.
  // 25 blocks x 4,500 4-byte emoji (112,500 JS code units <= 120,000, ~450 KB; use 4-byte chars in JSON -> ~900 KB!).
  // Use 3-byte CJK chars: 120,000 chars = 360 KB; add JSON-escaped quotes to cross 752 KiB (~2 bytes per char -> 800 KB).
  const denseBlock = '\\"'.repeat(7000); // 14,000 chars, ~28 KB JSON each; 30 blocks? Keep <= 120,000 chars: 8 blocks x 15,000 '"' -> JSON escapes each '"' to '\"' (2 bytes) + 4-byte? Better: '\u0001' escapes to '\\u0001' (6 bytes per char! 120,000 chars -> 720 KB + overhead; or '中' + 288KB charts -> > 752 KiB!).
  // Even cleaner: 8 blocks of 15,000 CJK chars (360 KB UTF-8) + JSON quotes -> wait: 8 * 15000 = 120000 chars = 360 KB.
  // With JSON escaping of backslash (each '\' -> '\\', 2 bytes) or control char '\b' -> '\b' (2 bytes), or '\u000b' -> '\u000b' (6 bytes):
  // 8 blocks * 14,000 * 6 bytes = 672 KB; 120,000 * 6 = 720 KB; wait: '\u000b' + 60,000 chars + 250KB non-chart? Or simply 24 blocks of 5,000 '\u000b' + title/media?
  // Let's check: '\u001f' serializes as `\u001f` (6 bytes per char). 10 blocks x 11,500 = 115,000 chars -> 690 KB. With 25 remote_image URLs (25 * 2KB = 50KB) + 20KB blocks -> > 752 KiB!
  const heavyBlocks = Array.from({length: 15}, (_, i) => ({
    type: "paragraph",
    text: `B${i}:` + "\u001f".repeat(7900),
  }));
  const heavyMedia = Array.from({length: 48}, (_, i) => ({
    ordinal: i + 1,
    role: "remote_image",
    url: `https://cdn.example.org/img/${i}/${"a".repeat(1900)}.png`,
  }));
  const trimmedPage = payload({
    mode: "page_rich",
    url: "https://example.org/huge-article",
    blocks: heavyBlocks,
    media: heavyMedia,
  });
  assert.ok(trimmedPage.packet, "expected graceful tail-block trim instead of too_long");
  assert.equal(trimmedPage.packet.truncated, true);
  assert.ok(trimmedPage.packet.blocks.length < 15);
  assert.ok(new TextEncoder().encode(JSON.stringify(trimmedPage.packet)).length <= 752 * 1024);

  // 4. Raw URL unsafeQueryKeys check excluding collector's stripQueryKeys.
  setCollectorsForTest([{
    id: "notes-site",
    hosts: ["notes.example.org"],
    unsafeQueryKeys: ["ephemeral_token"],
    stripQueryKeys: ["ephemeral_token"],
    canonicalize(raw) {
      const u = new URL(raw);
      u.search = "";
      return u.toString();
    },
  }]);
  const safeStrip = "https://notes.example.org/p/1?ephemeral_token=ok123";
  assert.equal(hasRawUnsafeQuery(safeStrip), false);
  const resSafe = payload({mode: "link", url: safeStrip, title: "Note"});
  assert.equal(resSafe.packet.url, "https://notes.example.org/p/1");

  // Non-declared access_token on raw URL is blocked EVEN THOUGH canonicalize() clears u.search!
  const launderedSecret = "https://notes.example.org/p/1?ephemeral_token=ok123&access_token=TOPSECRET";
  assert.equal(hasRawUnsafeQuery(launderedSecret), true);
  assert.deepEqual(payload({mode: "link", url: launderedSecret, title: "Note"}), {error: "blocked"});
});

test("collectors.js CONTRACT_VERSION=2 host-indexed fast path skips non-matching collectors", () => {
  assert.equal(CONTRACT_VERSION, 2);
  let hostScopedCalls = 0;
  let v1UnindexedCalls = 0;
  setCollectorsForTest([
    {
      id: "scoped",
      hosts: ["scoped.example.org"],
      match: url => { hostScopedCalls++; return url.includes("/article/"); },
    },
    {
      id: "legacy-v1",
      match: url => { v1UnindexedCalls++; return url.includes("legacy.example.net"); },
    },
  ]);

  assert.equal(matchCollector("https://other.example.com/page"), null);
  assert.equal(hostScopedCalls, 0, "host-indexed collector must not invoke match() for unrelated host");
  assert.equal(v1UnindexedCalls, 1, "v1 collector without hosts still works");

  assert.equal(matchCollector("https://scoped.example.org/article/1")?.id, "scoped");
  assert.equal(hostScopedCalls, 1);
  assert.equal(matchCollector("https://legacy.example.net/x")?.id, "legacy-v1");
});

test("outbox.js connectNative timeout tears down hung port cleanly, drain(true) keeps force across pass, v4 status parity, and pingHost reuses idle port", async () => {
  // 1. Per-request timeout on hung connectNative port -> teardown + retry (no deadlock).
  setNativeTimeoutsForTest({lightMs: 35, richMs: 40});
  const prevConnect = globalThis.chrome.runtime.connectNative;
  const ports = [];
  let hangNext = true;
  globalThis.chrome.runtime.connectNative = () => {
    const msgListeners = [];
    const discListeners = [];
    let closed = false;
    const port = {
      sent: [],
      get closed() { return closed; },
      onMessage: {addListener(fn) { msgListeners.push(fn); }},
      onDisconnect: {addListener(fn) { discListeners.push(fn); }},
      postMessage(msg) {
        port.sent.push(msg);
        if (hangNext) return; // Never replies -> must time out!
        queueMicrotask(() => {
          if (closed) return;
          if (msg.op === "ping") msgListeners.forEach(fn => fn({v: 1, status: "ready"}));
          else if (msg.op === "capabilities") msgListeners.forEach(fn => fn({v: 1, status: msg.target || "v2"}));
          else msgListeners.forEach(fn => fn({v: 4, status: "saved", saved_as: "link", queued_capture: false, images_saved: 0, images_failed: 0}));
        });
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
    await enqueue([{mode: "link", url: "https://example.org/hang"}]);
    await drain(false);
    assert.equal(ports.length, 1);
    assert.equal(ports[0].closed, true);
    assert.equal(local.last.status, "retry");
    assert.equal(local.queue.length, 1);

    // 2. Now host is responsive: pingHost() warms activePortState, and the following clip REUSES that same port!
    hangNext = false;
    setNativeTimeoutsForTest({lightMs: 500, richMs: 500});
    const pingStatus = await pingHost({timeoutMs: 200});
    assert.equal(pingStatus, "ready");
    assert.equal(ports.length, 2);
    assert.equal(ports[1].closed, false);

    await drain(true);
    assert.equal(ports.length, 2, "drain() must reuse the warm port opened by pingHost()");
    assert.equal(local.queue.length, 0);
  } finally {
    for (const p of ports) p.disconnect();
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
  }

  // 3. drain(true) keeps force across ALL items in the pass AND clears upgradeRetryAt on cap success.
  status = msg => (msg.op === "capabilities" && msg.target === "v4_video" ? {v: 1, status: "v3"} : {v: 1, status: "saved"});
  await enqueue([
    {mode: "video_ingest", url: "https://www.youtube.com/watch?v=dQw4w9WgXcQ", title: "Vid 1"},
    {mode: "video_ingest", url: "https://www.youtube.com/watch?v=9bZkp7q19f0", title: "Vid 2"},
  ]);
  await drain(false);
  assert.equal(local.queue.length, 2);
  assert.ok(local.queue[0].upgradeRetryAt > Date.now());
  assert.ok(local.queue[1].upgradeRetryAt > Date.now());

  // Host upgrades to v4; ONE drain(true) must deliver BOTH backed-off videos in the same pass!
  status = msg => {
    if (msg.op === "capabilities" && msg.target === "v4_video") return {v: 1, status: "v4_video"};
    if (msg.op === "capabilities" && msg.target === "v4_receipt") return {v: 1, status: "v4_receipt"};
    if (msg.op === "save" && msg.v === 4) {
      return {v: 4, status: "saved", saved_as: "video_ingest", queued_capture: true, images_saved: 0, images_failed: 0};
    }
    return {v: 1, status: "saved"};
  };
  await drain(true);
  assert.equal(local.queue.length, 0, "both backed-off videos must deliver in one drain(true) pass");

  // 4. Distinct v4 statuses: kept NEVER populates richReceived; removed stays removed (not blocked).
  await switchSync(true, false, true, true);
  const {ticket} = local;
  const xPorts = [];
  const prevC = globalThis.chrome.runtime.connectNative;
  globalThis.chrome.runtime.connectNative = () => {
    const msgListeners = [];
    const discListeners = [];
    let closed = false;
    const p = {
      onMessage: {addListener(fn) { msgListeners.push(fn); }},
      onDisconnect: {addListener(fn) { discListeners.push(fn); }},
      postMessage(msg) {
        queueMicrotask(() => {
          if (closed) return;
          if (msg.op === "capabilities") {
            msgListeners.forEach(fn => fn({v: 1, status: msg.target || "v2"}));
          } else if (msg.mode === "bookmark_rich") {
            msgListeners.forEach(fn => fn({v: 4, status: "kept", saved_as: "post_rich", queued_capture: false, images_saved: 0, images_failed: 0}));
          } else if (msg.url?.includes("removed-item")) {
            msgListeners.forEach(fn => fn({v: 4, status: "removed", saved_as: "link", queued_capture: false, images_saved: 0, images_failed: 0}));
          }
        });
      },
      disconnect() {
        if (closed) return;
        closed = true;
        discListeners.forEach(fn => fn());
      },
    };
    xPorts.push(p);
    return p;
  };
  try {
    await enqueue([{
      mode: "bookmark_rich",
      url: "https://x.com/alice/status/3001",
      snapshot: {
        url: "https://x.com/alice/status/3001",
        scope: "card",
        main: {id: "3001", handle: "alice", author_name: "Alice", text: "Kept test", expanded: true},
        replies: [], comments: [], media: [], has_video: false, truncated: false,
      },
    }], {ticket});
    await drain(true);
    assert.equal(local.lastFeedback.status, "kept");
    assert.equal((session.richReceived || []).length, 0, "v4 kept receipt must NOT populate richReceived");

    const rem = await enqueue([{mode: "link", url: "https://example.org/removed-item", title: "Removed"}]);
    await drain(true);
    const fb = (await overview()).feedbacks[rem.item.id];
    assert.equal(fb.status, "removed");
    assert.equal(local.last.status, "removed");
  } finally {
    for (const p of xPorts) p.disconnect();
    if (prevC === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevC;
  }
});

test("Alt+Shift+S and context menu on X status pages capture post_rich and fall back to post cleanly", async () => {
  const xUrl = "https://www.x.com/alice/status/42424242";
  const canonicalX = "https://x.com/alice/status/42424242";
  const snap = {
    url: canonicalX,
    scope: "detail",
    main: {id: "42424242", handle: "alice", author_name: "Alice", text: "Rich X post via shortcut", expanded: true},
    replies: [],
    comments: [],
    media: [],
    has_video: false,
    truncated: false,
  };

  status = msg => (msg.op === "capabilities" ? {v: 1, status: "v2"} : {v: 1, status: "saved"});
  tabMessageHandler = (_tabId, msg) => {
    assert.equal(msg.kind, "postSnapshot");
    return {url: canonicalX, snapshot: snap};
  };
  activeTab = {id: 99, url: xUrl, title: "Alice on X", incognito: false};
  await commandListener("clip-current-page");
  await drain(true);
  assert.ok(delivered.some(m => m.op === "save" && m.v === 2 && m.mode === "post_rich" && m.url === canonicalX));

  // Fallback to v1 public post when content script is unavailable.
  delivered.length = 0;
  tabMessageHandler = () => { throw new Error("Receiving end does not exist"); };
  await contextClick({menuItemId: "page", frameId: 0, editable: false, pageUrl: xUrl}, activeTab);
  await drain(true);
  assert.ok(delivered.some(m => m.op === "save" && m.v === 1 && m.mode === "post" && m.url === canonicalX));
});
