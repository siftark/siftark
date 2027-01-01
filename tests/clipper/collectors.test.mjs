// Verify collectors.js plugin seam, host_config.js, and manifest.json OSS hygiene.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import {afterEach, beforeEach, test} from "node:test";
import {fileURLToPath} from "node:url";

const extensionId = "lelolfnjjhaojeebbomcagliehhmninm";
const extension = `chrome-extension://${extensionId}/`;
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
    async setAccessLevel() {},
  };
}
const event = {addListener() {}};
globalThis.chrome = {
  runtime: {
    id: extensionId,
    getURL: p => extension + p,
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
  alarms: {
    onAlarm: event,
    get: name => alarms.has(name),
    create: name => alarms.add(name),
    clear: name => alarms.delete(name),
  },
};

const {HOST_NAME} = await import("../../browser-extension/host_config.js");
const localDefaults = (await import("../../browser-extension/collectors.local.js")).default;
const {
  canonicalizeWithCollectors,
  extraShortLinkHosts,
  extraUnsafeKeys,
  matchCollector,
  metaSelectorsFor,
  setCollectorsForTest,
} = await import("../../browser-extension/collectors.js");
const {allowedUrl, canonicalizeClipUrl, payload} = await import("../../browser-extension/validation.js");
const {drain, enqueue} = await import("../../browser-extension/outbox.js");
const {readRichPage} = await import("../../browser-extension/capture.js");

beforeEach(async () => {
  await drain();
  for (const store of [local, session]) for (const key of Object.keys(store)) delete store[key];
  delivered.length = 0;
  alarms.clear();
  status = "saved";
  setCollectorsForTest();
});

afterEach(() => {
  setCollectorsForTest();
});

test("OSS defaults ship empty collectors, Siftark host name, and clean manifest key/ID", () => {
  assert.equal(HOST_NAME, "app.siftark.clipper");
  assert.deepEqual(localDefaults, []);
  assert.equal(matchCollector("https://example.org/post"), null);
  assert.equal(extraShortLinkHosts().size, 0);
  assert.deepEqual(extraUnsafeKeys(), []);

  const here = path.dirname(fileURLToPath(import.meta.url));
  const manifestPath = path.resolve(here, "../../browser-extension/manifest.json");
  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  assert.equal(manifest.name, "Siftark · 纸燕");
  assert.equal(manifest.version, "0.1.1");
  assert.ok(typeof manifest.key === "string" && manifest.key.length > 200);
  const der = Buffer.from(manifest.key, "base64");
  const digest = crypto.createHash("sha256").update(der).digest("hex").slice(0, 32);
  const derivedId = [...digest].map(ch => String.fromCharCode("a".charCodeAt(0) + parseInt(ch, 16))).join("");
  assert.equal(derivedId, extensionId);
  assert.equal(manifest.host_permissions, undefined);
});

test("custom collector hooks drive matching, canonicalization, extra unsafe keys, and shortlink probes", async () => {
  const pluginCollector = {
    id: "preprint",
    label: "Save Preprint",
    hint: "Save preprint article",
    hosts: ["preprints.example.org"],
    hostSuffixes: [".archive.example.org"],
    shortLinkHosts: ["go.example.org"],
    unsafeQueryKeys: ["custom_session_sig"],
    scriptFile: "preprint.js",
    readGlobal: "SiftarkPreprint",
    readMethod: "readPaper",
    metaSelectors: {
      title: "#paper-title",
      author: "#paper-author",
      publishedAt: "#paper-date",
      containers: ["#paper-body"],
    },
    canonicalize(input) {
      const u = new URL(input);
      if (u.hostname !== "preprints.example.org") return null;
      u.searchParams.delete("custom_session_sig");
      u.hash = "";
      return u.toString();
    },
  };
  setCollectorsForTest([pluginCollector]);

  assert.equal(matchCollector("https://preprints.example.org/p/42")?.id, "preprint");
  assert.equal(matchCollector("https://sub.archive.example.org/p/42")?.id, "preprint");
  assert.equal(matchCollector("https://unrelated.example.net/p/42"), null);
  assert.equal(metaSelectorsFor("https://preprints.example.org/p/42")?.title, "#paper-title");
  assert.deepEqual([...extraShortLinkHosts()], ["go.example.org"]);
  assert.deepEqual(extraUnsafeKeys(), ["custom_session_sig"]);

  const dirtyUrl = "https://preprints.example.org/p/42?custom_session_sig=SECRET99#frag";
  assert.equal(canonicalizeWithCollectors(dirtyUrl), "https://preprints.example.org/p/42");
  assert.equal(canonicalizeClipUrl(dirtyUrl), "https://preprints.example.org/p/42");
  assert.equal(allowedUrl(dirtyUrl), false);
  assert.equal(allowedUrl(canonicalizeClipUrl(dirtyUrl)), true);

  // Dynamic unsafe key blocks v1 selection and redacts v3 rich text blocks (including encoded forms).
  assert.deepEqual(
    payload({mode: "selection", url: "https://example.org/s", text: "custom_session_sig=SECRET99"}),
    {error: "blocked"},
  );
  const redacted = payload({
    mode: "page_rich",
    url: "https://example.org/doc",
    blocks: [{type: "paragraph", text: "Prefix custom%5Fsession%5Fsig=SECRET99 Suffix"}],
    media: [],
  });
  assert.ok(redacted.packet);
  assert.ok(redacted.packet.blocks[0].text.includes("<redacted>"));
  assert.ok(!redacted.packet.blocks[0].text.includes("SECRET99"));

  // Short-link host from plugin triggers v3_social capability check in outbox.js.
  status = msg => (msg.op === "capabilities" && msg.target === "v3_social" ? "v3_social" : "saved");
  await enqueue([{mode: "link", url: "https://go.example.org/abc"}]);
  await drain(true);
  assert.ok(delivered.some(m => m.op === "capabilities" && m.target === "v3_social"));
  assert.ok(delivered.some(m => m.op === "save" && m.url === "https://go.example.org/abc"));
});

test("readRichPage honors optional collector metaSelectors without hardcoding site DOM", async () => {
  function makeEl(tag, attrs = {}, children = []) {
    const el = {
      nodeType: 1,
      tagName: tag.toUpperCase(),
      attrs,
      childNodes: [],
      style: {display: "block", visibility: "visible", opacity: "1", contentVisibility: "visible", fontSize: "16px"},
      getAttribute: k => attrs[k] ?? null,
      matches(sel) {
        if (sel.includes("[hidden]") && "hidden" in attrs) return true;
        return sel.split(",").map(s => s.trim().toLowerCase()).includes(tag.toLowerCase());
      },
      closest() { return null; },
      querySelectorAll() { return []; },
      checkVisibility: () => true,
    };
    for (const c of children) {
      if (typeof c === "string") el.childNodes.push({nodeType: 3, nodeValue: c, parentNode: el});
      else { c.parentNode = el; el.childNodes.push(c); }
    }
    return el;
  }

  const titleEl = makeEl("h1", {id: "paper-title"}, ["Plugin Article Title"]);
  const authorEl = makeEl("span", {id: "paper-author"}, ["Ada Lovelace"]);
  const dateEl = makeEl("time", {id: "paper-date"}, ["2026-12-31"]);
  const bodyEl = makeEl("div", {id: "paper-body"}, [makeEl("p", {}, ["Structured body text."])]);

  const prevLocation = globalThis.location;
  const prevDoc = globalThis.document;
  const prevGcs = globalThis.getComputedStyle;
  globalThis.location = {href: "https://preprints.example.org/p/42"};
  globalThis.getComputedStyle = el => el.style;
  globalThis.document = {
    title: "Fallback Document Title",
    body: bodyEl,
    querySelector: sel => ({
      "#paper-title": titleEl,
      "#paper-author": authorEl,
      "#paper-date": dateEl,
    }[sel] ?? null),
    querySelectorAll: sel => (sel === "#paper-body" ? [bodyEl] : []),
  };
  try {
    const res = await readRichPage({
      title: "#paper-title",
      author: "#paper-author",
      publishedAt: "#paper-date",
      containers: ["#paper-body"],
    });
    assert.equal(res.title, "Plugin Article Title");
    assert.equal(res.author, "Ada Lovelace");
    assert.equal(res.published_at, "2026-12-31");
    assert.equal(res.blocks[0].text, "Structured body text.");
  } finally {
    globalThis.location = prevLocation;
    globalThis.document = prevDoc;
    globalThis.getComputedStyle = prevGcs;
  }
});
