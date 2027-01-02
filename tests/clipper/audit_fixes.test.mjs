// Regression tests for Wave 2 browser extension audit fixes (CMCP-BUG-03,06,07,08,09,10,11,12,18,19, CDX-BUG-15, OVL-BUG-13).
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
const alarmCalls = [];
const alarms = new Map();
const badgeLog = [];
let status;
let dispatch;
let contextClick;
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
      const reply = typeof status === "function" ? status(message) : status;
      return typeof reply === "object" && reply !== null ? reply : {v: 1, status: reply};
    },
  },
  storage: {local: area(local), session: area(session)},
  contextMenus: {
    onClicked: {addListener(fn) { contextClick = fn; }},
    async removeAll() {},
    create() {},
  },
  scripting: {
    async executeScript(spec) {
      if (scriptHandler) return scriptHandler(spec);
      return [{result: null}];
    },
  },
  action: {
    async setBadgeBackgroundColor(c) { badgeLog.push({color: c.color}); },
    async setBadgeText(t) { badgeLog.push({text: t.text}); },
  },
  alarms: {
    onAlarm: event,
    get: name => alarms.has(name),
    create: (name, opts) => {
      alarms.set(name, opts);
      alarmCalls.push({name, opts});
    },
    clear: name => alarms.delete(name),
  },
};

await import("../../browser-extension/posts.js");
await import("../../browser-extension/raster.js");
await import("../../browser-extension/background.js");
const {setCollectorsForTest, canonicalizeWithCollectors} = await import("../../browser-extension/collectors.js");
const {drain, enqueue, overview, switchSync} = await import("../../browser-extension/outbox.js");
const {allowedUrl, payload, samePageUrl} = await import("../../browser-extension/validation.js");
const {readRichPage} = await import("../../browser-extension/capture.js");

const send = (data, sender) => new Promise(resolve => dispatch(data, sender, resolve));

beforeEach(async () => {
  await drain();
  for (const store of [local, session]) for (const key of Object.keys(store)) delete store[key];
  delivered.length = 0;
  alarmCalls.length = 0;
  alarms.clear();
  badgeLog.length = 0;
  status = "saved";
  scriptHandler = null;
  setCollectorsForTest();
});

afterEach(() => {
  setCollectorsForTest();
});

function makeEl(tag, attrs = {}, children = [], style = {}) {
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
      ...style,
    },
    getAttribute: k => attrs[k] ?? null,
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    get attributes() {
      return Object.entries(attrs).map(([name, value]) => ({name, value}));
    },
    get children() {
      return el.childNodes.filter(c => c.nodeType === 1);
    },
    get textContent() {
      return el.childNodes.map(c => c.nodeType === 3 ? (c.nodeValue || "") : c.textContent).join("");
    },
    set textContent(val) {
      el.childNodes = [{nodeType: 3, nodeValue: String(val), parentNode: el}];
    },
    remove() {
      if (el.parentNode) {
        el.parentNode.childNodes = el.parentNode.childNodes.filter(c => c !== el);
      }
    },
    matches(sel) {
      const parts = sel.split(",").map(s => s.trim().toLowerCase());
      const tagLow = tag.toLowerCase();
      for (const p of parts) {
        if (p === tagLow) return true;
        if (p === "[hidden]" && "hidden" in attrs) return true;
        if (p === "[aria-hidden=true]" && attrs["aria-hidden"] === "true") return true;
        if (p === '[role="heading"]' && attrs.role === "heading") return true;
        if (p === "[role=button]" && attrs.role === "button") return true;
        if (p === '[data-testid="tweetphoto"] img[src]' && tagLow === "img" && attrs.src) return true;
        if (p === 'article[data-testid="tweet"]' && tagLow === "article" && attrs["data-testid"] === "tweet") return true;
        if (p === '[role="link"]:not(a)' && tagLow !== "a" && attrs.role === "link") return true;
        const testIdMatch = /^\[data-testid="([^"]+)"\]$/.exec(p);
        if (testIdMatch && (attrs["data-testid"] || "").toLowerCase() === testIdMatch[1]) return true;
      }
      return false;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (cur.matches?.(sel)) return cur;
        cur = cur.parentNode || cur.host || null;
      }
      return null;
    },
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    },
    querySelectorAll(sel) {
      const parts = sel.split(",").map(s => s.trim().toLowerCase());
      const out = [];
      function matchesOne(node) {
        for (const p of parts) {
          if (p === node.tagName.toLowerCase()) return true;
          if (p === '[role="heading"]' && node.attrs.role === "heading") return true;
          if (p === 'h1[role="heading"]' && node.tagName === "H1" && node.attrs.role === "heading") return true;
          if (p === '[role="tablist"] a[role="tab"][aria-selected="true"]' &&
              node.tagName === "A" && node.attrs.role === "tab" && node.attrs["aria-selected"] === "true") return true;
          if (p === 'article[data-testid="tweet"]' && node.tagName === "ARTICLE" && node.attrs["data-testid"] === "tweet") return true;
          if (p === '[data-testid="tweetphoto"] img[src]' && node.tagName === "IMG" && node.attrs.src) {
            if (node.parentNode?.attrs?.["data-testid"] === "tweetPhoto") return true;
          }
          if (p === 'a[href] time' && node.tagName === "TIME" && node.closest("a")) return true;
          if (p === '[data-testid="quotetweet"]' && node.attrs["data-testid"] === "quoteTweet") return true;
          if (p === '[role="link"]:not(a)' && node.tagName !== "A" && node.attrs.role === "link") return true;
          if (p === '[data-testid="user-name"]' && node.attrs["data-testid"] === "User-Name") return true;
          if (p === '[data-testid="username"]' && node.attrs["data-testid"] === "UserName") return true;
          if (p === '[data-testid="tweettext"]' && node.attrs["data-testid"] === "tweetText") return true;
          if (p === '[data-testid="removebookmark"]' && node.attrs["data-testid"] === "removeBookmark") return true;
          if (p === '[data-testid="bookmark"]' && node.attrs["data-testid"] === "bookmark") return true;
          if (p === '[data-testid="tweet-user-avatar"] img[src]' && node.tagName === "IMG" && node.attrs.src) {
            if (node.closest('[data-testid="Tweet-User-Avatar"]')) return true;
          }
          if (p === 'a[href]' && node.tagName === "A" && node.attrs.href) return true;
        }
        return false;
      }
      function walk(n) {
        for (const c of n.childNodes || []) {
          if (c.nodeType === 1) {
            if (matchesOne(c)) out.push(c);
            walk(c);
          }
        }
      }
      walk(this);
      return out;
    },
    contains(target) {
      let cur = target;
      while (cur) {
        if (cur === el) return true;
        cur = cur.parentNode || cur.host || null;
      }
      return false;
    },
    checkVisibility: () => true,
  };
  if (attrs.href !== undefined) el.href = attrs.href;
  if (attrs.src !== undefined) el.src = attrs.src;
  for (const c of children) {
    if (typeof c === "string") {
      el.childNodes.push({nodeType: 3, nodeValue: c, data: c, parentNode: el});
    } else {
      c.parentNode = el;
      el.childNodes.push(c);
    }
  }
  return el;
}

