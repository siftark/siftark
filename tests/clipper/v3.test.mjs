// Verify v3 rich page protocol, URL validation, secret redaction, and rasterizer budget helpers.
import assert from "node:assert/strict";
import {beforeEach, test} from "node:test";

const extension = "chrome-extension://lelolfnjjhaojeebbomcagliehhmninm/";
const local = {};
const session = {};
const delivered = [];
const alarms = new Set();
let status;

function area(store) {
  return {
    async get(keys) {
      return structuredClone(Object.fromEntries([keys].flat().map(k => [k, store[k]])));
    },
    async set(update) { Object.assign(store, structuredClone(update)); },
    async remove(key) { delete store[key]; },
    async setAccessLevel() {}
  };
}
const event = {addListener() {}};
globalThis.chrome = {
  runtime: {
    id: extension.split("/")[2],
    getURL: path => extension + path,
    onMessage: {addListener() {}},
    onInstalled: {addListener() {}},
    onStartup: event,
    async sendNativeMessage(_host, message) {
      delivered.push(message);
      return {v: 1, status: typeof status === "function" ? status(message) : status};
    },
  },
  storage: {local: area(local), session: area(session)},
  contextMenus: {onClicked: event, async removeAll() {}, create() {}},
  action: {async setBadgeBackgroundColor() {}, async setBadgeText() {}},
  alarms: {onAlarm: event, get: name => alarms.has(name), create: name => alarms.add(name),
    clear: name => alarms.delete(name)},
};

await import("../../browser-extension/raster.js");
const {drain, enqueue} = await import("../../browser-extension/outbox.js");
const {allowedUrl, canonicalizeClipUrl, payload} = await import("../../browser-extension/validation.js");

beforeEach(async () => {
  await drain();
  for (const store of [local, session]) for (const key of Object.keys(store)) delete store[key];
  delivered.length = 0;
  alarms.clear();
  status = "saved";
});

test("canonicalizeClipUrl preserves non-plugin URLs and blocks credential query params", () => {
  const clean = "https://example.org/articles/clean-read";
  assert.equal(canonicalizeClipUrl(clean), clean);
  assert.equal(allowedUrl(clean), true);
  const withToken = "https://example.org/s?sn=AbCdEf12345&token=secret123";
  assert.equal(canonicalizeClipUrl(withToken), withToken);
  assert.equal(allowedUrl(withToken), false);
  assert.equal(allowedUrl("https://example.org/explore/123?access_token=SECRET"), false);
});

test("v3 payload enforces chart budget and UTF-8 768 KiB cap deterministically", () => {
  const tinyPng = Buffer.alloc(64, 1).toString("base64");
  const bigPng = Buffer.alloc(200 * 1024, 2).toString("base64");
  const checked = payload({
    mode: "page_rich",
    url: "https://example.org/post",
    title: "Chart Test",
    blocks: [
      {type: "paragraph", text: "正文段落"},
      {type: "figure", ref: 1, alt: "chart1"},
      {type: "figure", ref: 2, alt: "chart2"},
    ],
    media: [
      {ordinal: 1, role: "chart", png_b64: tinyPng, alt: "chart1"},
      {ordinal: 2, role: "chart", png_b64: bigPng, alt: "chart2"},
      {ordinal: 3, role: "chart", png_b64: bigPng, alt: "chart3"},
    ],
  });
  assert.ok(checked.packet);
  assert.equal(checked.packet.v, 3);
  assert.equal(checked.packet.media.length, 2);
  assert.equal(checked.packet.unavailable.length, 1);
  assert.equal(checked.packet.unavailable[0].reason, "budget_exceeded");
});

