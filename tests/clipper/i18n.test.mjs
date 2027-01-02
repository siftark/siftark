// Comprehensive bilingual i18n verification for Siftark browser extension (zh-CN / en-US).
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {afterEach, beforeEach, test} from "node:test";
import {fileURLToPath} from "node:url";

const extensionId = "lelolfnjjhaojeebbomcagliehhmninm";
const extension = `chrome-extension://${extensionId}/`;
const local = {};
const session = {};
const alarms = new Map();
const menuLog = [];
const titleLog = [];
const storageListeners = [];
let onInstalledListener;
let onStartupListener;

function area(store, areaName) {
  return {
    async get(keys) {
      return structuredClone(Object.fromEntries([keys].flat().map(k => [k, store[k]])));
    },
    async set(update) {
      const changes = {};
      for (const [k, v] of Object.entries(update)) {
        changes[k] = {oldValue: store[k], newValue: structuredClone(v)};
        store[k] = structuredClone(v);
      }
      if (areaName === "local") {
        for (const fn of storageListeners) fn(changes, "local");
      }
    },
    async remove(key) {
      delete store[key];
    },
    async setAccessLevel() {},
  };
}

const noopEvent = {addListener() {}};
globalThis.chrome = {
  runtime: {
    id: extensionId,
    getURL: p => extension + p,
    onMessage: noopEvent,
    onInstalled: {addListener(fn) { onInstalledListener = fn; }},
    onStartup: {addListener(fn) { onStartupListener = fn; }},
    async sendNativeMessage() { return {v: 1, status: "saved"}; },
  },
  storage: {
    local: area(local, "local"),
    session: area(session, "session"),
    onChanged: {addListener(fn) { storageListeners.push(fn); }},
  },
  contextMenus: {
    onClicked: noopEvent,
    async removeAll() { menuLog.length = 0; },
    create(spec) { menuLog.push(spec); },
  },
  action: {
    async setBadgeBackgroundColor() {},
    async setBadgeText() {},
    async setTitle(t) { titleLog.push(t.title); },
  },
  alarms: {
    onAlarm: noopEvent,
    get: name => alarms.has(name),
    create: (name, opts) => { alarms.set(name, opts); },
    clear: name => alarms.delete(name),
  },
};

const {
  DEFAULT_LOCALE,
  MESSAGES,
  SUPPORTED_LOCALES,
  applyI18nToDom,
  getLocale,
  normalizeLocale,
  pick,
  setLocale,
  t,
} = await import("../../browser-extension/i18n.js");
const {
  collectorHintFor,
  collectorLabelFor,
  setCollectorsForTest,
} = await import("../../browser-extension/collectors.js");
const {
  formatSettledToast,
  rebuildContextMenus,
} = await import("../../browser-extension/background.js");
const {reconcileBadge} = await import("../../browser-extension/outbox.js");

const CJK_RE = /[\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]/;
const here = path.dirname(fileURLToPath(import.meta.url));
const extDir = path.resolve(here, "../../browser-extension");

beforeEach(() => {
  for (const store of [local, session]) for (const k of Object.keys(store)) delete store[k];
  alarms.clear();
  menuLog.length = 0;
  titleLog.length = 0;
  setCollectorsForTest();
});

afterEach(() => {
  setCollectorsForTest();
});

test("100% ZH/EN key parity, placeholder parity, and zero CJK characters in en-US dictionary", () => {
  assert.equal(DEFAULT_LOCALE, "zh-CN");
  assert.deepEqual(SUPPORTED_LOCALES, ["zh-CN", "en-US"]);

  const zhKeys = Object.keys(MESSAGES["zh-CN"]).sort();
  const enKeys = Object.keys(MESSAGES["en-US"]).sort();
  assert.deepEqual(enKeys, zhKeys);
  assert.ok(zhKeys.length >= 100, `expected comprehensive dictionary, got ${zhKeys.length}`);

  const placeholderRe = /\{([A-Za-z0-9_]+)\}/g;
  for (const key of zhKeys) {
    const zh = MESSAGES["zh-CN"][key];
    const en = MESSAGES["en-US"][key];
    assert.equal(typeof zh, "string", key);
    assert.equal(typeof en, "string", key);
    assert.ok(zh.length > 0, `empty zh-CN value for ${key}`);
    assert.ok(en.length > 0, `empty en-US value for ${key}`);
    assert.equal(CJK_RE.test(en), false, `CJK found in en-US[${key}]: ${en}`);

    const zhParams = [...zh.matchAll(placeholderRe)].map(m => m[1]).sort();
    const enParams = [...en.matchAll(placeholderRe)].map(m => m[1]).sort();
    assert.deepEqual(enParams, zhParams, `placeholder mismatch for ${key}`);
  }
});