test("CMCP-BUG-03: twitter.com, mobile.x.com, and pro.x.com are supported end-to-end", async () => {
  const here = path.dirname(fileURLToPath(import.meta.url));
  const manifest = JSON.parse(fs.readFileSync(path.resolve(here, "../../browser-extension/manifest.json"), "utf8"));
  assert.deepEqual(manifest.content_scripts[0].matches, [
    "https://x.com/*",
    "https://www.x.com/*",
    "https://twitter.com/*",
    "https://www.twitter.com/*",
    "https://mobile.x.com/*",
    "https://mobile.twitter.com/*",
    "https://pro.x.com/*",
  ]);
  for (const host of [
    "x.com", "www.x.com", "twitter.com", "www.twitter.com",
    "mobile.x.com", "mobile.twitter.com", "pro.x.com",
  ]) {
    assert.equal(
      globalThis.JianPosts.permalink(`https://${host}/alice/status/1234567890`),
      `https://x.com/alice/status/1234567890`,
    );
    assert.equal(globalThis.JianPosts.bookmarkRoute(`https://${host}/i/bookmarks`), "bookmarks");
    assert.equal(globalThis.JianPosts.isXHost(host), true);
  }
  assert.equal(globalThis.JianPosts.permalink("https://evil-twitter.com/alice/status/123"), "");
  assert.equal(globalThis.JianPosts.permalink("https://x.com.evil.example/alice/status/123"), "");

  // Background accepts trusted content-script messages from twitter.com / mobile.x.com / pro.x.com.
  await switchSync(true, false, true);
  for (const origin of ["https://twitter.com", "https://mobile.x.com", "https://pro.x.com"]) {
    const res = await send(
      {kind: "arm"},
      {id: extensionId, origin, url: `${origin}/home`, frameId: 0, tab: {id: 1, url: `${origin}/i/bookmarks`}},
    );
    assert.ok(res?.ticket, `expected ticket from ${origin}`);
  }
});