test("v3 queue item against v2 host returns upgrade_required and does not block v1 items", async () => {
  status = msg => {
    if (msg.op === "capabilities" && msg.target === "v3") return "v2";
    return "saved";
  };
  await enqueue([
    {
      mode: "page_rich",
      url: "https://example.org/rich",
      blocks: [{type: "paragraph", text: "富文本内容"}],
      media: [],
    },
    {
      mode: "link",
      url: "https://example.org/plain",
      title: "普通链接",
    },
  ]);
  await drain(true);
  assert.equal(local.queue.length, 1);
  assert.equal(local.queue[0].packet.v, 3);
  assert.ok(delivered.some(m => m.v === 1 && m.mode === "link" && m.url === "https://example.org/plain"));
  assert.equal(local.last.status, "upgrade_required");

  // Once the host upgrades to v3, the queued rich page delivers cleanly.
  status = msg => {
    if (msg.op === "capabilities" && msg.target === "v3") return "v3";
    return "saved";
  };
  delivered.length = 0;
  await drain(true);
  assert.equal(local.queue.length, 0);
  assert.ok(delivered.some(m => m.v === 3 && m.mode === "page_rich"));
  assert.equal(local.last.status, "saved");
});

test("raster.fitChartPayloads enforces max count and byte budget", () => {
  const {fitChartPayloads, boundedSize} = globalThis.JianRaster;
  const scaled = boundedSize(4000, 2000, 1600);
  assert.deepEqual(scaled, {width: 1600, height: 800});
  const charts = Array.from({length: 8}, (_, i) => ({
    ordinal: i + 1,
    png_b64: "AAAA",
    bytes: 50 * 1024,
  }));
  const fitted = fitChartPayloads(charts, 180 * 1024);
  assert.equal(fitted.kept.length, 3);
  assert.equal(fitted.dropped.length, 5);
});