test("normalizeLocale, getLocale, setLocale, t, pick, and applyI18nToDom work cleanly", async () => {
  assert.equal(normalizeLocale(undefined), "zh-CN");
  assert.equal(normalizeLocale("zh"), "zh-CN");
  assert.equal(normalizeLocale("zh-CN"), "zh-CN");
  assert.equal(normalizeLocale("en"), "en-US");
  assert.equal(normalizeLocale("en-US"), "en-US");
  assert.equal(normalizeLocale("en_GB"), "en-US");

  assert.equal(await getLocale(), "zh-CN");
  assert.equal(await setLocale("en"), "en-US");
  assert.equal(local.ui_language, "en-US");
  assert.equal(await getLocale(), "en-US");
  assert.equal(pick("zh-CN", "中文", "English"), "中文");
  assert.equal(pick("en-US", "中文", "English"), "English");
  assert.equal(t("en-US", "mode.selectionHint", {count: 42}), "Saves only the 42 selected characters (up to 8,000).");

  // Minimal DOM mock for applyI18nToDom.
  const makeNode = attrs => {
    const store = {...attrs};
    return {
      textContent: "",
      placeholder: "",
      title: "",
      getAttribute: k => store[k] ?? null,
      setAttribute(k, v) { store[k] = String(v); },
      attrs: store,
    };
  };
  const titleNode = makeNode({"data-i18n": "popup.title"});
  const brandNode = makeNode({"data-i18n": "header.brand"});
  const noteNode = makeNode({
    "data-i18n-placeholder": "clip.notePlaceholder",
    "data-i18n-aria-label": "clip.noteAria",
  });
  const btnNode = makeNode({"data-i18n-title": "mode.selectionDisabledTitle"});
  const fakeDoc = {
    documentElement: {lang: "zh-CN"},
    title: "纸燕 · 浏览器剪藏",
    querySelector: sel => (sel === "title[data-i18n]" ? titleNode : null),
    querySelectorAll: sel => ({
      "[data-i18n]": [titleNode, brandNode],
      "[data-i18n-placeholder]": [noteNode],
      "[data-i18n-aria-label]": [noteNode],
      "[data-i18n-title]": [btnNode],
    }[sel] || []),
  };

  applyI18nToDom(fakeDoc, "en-US");
  assert.equal(fakeDoc.documentElement.lang, "en-US");
  assert.equal(fakeDoc.title, "Siftark · Web Clipper");
  assert.equal(brandNode.textContent, "Siftark");
  assert.equal(noteNode.placeholder, "Add a note…");
  assert.equal(noteNode.attrs["aria-label"], "Personal note");
  assert.equal(btnNode.title, "Select text on the page first");
});