test("CMCP-BUG-06: upgrade_required backs off exponentially and is not masked by later v1 saves", async () => {
  status = msg => (msg.op === "capabilities" && msg.target === "v3" ? "v2" : "saved");
  await enqueue([
    {mode: "page_rich", url: "https://example.org/rich1", blocks: [{type: "paragraph", text: "rich"}]},
    {mode: "link", url: "https://example.org/plain1", title: "plain"},
  ]);
  // Join the drain triggered by enqueue() (do not trigger a second forced retry yet).
  await drain(false);
  assert.equal(local.queue.length, 1);
  assert.equal(local.queue[0].packet.v, 3);
  assert.equal(local.queue[0].upgradeFailures, 1);
  assert.ok(local.queue[0].upgradeRetryAt > Date.now() + 90_000);
  // Later v1 "saved" must NOT mask active upgrade_required status or turn badge green.
  assert.equal(local.last.status, "upgrade_required");
  assert.equal((await overview()).hasUpgradeRequired, true);
  const lastColor = [...badgeLog].reverse().find(e => e.color)?.color;
  assert.equal(lastColor, "#AA5822");

  // Non-forced alarm tick must NOT re-probe while backed off.
  const capCallsBefore = delivered.filter(m => m.op === "capabilities").length;
  await drain(false);
  const capCallsAfter = delivered.filter(m => m.op === "capabilities").length;
  assert.equal(capCallsAfter, capCallsBefore);
  assert.ok(alarmCalls.some(c => c.opts?.delayInMinutes >= 2));

  // Forced retry increases exponential backoff when host is still v2.
  await drain(true);
  assert.equal(local.queue[0].upgradeFailures, 2);
  assert.ok(local.queue[0].upgradeRetryAt > Date.now() + 180_000);
});

test("CMCP-BUG-07: concurrent batches preserve active batch.id and manual saves deduplicate", async () => {
  status = "retry";
  const b1 = await enqueue(
    [{mode: "link", url: "https://example.org/b1-1"}, {mode: "link", url: "https://example.org/b1-2"}],
    {batch: true},
  );
  assert.equal(b1.count, 2);
  await drain();
  const b1Id = local.batch.id;
  const b2 = await enqueue([{mode: "link", url: "https://example.org/b2-1"}], {batch: true});
  assert.equal(b2.count, 1);
  assert.equal(local.batch.id, b1Id);
  assert.equal(local.batchQueue.length, 1);

  // Manual duplicate link enqueue does not bloat the queue and honestly reports already_queued.
  const dup = await enqueue([{mode: "link", url: "https://example.org/b1-1"}]);
  assert.equal(dup.status, "already_queued");
  assert.equal(local.queue.length, 3);

  // Completing b1 promotes b2 cleanly.
  status = "saved";
  await drain(true);
  assert.equal(local.queue.length, 0);
  assert.notEqual(local.batch.id, b1Id);
  assert.equal(local.batch.done, 1);
});

test("CMCP-BUG-08: non-terminal 'ready' reply on save becomes protocol_error without spin-retrying", async () => {
  status = msg => (msg.op === "save" ? "ready" : "ready");
  await enqueue([{mode: "link", url: "https://example.org/weird"}]);
  await drain(true);
  assert.equal(local.last.status, "protocol_error");
  assert.equal(local.failures || 0, 0);
  assert.equal(local.queue.length, 1);
  assert.equal(local.queue[0].protocolError, true);
  assert.equal(alarms.size, 0);

  const callsBefore = delivered.length;
  await drain(false);
  assert.equal(delivered.length, callsBefore);
});

test("CDX-BUG-15: non-empty bookmark_visible body is not dropped after empty needs_content entry", async () => {
  await switchSync(true, true, true, false);
  const {ticket} = local;
  const url = "https://x.com/alice/status/777";
  // Case 1: still queued empty item is upgraded in place by non-empty body.
  status = "retry";
  await send({kind: "bookmark", url, text: "", ticket}, {
    id: extensionId, origin: "https://x.com", url: "https://x.com/i/bookmarks", frameId: 0,
    tab: {id: 1, url: "https://x.com/i/bookmarks"},
  });
  const up = await send({kind: "bookmark", url, text: "Loaded body text", ticket}, {
    id: extensionId, origin: "https://x.com", url: "https://x.com/i/bookmarks", frameId: 0,
    tab: {id: 1, url: "https://x.com/i/bookmarks"},
  });
  assert.equal(up.status, "queued");
  assert.equal(local.queue.length, 1);
  assert.equal(local.queue[0].packet.text, "Loaded body text");

  // Case 2: delivered empty entry returning needs_content allows later catchUp non-empty body.
  local.queue = [];
  status = "needs_content";
  await enqueue([{mode: "bookmark_visible", url, text: ""}], {ticket, batch: true});
  await drain(true);
  assert.ok(session.waitingText.includes("777"));
  status = "updated";
  const retryBatch = await enqueue(
    [{mode: "bookmark_visible", url, text: "Full article text now loaded"}],
    {ticket, batch: true},
  );
  assert.equal(retryBatch.status, "queued");
  assert.equal(retryBatch.count, 1);
  await drain(true);
  assert.ok(!session.waitingText.includes("777"));
});