test("readRichPage walks visible childNodes, preserves nested images, converts tables to table_row, and marks truncation", async () => {
  const {readRichPage} = await import("../../browser-extension/capture.js");
  function makeEl(tag, attrs = {}, children = [], style = {}) {
    const el = {
      nodeType: 1,
      tagName: tag.toUpperCase(),
      attrs,
      childNodes: [],
      style: {display: "block", visibility: "visible", opacity: "1", contentVisibility: "visible", fontSize: "16px", ...style},
      getAttribute: k => attrs[k] ?? null,
      matches(sel) {
        if (sel.includes("[hidden]") && "hidden" in attrs) return true;
        if (sel.includes("aria-hidden=true") && attrs["aria-hidden"] === "true") return true;
        if (sel.includes("[contenteditable]") && attrs.contenteditable !== undefined && attrs.contenteditable !== "false") return true;
        return sel.split(",").map(s => s.trim().toLowerCase()).includes(tag.toLowerCase());
      },
      closest(sel) {
        let cur = this;
        while (cur) {
          if (cur.matches?.(sel)) return cur;
          cur = cur.parentNode;
        }
        return null;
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
    };
    for (const c of children) {
      if (typeof c === "string") {
        el.childNodes.push({nodeType: 3, nodeValue: c, parentNode: el});
      } else {
        c.parentNode = el;
        el.childNodes.push(c);
      }
    }
    return el;
  }

  const nestedImg = makeEl("img", {"data-src": "https://cdn.example.org/nested.png", alt: "嵌套图"}, [], {display: "inline"});
  const hiddenSpan = makeEl("span", {hidden: ""}, ["SECRET_HIDDEN"], {display: "inline"});
  const editableSpan = makeEl("span", {contenteditable: "true"}, ["SECRET_EDIT"], {display: "inline"});
  const linkWrap = makeEl("a", {href: "https://example.org"}, [nestedImg], {display: "inline"});
  const para = makeEl("p", {}, ["可见正文 ", hiddenSpan, editableSpan, linkWrap]);
  const directDiv = makeEl("div", {}, ["div直接文本"]);
  const pre = makeEl("pre", {}, ["line1\n", hiddenSpan, "line2"]);
  const tr1 = makeEl("tr", {}, [makeEl("th", {}, ["列A"]), makeEl("th", {}, ["列B"])]);
  const tr2 = makeEl("tr", {}, [makeEl("td", {}, ["值1"]), makeEl("td", {}, ["值2"])]);
  const table = makeEl("table", {}, [tr1, tr2]);
  const manyParas = Array.from({length: 605}, (_, i) => makeEl("p", {}, [`P${i}`]));
  const article = makeEl("article", {}, [makeEl("h1", {}, ["主标题"]), directDiv, para, pre, table]);
  const longArticle = makeEl("article", {}, manyParas);

  const prevLocation = globalThis.location;
  const prevDoc = globalThis.document;
  const prevGcs = globalThis.getComputedStyle;
  globalThis.location = {href: "https://example.org/post"};
  globalThis.getComputedStyle = el => el.style;
  globalThis.document = {
    title: "测试页",
    body: article,
    querySelector: () => null,
    querySelectorAll: sel => (sel === "article" ? [article] : []),
  };
  try {
    const res = await readRichPage();
    assert.ok(res.blocks.some(b => b.type === "paragraph" && b.text === "div直接文本"));
    assert.ok(res.blocks.some(b => b.type === "figure" && b.alt === "嵌套图"));
    assert.ok(res.media.some(m => m.url === "https://cdn.example.org/nested.png"));
    assert.ok(res.blocks.some(b => b.type === "table_row" && b.text.includes("列A")));
    assert.ok(!res.blocks.some(b => b.type === "table"));
    const joined = JSON.stringify(res.blocks);
    assert.ok(!joined.includes("SECRET_HIDDEN"));
    assert.ok(!joined.includes("SECRET_EDIT"));

    globalThis.document.querySelectorAll = sel => (sel === "article" ? [longArticle] : []);
    const trunc = await readRichPage();
    assert.equal(trunc.blocks.length, 600);
    assert.equal(trunc.truncated, true);

    // Hidden element matching an optional title selector must never leak into title.
    // Nested media inside <li> must be preserved, and filtered URL must record unavailable.
    const liImg = makeEl("img", {"data-src": "https://cdn.example.org/li.png", alt: "列表图"}, [], {display: "inline"});
    const liNode = makeEl("li", {}, ["列表项", makeEl("a", {href: "https://example.org"}, [liImg], {display: "inline"})]);
    const listArt = makeEl("article", {}, [makeEl("ul", {}, [liNode])]);
    const hiddenTitle = makeEl("h1", {id: "custom-title", hidden: ""}, ["SECRET_TITLE"]);
    globalThis.document.querySelector = sel => (sel === "#custom-title" ? hiddenTitle : null);
    globalThis.document.querySelectorAll = sel => (sel === "article" ? [listArt] : []);
    const listRes = await readRichPage({title: "#custom-title"});
    assert.equal(listRes.title, "测试页");
    assert.ok(listRes.media.some(m => m.url === "https://cdn.example.org/li.png"));

    const filtered = payload({
      mode: "page_rich",
      url: "https://example.org/p",
      blocks: [{type: "paragraph", text: "正文"}, {type: "figure", ref: 1}],
      media: [{ordinal: 1, role: "remote_image", url: "https://cdn.example.org/a?access_token=SEC"}],
    });
    assert.ok(filtered.packet.unavailable.some(u => u.ordinal === 1 && u.reason === "filtered"));

    // Valid ~user public_html URLs are allowed; ~/ home-dir paths are filtered cleanly.
    assert.equal(allowedUrl("https://cs.stanford.edu/~karpathy/blog.html"), true);
    assert.equal(allowedUrl("https://cdn.example.org/~/secrets/chart.png"), false);
    const tilde = payload({
      mode: "page_rich",
      url: "https://example.org/tilde",
      blocks: [{type: "paragraph", text: "正文仍在"}, {type: "figure", ref: 1}],
      media: [{ordinal: 1, role: "remote_image", url: "https://cdn.example.org/~/secrets/chart.png"}],
      note: "重要备注",
    });
    assert.ok(tilde.packet);
    assert.equal(tilde.packet.note, "重要备注");
    assert.ok(tilde.packet.blocks.some(b => b.type === "paragraph" && b.text === "正文仍在"));
    assert.ok(tilde.packet.unavailable.some(u => u.ordinal === 1 && u.reason === "filtered"));

    // Inline credential assignment is redacted in place; dropped blocks set truncated=true.
    const mixedText = payload({
      mode: "page_rich",
      url: "https://example.org/inline-secret",
      blocks: [
        {
          type: "paragraph",
          text: "说明文字 https://api.example.org/explore/abc?access_token=SECRET123&source=feed 后续说明",
        },
      ],
      media: [],
    });
    assert.ok(mixedText.packet);
    const keptText = mixedText.packet.blocks[0].text;
    assert.ok(keptText.includes("说明文字") && keptText.includes("后续说明"));
    assert.ok(keptText.includes("<redacted>"));
    assert.ok(!keptText.includes("SECRET123") && !keptText.includes("access_token"));

    const droppedOnly = payload({
      mode: "page_rich",
      url: "https://example.org/dropped-block",
      blocks: [
        {type: "paragraph", text: "正常段落"},
        {type: "paragraph", text: "access_token=SECRET123"},
      ],
      media: [],
    });
    assert.ok(droppedOnly.packet);
    assert.equal(droppedOnly.packet.blocks.length, 1);
    assert.equal(droppedOnly.packet.truncated, true);

    // Empty-value credential sample (access_token=) must not pass raw or drop note.
    const emptyCred = payload({
      mode: "page_rich",
      url: "https://example.org/empty-cred-example",
      blocks: [
        {type: "paragraph", text: "正常正文段落"},
        {type: "paragraph", text: "示例代码：?access_token= 后面填写令牌"},
        {type: "paragraph", text: "access_token="},
      ],
      media: [],
      note: "不能丢",
    });
    assert.ok(emptyCred.packet);
    assert.equal(emptyCred.packet.note, "不能丢");
    assert.equal(emptyCred.packet.truncated, true);
    assert.equal(emptyCred.packet.blocks.length, 2);
    assert.ok(emptyCred.packet.blocks[1].text.includes("<redacted>"));
    assert.ok(!JSON.stringify(emptyCred.packet.blocks).includes("access_token="));

    // v1 selection rejects empty access_token= before enqueue/clearing note.
    const v1Empty = payload({
      mode: "selection",
      url: "https://example.org/sel",
      text: "示例 access_token=",
      note: "不能丢的备注",
    });
    assert.deepEqual(v1Empty, {error: "blocked"});

    // v3 text block redacts percent-encoded credentials in place.
    const encBlock = payload({
      mode: "page_rich",
      url: "https://example.org/enc-block",
      blocks: [
        {
          type: "paragraph",
          text: "看这篇 https://api.example.org/#/explore/abc?access%5Ftoken=DEMO123&source=feed 笔记",
        },
      ],
      media: [],
    });
    assert.ok(encBlock.packet);
    const encText = encBlock.packet.blocks[0].text;
    assert.ok(encText.includes("看这篇") && encText.includes("笔记"));
    assert.ok(encText.includes("<redacted>"));
    assert.ok(!encText.includes("DEMO123") && !encText.includes("access%5Ftoken"));

    // Lone trailing % and escaped quotes inside JSON/code snippets.
    const lonePct = payload({
      mode: "page_rich",
      url: "https://example.org/lone-pct",
      blocks: [{type: "paragraph", text: "?access%5Ftoken=DEMO123，完成率100%"}],
      media: [],
    });
    assert.ok(lonePct.packet);
    const pctText = lonePct.packet.blocks[0].text;
    assert.ok(pctText.includes("完成率100%"));
    assert.ok(pctText.includes("<redacted>"));
    assert.ok(!pctText.includes("DEMO123") && !pctText.includes("access%5Ftoken"));

    const escQuote = payload({
      mode: "page_rich",
      url: "https://example.org/esc-quote",
      blocks: [{type: "paragraph", text: '参考 ?access%5Ftoken=\\"NOTE_VAL_999\\"'}],
      media: [],
    });
    assert.ok(escQuote.packet);
    const escText = escQuote.packet.blocks[0].text;
    assert.ok(escText.includes("参考") && escText.includes("<redacted>"));
    assert.ok(!escText.includes("NOTE_VAL_999") && !escText.includes("access%5Ftoken"));

    const v2Empty = payload({
      mode: "post_rich",
      snapshot: {
        url: "https://x.com/alice/status/123456",
        main: {id: "123456", handle: "alice", author_name: "Alice", text: "access_token="},
      },
    });
    assert.deepEqual(v2Empty, {error: "blocked"});
  } finally {
    globalThis.location = prevLocation;
    globalThis.document = prevDoc;
    globalThis.getComputedStyle = prevGcs;
  }
});