test("popup.html, popup.css, and popup.js i18n wiring and UX static checks", () => {
  const html = fs.readFileSync(path.join(extDir, "popup.html"), "utf8");
  const css = fs.readFileSync(path.join(extDir, "popup.css"), "utf8");
  const js = fs.readFileSync(path.join(extDir, "popup.js"), "utf8");

  // Every data-i18n* key in popup.html must exist in both zh-CN and en-US dictionaries.
  const keys = [...html.matchAll(/data-i18n(?:-[a-z-]+)?="([^"]+)"/g)].map(m => m[1]);
  assert.ok(keys.length >= 20);
  for (const key of keys) {
    assert.ok(key in MESSAGES["zh-CN"], `missing zh-CN key in popup.html: ${key}`);
    assert.ok(key in MESSAGES["en-US"], `missing en-US key in popup.html: ${key}`);
  }

  // Zero-FOUC Chinese default text + compact language toggle + collapsed Note+Tags.
  assert.match(html, /<html lang="zh-CN">/);
  assert.match(html, /id="lang-toggle"/);
  assert.match(html, /id="extra-toggle"/);
  assert.match(html, /id="extra-fields"[^>]*hidden/);

  // CSS overrides for en-US queue panel Show/Hide pseudo-element.
  assert.match(css, /html\[lang="en-US"\]\s+\.queue-panel\s+summary::after\s*\{\s*content:\s*"Show"/);
  assert.match(css, /html\[lang="en-US"\]\s+\.queue-panel\[open\]\s+summary::after\s*\{\s*content:\s*"Hide"/);

  // Popup UX checks: locale-aware time, rich default on X, focus #save, Cmd/Ctrl+Enter, skip inspect.
  assert.match(js, /toLocaleTimeString\(currentLocale/);
  assert.match(js, /defaultMode = selectionCount \? "selection" : "rich"/);
  assert.match(js, /\$\("save"\)\.focus\(/);
  assert.match(js, /metaKey \|\| event\.ctrlKey/);
  assert.match(js, /clipKind !== "video_ingest" && clipKind !== "link_only"/);
});

test("bilingual collectorLabelFor/collectorHintFor and zero CJK in EN toasts, context menus, and action titles", async () => {
  const ytUrl = "https://www.youtube.com/watch?v=dQw4w9WgXcQ";
  assert.equal(collectorLabelFor(ytUrl, "zh-CN"), "YouTube 视频");
  assert.equal(collectorLabelFor(ytUrl, "en-US"), "YouTube Video");
  assert.equal(CJK_RE.test(collectorLabelFor(ytUrl, "en-US")), false);
  assert.equal(CJK_RE.test(collectorHintFor(ytUrl, "en-US")), false);

  // Custom collector supporting both labelEn/hintEn strings and (url, locale) functions.
  setCollectorsForTest([
    {
      id: "en-static",
      hosts: ["static.example.org"],
      label: "示例视频",
      labelEn: "Sample Video",
      hint: "中文提示",
      hintEn: "English hint",
    },
    {
      id: "en-fn",
      hosts: ["fn.example.org"],
      label: (_url, loc) => (loc === "en-US" ? "Dynamic Article" : "动态文章"),
      hint: (_url, loc) => (loc === "en-US" ? "Dynamic EN hint" : "动态中文提示"),
    },
  ]);
  assert.equal(collectorLabelFor("https://static.example.org/1", "en-US"), "Sample Video");
  assert.equal(collectorHintFor("https://static.example.org/1", "en-US"), "English hint");
  assert.equal(collectorLabelFor("https://fn.example.org/1", "en-US"), "Dynamic Article");
  assert.equal(collectorHintFor("https://fn.example.org/1", "en-US"), "Dynamic EN hint");
  assert.equal(collectorLabelFor("https://fn.example.org/1", "zh-CN"), "动态文章");

  // English settled toasts across every status & mode have zero CJK.
  setCollectorsForTest();
  const snapshots = [
    {status: "saved", savedAs: "video_ingest", queuedCapture: true, url: ytUrl},
    {status: "saved", savedAs: "video_ingest", queuedCapture: false, url: ytUrl},
    {status: "saved", savedAs: "page_rich", imagesSaved: 4, imagesFailed: 1, url: "https://example.org/a"},
    {status: "saved", savedAs: "page_rich", imagesSaved: 0, imagesFailed: 0, url: "https://example.org/a"},
    {status: "updated", savedAs: "page_rich", url: "https://example.org/a"},
    {status: "excerpt", savedAs: "selection", url: "https://example.org/a"},
    {status: "linked", savedAs: "link", url: "https://example.org/a"},
    {status: "file_registered", savedAs: "link", url: "https://example.org/a.pdf"},
    {status: "annotated", savedAs: "page_rich", url: "https://example.org/a"},
    {status: "exists", savedAs: "page_rich", url: "https://example.org/a"},
    {status: "kept", savedAs: "post_rich", url: "https://x.com/alice/status/1"},
    {status: "removed", savedAs: "page_rich", url: "https://example.org/a"},
    {status: "blocked", savedAs: "link", url: "https://example.org/a"},
    {status: "needs_content", savedAs: "post_rich", url: "https://x.com/alice/status/1"},
  ];
  for (const snap of snapshots) {
    const toast = formatSettledToast(snap, "en-US");
    assert.ok(toast.message.length > 0);
    assert.equal(CJK_RE.test(toast.message), false, `CJK in EN toast (${snap.status}/${snap.savedAs}): ${toast.message}`);
  }
  assert.equal(formatSettledToast({status: "removed", savedAs: "page_rich"}, "en-US").tone, "warn");
  assert.match(formatSettledToast({status: "removed", savedAs: "page_rich"}, "en-US").message, /removed/i);
  assert.equal(formatSettledToast({status: "file_registered", savedAs: "link"}, "en-US").tone, "good");

  // Live rebuild of contextMenus & action title on storage.onChanged["ui_language"].
  await onInstalledListener({reason: "update"});
  assert.equal(menuLog.length, 3);
  assert.equal(menuLog.find(m => m.id === "page").title, "剪藏此页（正文或视频）");

  await setLocale("en-US");
  // Wait a microtask tick for async storage listener callbacks.
  await new Promise(r => setTimeout(r, 10));
  assert.equal(menuLog.length, 3);
  for (const item of menuLog) {
    assert.equal(CJK_RE.test(item.title), false, `CJK in EN context menu: ${item.title}`);
  }
  assert.equal(menuLog.find(m => m.id === "page").title, "Clip this page (article or video)");
  assert.equal(titleLog.at(-1), "Save to Siftark");
  assert.equal(CJK_RE.test(titleLog.at(-1)), false);

  // onStartup also rebuilds context menus in active locale.
  menuLog.length = 0;
  await onStartupListener();
  assert.equal(menuLog.find(m => m.id === "link").title, "Save link to Siftark");

  // Switching back to zh-CN restores Chinese menus & action title immediately.
  await setLocale("zh-CN");
  await new Promise(r => setTimeout(r, 10));
  assert.equal(menuLog.find(m => m.id === "page").title, "剪藏此页（正文或视频）");
  assert.equal(titleLog.at(-1), "收进纸燕");
  await rebuildContextMenus("en-US");
  assert.equal(menuLog.find(m => m.id === "selection").title, "Clip selection to Siftark");
  await reconcileBadge();
});