test("CMCP-BUG-09: allowedUrl/payload handle ~user, bad %, TS prose, and bare Basic auth", () => {
  assert.equal(allowedUrl("https://cs.stanford.edu/~karpathy/blog.html"), true);
  assert.equal(allowedUrl("https://example.com/user?next=https://x.com/~bob"), true);
  assert.equal(allowedUrl("https://example.com/~/secrets"), false);
  assert.equal(allowedUrl("https://example.com/~bob/.secrets/key"), false);
  assert.equal(allowedUrl("https://example.com/100%2-bad-encoding"), true);
  assert.equal(allowedUrl("https://example.com/?q=%C4%E3%BA%C3"), true);

  assert.ok(payload({mode: "page", url: "https://example.org/ts", text: "interface Auth { token: string; }"}).packet);
  assert.ok(payload({mode: "page_rich", url: "https://example.org/ts", title: "TS guide: token: string",
    blocks: [{type: "code", text: "type Cfg = { password: string; token: string | null; };"}]}).packet);
  assert.ok(payload({mode: "link", url: "https://example.org/n", note: "check password: foo"}).packet);

  // Real credential shapes and bare HTTP Basic tokens stay blocked.
  assert.equal(payload({mode: "page", url: "https://example.org/s", text: 'token: "abc123def456"'}).error, "blocked");
  assert.equal(payload({mode: "page", url: "https://example.org/s", text: "password: s3cr3t!"}).error, "blocked");
  assert.equal(payload({mode: "page", url: "https://example.org/s", text: "use Basic dXNlcjpwYXNz to login"}).error, "blocked");
  assert.equal(payload({mode: "page", url: "https://example.org/s", text: "basic explanation here"}).error, undefined);

  // Mixed TS type annotation + real secret redacts only the secret in page_rich.
  const mixed = payload({
    mode: "page_rich",
    url: "https://example.org/mix",
    blocks: [{type: "paragraph", text: "interface Auth { token: string; } and Basic dXNlcjpwYXNz"}],
  });
  assert.ok(mixed.packet.blocks[0].text.includes("token: string"));
  assert.ok(mixed.packet.blocks[0].text.includes("<redacted>"));
  assert.ok(!mixed.packet.blocks[0].text.includes("dXNlcjpwYXNz"));
});

test("CMCP-BUG-12 & CMCP-BUG-10(len): caps set truncated=true and redaction growth truncates cleanly", () => {
  const media = Array.from({length: 70}, (_, i) => ({
    ordinal: i + 1, role: "remote_image", url: `https://cdn.example.org/${i + 1}.png`,
  }));
  const overMedia = payload({
    mode: "page_rich", url: "https://example.org/m",
    blocks: [{type: "paragraph", text: "ok"}], media,
  });
  assert.equal(overMedia.packet.media.length, 48);
  assert.equal(overMedia.packet.truncated, true);

  const unavail80 = Array.from({length: 80}, (_, i) => ({ordinal: (i % 64) + 1, reason: "timeout"}));
  assert.equal(payload({
    mode: "page_rich", url: "https://example.org/u80",
    blocks: [{type: "paragraph", text: "ok"}], unavailable: unavail80,
  }).packet.unavailable.length, 80);

  const unavail140 = Array.from({length: 140}, (_, i) => ({ordinal: (i % 64) + 1, reason: "timeout"}));
  const overUnavail = payload({
    mode: "page_rich", url: "https://example.org/u140",
    blocks: [{type: "paragraph", text: "ok"}], unavailable: unavail140,
  });
  assert.equal(overUnavail.packet.unavailable.length, 128);
  assert.equal(overUnavail.packet.truncated, true);

  const baseSnap = {
    url: "https://x.com/alice/status/100",
    scope: "detail",
    main: {id: "100", handle: "alice", author_name: "Alice", text: "main", expanded: true},
    replies: Array.from({length: 45}, (_, i) => ({
      id: String(200 + i), url: `https://x.com/alice/status/${200 + i}`, handle: "alice", text: "r",
    })),
    comments: Array.from({length: 65}, (_, i) => ({
      id: String(400 + i), url: `https://x.com/bob/status/${400 + i}`, handle: "bob", text: "c",
    })),
    media: [], has_video: false, truncated: false,
  };
  const checkedX = payload({mode: "post_rich", snapshot: baseSnap});
  assert.equal(checkedX.packet.replies.length, 40);
  assert.equal(checkedX.packet.comments.length, 60);
  assert.equal(checkedX.packet.truncated, true);

  // Redaction expansion pushing text over 120,000 truncates cleanly instead of rejecting.
  const almostMax = "a".repeat(119995) + " token=x";
  const blocks = Array.from({length: 8}, (_, i) => ({
    type: "paragraph",
    text: i < 7 ? "a".repeat(15000) : "a".repeat(14992) + " token=x",
  }));
  assert.ok(almostMax.length > 120000);
  const expanded = payload({mode: "page_rich", url: "https://example.org/exp", blocks});
  assert.ok(expanded.packet);
  assert.equal(expanded.packet.truncated, true);
  const totalLen = expanded.packet.blocks.reduce((sum, b) => sum + b.text.length, 0);
  assert.ok(totalLen <= 120000);
});

test("CMCP-BUG-10: readRichPage preserves nested tables, blockquote pre indent+lang, links, ol, srcset/picture, shadow DOM, and shared chart timeout", async () => {
  const innerTable = makeEl("table", {}, [makeEl("tr", {}, [makeEl("td", {}, ["INNER"])])]);
  const outerTable = makeEl("table", {}, [
    makeEl("tr", {}, [makeEl("td", {}, ["OUTER", innerTable])]),
  ]);
  const bq = makeEl("blockquote", {}, [
    makeEl("p", {}, ["Quote lead"]),
    makeEl("pre", {}, [makeEl("code", {class: "language-python"}, ["  line1\n    line2"])]),
  ]);
  const linkPara = makeEl("p", {}, ["See ", makeEl("a", {href: "/doc"}, ["Docs"]), "."]);
  const ol = makeEl("ol", {start: "3"}, [makeEl("li", {}, ["Third"]), makeEl("li", {}, ["Fourth"])]);
  const picture = makeEl("picture", {}, [
    makeEl("source", {type: "image/webp", srcset: "https://cdn.example.org/q_auto,f_auto/a.webp 400w, https://cdn.example.org/q_auto,f_auto/b.webp 1200w"}),
    makeEl("img", {alt: "pic"}),
  ]);
  const shadowHost = makeEl("custom-card", {}, []);
  const shadowChild = makeEl("p", {}, ["Shadow content"]);
  shadowHost.shadowRoot = {childNodes: [shadowChild]};
  shadowChild.parentNode = shadowHost.shadowRoot;
  shadowHost.shadowRoot.host = shadowHost;

  const article = makeEl("article", {}, [outerTable, bq, linkPara, ol, picture, shadowHost]);
  const prevLocation = globalThis.location;
  const prevDoc = globalThis.document;
  const prevGcs = globalThis.getComputedStyle;
  globalThis.location = {href: "https://example.org/post"};
  globalThis.getComputedStyle = el => el.style;
  globalThis.document = {
    title: "Rich", body: article,
    querySelector: () => null,
    querySelectorAll: sel => (sel === "article" ? [article] : []),
  };
  try {
    const res = await readRichPage();
    const rows = res.blocks.filter(b => b.type === "table_row").map(b => b.text);
    assert.deepEqual(rows, ["| OUTER |", "| INNER |"]);
    const code = res.blocks.find(b => b.type === "code");
    assert.ok(code);
    assert.equal(code.text, "  line1\n    line2");
    assert.equal(code.language, "python");
    assert.ok(res.blocks.some(b => b.type === "quote" && b.text === "Quote lead"));
    assert.ok(res.blocks.some(b => b.type === "paragraph" && b.text === "See [Docs](https://example.org/doc)."));
    assert.ok(res.blocks.some(b => b.text === "3. Third"));
    assert.ok(res.blocks.some(b => b.text === "4. Fourth"));
    assert.equal(res.media.some(m => m.url === "https://cdn.example.org/q_auto,f_auto/b.webp"), true);
    assert.ok(res.blocks.some(b => b.text === "Shadow content"));

    // Shared chart timeout bounds slow SVG conversions instead of stalling per-chart sequentially.
    const prevRaster = globalThis.JianRaster;
    const prevNow = Date.now;
    let fakeNow = 10000;
    Date.now = () => fakeNow;
    const seenTimeouts = [];
    const svgs = Array.from({length: 4}, () => makeEl("svg", {width: "200", height: "200"}, []));
    const chartArt = makeEl("article", {}, [makeEl("p", {}, ["Charts"]), ...svgs]);
    globalThis.JianRaster = {
      ...prevRaster,
      async rasterizeChart(_node, _maxEdge, opts) {
        seenTimeouts.push(opts?.timeoutMs);
        fakeNow += 2200;
        return {ok: false, reason: "timeout"};
      },
    };
    globalThis.document.querySelectorAll = sel => (sel === "article" ? [chartArt] : []);
    try {
      const chartRes = await readRichPage();
      assert.deepEqual(seenTimeouts, [2500, 2500, 1600]);
      assert.equal(chartRes.truncated, true);
      assert.equal(chartRes.unavailable.length, 4);
      assert.ok(chartRes.unavailable.every(u => u.reason === "timeout"));
    } finally {
      Date.now = prevNow;
      globalThis.JianRaster = prevRaster;
    }
  } finally {
    globalThis.location = prevLocation;
    globalThis.document = prevDoc;
    globalThis.getComputedStyle = prevGcs;
  }
});

test("CMCP-BUG-11: raster sanitizes style textContent, handles %/em units, and checks limits before cloneNode", async () => {
  const {sanitizeSvgElement, chartSize, rasterizeChart} = globalThis.JianRaster;
  const styleEl = makeEl("style", {}, ["@import url('https://evil.example/a.css'); .a { fill: url(https://evil.example/bg); width: expression(alert(1)); } .b { fill: url(#grad); }"]);
  const svg = makeEl("svg", {width: "200", height: "200", style: "background:url(https://evil.example/x); fill:url(https://evil.example/y)"}, [styleEl]);
  sanitizeSvgElement(svg, 200, 200);
  assert.ok(!styleEl.textContent.includes("@import"));
  assert.ok(!styleEl.textContent.includes("evil.example"));
  assert.ok(!styleEl.textContent.includes("expression"));
  assert.ok(styleEl.textContent.includes("url(#grad)"));
  assert.ok(!svg.getAttribute("style").includes("evil.example"));

  assert.equal(chartSize(makeEl("svg", {width: "100%", height: "100%"})), null);
  assert.deepEqual(chartSize(makeEl("svg", {width: "64em", height: "64px"})), {width: 1024, height: 64});
  assert.deepEqual(chartSize(makeEl("svg", {width: "100%", height: "100%", viewBox: "0 0 300 200"})), {width: 300, height: 200});

  let cloned = false;
  const hugeSvg = makeEl("svg", {width: "200", height: "200"}, []);
  hugeSvg.outerHTML = "<svg>" + "x".repeat(520 * 1024) + "</svg>";
  hugeSvg.cloneNode = () => { cloned = true; return hugeSvg; };
  const res = await rasterizeChart(hugeSvg);
  assert.equal(res.ok, false);
  assert.equal(res.reason, "svg_too_large");
  assert.equal(cloned, false);
});

test("CMCP-BUG-18 & OVL-BUG-13: normalized URL compare and host-scoped collector canonicalization", async () => {
  assert.equal(samePageUrl("https://example.org/a#section", "https://example.org/a"), true);
  assert.equal(samePageUrl("https://example.org/a/?b=2&a=1", "https://example.org/a?a=1&b=2"), true);
  assert.equal(samePageUrl("https://example.org/post/1", "https://example.org/post/2"), false);

  let called = 0;
  setCollectorsForTest([{
    id: "only-host",
    hosts: ["alpha.example"],
    canonicalize(u) { called++; return u.replace("?x=1", ""); },
  }]);
  assert.equal(canonicalizeWithCollectors("https://other.example/p?x=1"), "https://other.example/p?x=1");
  assert.equal(called, 0);
  assert.equal(canonicalizeWithCollectors("https://alpha.example/p?x=1"), "https://alpha.example/p");
  assert.equal(called, 1);

  // Context menu tolerates #fragment difference between info.pageUrl and readRichPage result.
  scriptHandler = spec => {
    if (spec.files) return [];
    return [{result: {url: "https://example.org/doc#h1", title: "Doc", blocks: [{type: "paragraph", text: "Hi"}], media: []}}];
  };
  await contextClick({menuItemId: "page", frameId: 0, editable: false, pageUrl: "https://example.org/doc"}, {id: 1, incognito: false});
  assert.equal(local.queue.length, 1);
});

test("CMCP-BUG-19: posts.js broadens /i/history, keeps image-only quotes, tightens isThreadStop, and paginates loadedBookmarks", () => {
  const prevLocation = globalThis.location;
  const prevDoc = globalThis.document;
  const prevNode = globalThis.Node;
  const prevHTMLElement = globalThis.HTMLElement;
  const prevGcs = globalThis.getComputedStyle;
  class FakeEl {}
  globalThis.Node = {TEXT_NODE: 3, ELEMENT_NODE: 1};
  globalThis.HTMLElement = FakeEl;
  globalThis.getComputedStyle = el => el.style || {display: "block", visibility: "visible", opacity: "1", contentVisibility: "visible"};
  const promote = el => {
    Object.setPrototypeOf(el, FakeEl.prototype);
    for (const c of el.childNodes || []) if (c.nodeType === 1) promote(c);
    return el;
  };
  try {
    const tab = makeEl("a", {role: "tab", href: "https://x.com/i/history", "aria-selected": "true", "aria-label": "Bookmarks"}, ["Signets"]);
    const heading = makeEl("h1", {role: "heading"}, ["Bookmarks"]);
    globalThis.location = {href: "https://x.com/i/history"};
    globalThis.document = {
      querySelector: sel => (sel.includes("aria-selected") ? tab : null),
      querySelectorAll: sel => (sel.includes("h1") ? [heading] : []),
    };
    assert.equal(globalThis.JianPosts.onBookmarks(), true);

    // Image-only quote post preserved in snapshotOf.
    const mainTime = makeEl("time", {}, ["1h"]);
    const mainLink = makeEl("a", {href: "https://x.com/alice/status/100"}, [mainTime]);
    const quoteImg = makeEl("img", {src: "https://pbs.twimg.com/media/q1.jpg"});
    const quotePhoto = makeEl("div", {"data-testid": "tweetPhoto"}, [quoteImg]);
    const quoteLink = makeEl("a", {href: "https://x.com/bob/status/200"}, [makeEl("time", {}, ["2h"])]);
    const quoteUser = makeEl("div", {"data-testid": "User-Name"}, [makeEl("span", {}, ["Bob"]), makeEl("a", {href: "https://x.com/bob"}, ["@bob"])]);
    const quote = makeEl("div", {role: "link"}, [quoteUser, quoteLink, quotePhoto]);
    const mainUser = makeEl("div", {"data-testid": "User-Name"}, [makeEl("span", {}, ["Alice"]), makeEl("a", {href: "https://x.com/alice"}, ["@alice"])]);
    const mainCard = promote(makeEl("article", {"data-testid": "tweet"}, [mainUser, mainLink, makeEl("div", {"data-testid": "tweetText"}, ["Check this"]), quote]));
    const snap = globalThis.JianPosts.snapshotOf(mainCard, {scope: "card"});
    assert.ok(snap.quote);
    assert.equal(snap.quote.id, "200");
    assert.equal(snap.quote.text, "[图片]");
    assert.ok(snap.media.some(m => m.owner === "200" && m.url === "https://pbs.twimg.com/media/q1.jpg"));

    // loadedBookmarks scans past 20 cards and supports offset/limit pagination.
    const cards = Array.from({length: 25}, (_, i) => {
      const id = String(1000 + i);
      return promote(makeEl("article", {"data-testid": "tweet"}, [
        makeEl("a", {href: `https://x.com/alice/status/${id}`}, [makeEl("time", {}, ["1h"])]),
        makeEl("div", {"data-testid": "tweetText"}, [`Post ${i}`]),
        makeEl("button", {"data-testid": "removeBookmark"}, ["Remove"]),
      ]));
    });
    // Wire button.matches for "button, [role=button]"
    for (const c of cards) {
      const btn = c.querySelector('[data-testid="removeBookmark"]');
      const orig = btn.matches.bind(btn);
      btn.matches = sel => sel.includes("button") || orig(sel);
    }
    globalThis.location = {href: "https://x.com/i/bookmarks"};
    globalThis.document = {
      querySelector: () => null,
      querySelectorAll: sel => (sel.includes("article") ? cards : []),
    };
    assert.equal(globalThis.JianPosts.loadedBookmarks().length, 25);
    assert.equal(globalThis.JianPosts.loadedBookmarks({offset: 20, limit: 10}).length, 5);

    // isThreadStop: non-article promo span containing "More replies" prefix must NOT cut off thread.
    const reply1 = promote(makeEl("article", {"data-testid": "tweet"}, [
      makeEl("div", {"data-testid": "User-Name"}, [makeEl("span", {}, ["Alice"]), makeEl("a", {href: "https://x.com/alice"}, ["@alice"])]),
      makeEl("a", {href: "https://x.com/alice/status/101"}, [makeEl("time", {}, ["1h"])]),
      makeEl("div", {"data-testid": "tweetText"}, ["Thread reply 1"]),
    ]));
    const promoCell = promote(makeEl("div", {"data-testid": "cellInnerDiv"}, [
      makeEl("span", {}, ["More replies below from verified users"]),
      reply1,
    ]));
    const mainCell = promote(makeEl("div", {"data-testid": "cellInnerDiv"}, [mainCard]));
    const stopCell = promote(makeEl("div", {"data-testid": "cellInnerDiv"}, [makeEl("h2", {role: "heading"}, ["Discover more"])]));
    const afterStop = promote(makeEl("article", {"data-testid": "tweet"}, [
      makeEl("div", {"data-testid": "User-Name"}, [makeEl("span", {}, ["Bob"]), makeEl("a", {href: "https://x.com/bob"}, ["@bob"])]),
      makeEl("a", {href: "https://x.com/bob/status/999"}, [makeEl("time", {}, ["1h"])]),
      makeEl("div", {"data-testid": "tweetText"}, ["Should not be captured"]),
    ]));
    const afterStopCell = promote(makeEl("div", {"data-testid": "cellInnerDiv"}, [afterStop]));
    const col = promote(makeEl("div", {"data-testid": "primaryColumn"}, [mainCell, promoCell, stopCell, afterStopCell]));
    const wireSiblings = parent => {
      const ch = parent.children;
      for (let i = 0; i < ch.length; i++) {
        ch[i].parentElement = parent;
        ch[i].nextElementSibling = ch[i + 1] || null;
        for (const sub of ch[i].querySelectorAll("article")) sub.parentElement = ch[i];
      }
    };
    wireSiblings(col);
    globalThis.location = {href: "https://x.com/alice/status/100"};
    globalThis.document = {
      querySelector: sel => (sel.includes("primaryColumn") ? col : null),
      querySelectorAll: () => [],
    };
    const detailSnap = globalThis.JianPosts.snapshotOf(mainCard, {scope: "detail"});
    assert.equal(detailSnap.replies.length, 1);
    assert.equal(detailSnap.replies[0].id, "101");
    assert.equal(detailSnap.comments.length, 0);
  } finally {
    globalThis.location = prevLocation;
    globalThis.document = prevDoc;
    globalThis.Node = prevNode;
    globalThis.HTMLElement = prevHTMLElement;
    globalThis.getComputedStyle = prevGcs;
  }
});

test("Codex #5: dedup compares full v3 body and v2 notes/tags without dropping edits", async () => {
  status = "retry";
  // v3: same URL, same block count, edited body text must NOT be dropped as duplicate.
  const v3a = {
    mode: "page_rich",
    url: "https://example.org/edited",
    title: "Title",
    blocks: [{type: "paragraph", text: "Version A"}],
  };
  const v3b = {
    mode: "page_rich",
    url: "https://example.org/edited",
    title: "Title",
    blocks: [{type: "paragraph", text: "Version B"}],
  };
  assert.equal((await enqueue([v3a])).status, "queued");
  await drain(false);
  assert.equal((await enqueue([v3a])).status, "already_queued");
  assert.equal((await enqueue([v3b])).status, "queued");
  assert.equal(local.queue.length, 2);

  // v2: same post snapshot, changed note or tags must NOT be dropped as duplicate.
  const baseSnap = {
    url: "https://x.com/alice/status/555",
    scope: "card",
    main: {id: "555", handle: "alice", author_name: "Alice", text: "Body", expanded: true},
    replies: [], comments: [], media: [], has_video: false, truncated: false,
  };
  const v2a = {mode: "post_rich", snapshot: baseSnap, note: "First note", tags: ["a", "b"]};
  const v2SameReorderedTags = {mode: "post_rich", snapshot: baseSnap, note: "First note", tags: ["b", "a"]};
  const v2EditedNote = {mode: "post_rich", snapshot: baseSnap, note: "Second note", tags: ["a", "b"]};
  const v2EditedTags = {mode: "post_rich", snapshot: baseSnap, note: "First note", tags: ["a", "c"]};
  assert.equal((await enqueue([v2a])).status, "queued");
  await drain(false);
  assert.equal((await enqueue([v2SameReorderedTags])).status, "already_queued");
  assert.equal((await enqueue([v2EditedNote])).status, "queued");
  assert.equal((await enqueue([v2EditedTags])).status, "queued");
  assert.equal(local.queue.length, 5);
});

test("Codex #6: stale needs_content receipt never deletes a bookmark_visible row upgraded in flight", async () => {
  await switchSync(true, true, true, false);
  const {ticket} = local;
  const url = "https://x.com/alice/status/888";
  const prevSend = globalThis.chrome.runtime.sendNativeMessage;
  let releaseFirst;
  let saveCalls = 0;
  let firstStartedResolve;
  const firstStarted = new Promise(resolve => { firstStartedResolve = resolve; });

  globalThis.chrome.runtime.sendNativeMessage = async (_host, msg) => {
    delivered.push(msg);
    if (msg.op === "save" && msg.url === url) {
      saveCalls++;
      if (saveCalls === 1) {
        firstStartedResolve();
        await new Promise(resolve => { releaseFirst = resolve; });
        return {v: 1, status: "needs_content"};
      }
      return {v: 1, status: "updated"};
    }
    return {v: 1, status: "saved"};
  };
  try {
    const sender = {
      id: extensionId, origin: "https://x.com", url: "https://x.com/i/bookmarks", frameId: 0,
      tab: {id: 1, url: "https://x.com/i/bookmarks"},
    };
    assert.equal((await send({kind: "bookmark", url, text: "", ticket}, sender)).status, "queued");
    await firstStarted;
    assert.equal(local.queue[0].rev, 1);

    // While the empty-body save is in flight, another tab supplies the full body.
    const up = await send({kind: "bookmark", url, text: "Loaded full body", ticket}, sender);
    assert.equal(up.status, "queued");
    assert.equal(local.queue.length, 1);
    assert.equal(local.queue[0].rev, 2);
    assert.equal(local.queue[0].packet.text, "Loaded full body");

    // Release the stale needs_content receipt; rev 2 must survive and deliver cleanly.
    releaseFirst();
    await drain(false);
    assert.equal(saveCalls, 2);
    const saveTexts = delivered.filter(m => m.op === "save" && m.url === url).map(m => m.text || "");
    assert.deepEqual(saveTexts, ["", "Loaded full body"]);
    assert.equal(local.queue.length, 0);
    assert.equal(local.last.status, "updated");
    assert.ok(!(session.waitingText || []).includes("888"));
  } finally {
    globalThis.chrome.runtime.sendNativeMessage = prevSend;
  }
});
