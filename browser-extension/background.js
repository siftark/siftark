import "./posts.js";
import {
  cleanTitleWithCollectors,
  clipKindFor,
  collectorLabelFor,
  matchCollector,
  metaSelectorsFor,
  videoMetaConfigFor,
} from "./collectors.js";
import {readRichPage, readTab, readVideoMeta} from "./capture.js";
import {DEFAULT_LOCALE, LOCALE_STORAGE_KEY, getLocale, normalizeLocale, t} from "./i18n.js";
import {allowedUrl, canonicalizeClipUrl, hasRawUnsafeQuery, samePageUrl} from "./validation.js";
import {
  clearDraft,
  discardItem,
  drain,
  enqueue,
  getBlockedDraft,
  installBookmarks,
  listQueue,
  overview,
  pingHost,
  reconcileBadge,
  record,
  retryItem,
  switchSync,
  waitForFeedback,
} from "./outbox.js";

const TOAST_WAIT_MS = 12_000;
const GOOD_STATUSES = new Set([
  "saved", "updated", "linked", "excerpt", "annotated", "exists", "kept", "file_registered",
]);

function toastCaption(status, locale = DEFAULT_LOCALE) {
  const key = `toast.${status}`;
  const translated = t(locale, key);
  return translated !== key ? translated : t(locale, "toast.failed");
}

// Self-contained Shadow-DOM toast injected via chrome.scripting.executeScript.
// Shows ONLY safe status text/count and verifies the active document still matches expectedOriginPath.
function injectClipToast(payload) {
  if (payload.expectedOrigin && payload.expectedPath) {
    try {
      const normPath = p => p.replace(/\/+$/, "") || "/";
      if (location.origin !== payload.expectedOrigin ||
          normPath(location.pathname) !== normPath(payload.expectedPath)) {
        return;
      }
    } catch {
      return;
    }
  }
  const hostId = "__siftark_clip_toast__";
  const prev = document.getElementById(hostId);
  if (prev) {
    if (prev.__siftarkTimer) clearTimeout(prev.__siftarkTimer);
    prev.remove();
  }
  const rootParent = document.documentElement || document.body;
  if (!rootParent) return;
  const container = document.createElement("div");
  container.id = hostId;
  container.setAttribute("aria-live", "polite");
  const shadow = container.attachShadow({mode: "open"});
  const style = document.createElement("style");
  style.textContent = `
    :host {
      all: initial;
      position: fixed;
      top: 18px;
      right: 18px;
      z-index: 2147483647;
      pointer-events: none;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", sans-serif;
    }
    .toast {
      display: flex;
      align-items: flex-start;
      gap: 9px;
      max-width: 316px;
      padding: 11px 14px;
      border-radius: 12px;
      background: rgba(255, 255, 255, 0.9);
      color: #202125;
      border: 1px solid rgba(32, 33, 37, 0.12);
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.14);
      backdrop-filter: blur(14px);
      -webkit-backdrop-filter: blur(14px);
      font-size: 13px;
      line-height: 1.45;
      opacity: 0;
      transform: translateY(-6px);
      transition: opacity 180ms ease, transform 180ms ease;
    }
    .toast.show { opacity: 1; transform: translateY(0); }
    .dot {
      flex-shrink: 0;
      width: 8px;
      height: 8px;
      margin-top: 5px;
      border-radius: 50%;
      background: #28745e;
    }
    .toast[data-tone="warn"] .dot { background: #b56522; }
    .toast[data-tone="saving"] .dot { background: #365eb8; }
    .body { min-width: 0; }
    .title { font-weight: 600; }
    .sub {
      margin-top: 2px;
      font-size: 12px;
      color: #5c5f69;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      max-width: 268px;
    }
    @media (prefers-color-scheme: dark) {
      .toast {
        background: rgba(29, 29, 32, 0.9);
        color: #f3f3f5;
        border-color: rgba(255, 255, 255, 0.14);
        box-shadow: 0 12px 32px rgba(0, 0, 0, 0.42);
      }
      .dot { background: #76c5a5; }
      .toast[data-tone="warn"] .dot { background: #e5b762; }
      .toast[data-tone="saving"] .dot { background: #9db5ff; }
      .sub { color: #b1b2bb; }
    }
  `;
  const box = document.createElement("div");
  box.className = "toast";
  box.dataset.tone = payload.tone || "good";
  const dot = document.createElement("span");
  dot.className = "dot";
  const body = document.createElement("div");
  body.className = "body";
  const heading = document.createElement("div");
  heading.className = "title";
  heading.textContent = payload.message || "";
  body.append(heading);
  box.append(dot, body);
  shadow.append(style, box);
  rootParent.append(container);
  requestAnimationFrame(() => box.classList.add("show"));
  const duration = Number.isFinite(payload.durationMs) ? payload.durationMs : 2500;
  if (duration > 0) {
    container.__siftarkTimer = setTimeout(() => {
      box.classList.remove("show");
      setTimeout(() => container.remove(), 220);
    }, duration);
  }
}

async function showToast(tabId, {tone = "good", message = "", expectedUrl = "", durationMs = 2500} = {}) {
  if (!tabId || !message || typeof chrome.scripting?.executeScript !== "function") return;
  let expectedOrigin = "";
  let expectedPath = "";
  if (expectedUrl) {
    try {
      const parsed = new URL(expectedUrl);
      expectedOrigin = parsed.origin;
      expectedPath = parsed.pathname;
    } catch {
      expectedOrigin = "";
      expectedPath = "";
    }
  }
  try {
    await chrome.scripting.executeScript({
      target: {tabId},
      func: injectClipToast,
      args: [{tone, message, expectedOrigin, expectedPath, durationMs}],
    });
  } catch {
    /* Restricted browser pages (e.g. chrome://) cannot host scripts; badge/title carry status. */
  }
}

export function formatSettledToast(snapshot, locale = DEFAULT_LOCALE) {
  const loc = normalizeLocale(locale);
  const status = snapshot?.status || "failed";
  const mode = snapshot?.savedAs || snapshot?.mode || "";
  if (GOOD_STATUSES.has(status)) {
    let message = toastCaption(status, loc);
    if (status === "annotated") {
      message = toastCaption("annotated", loc);
    } else if (status === "kept") {
      message = `${toastCaption("kept", loc)} ✓`;
    } else if (status === "file_registered") {
      message = `${toastCaption("file_registered", loc)} ✓`;
    } else if (mode === "video_ingest") {
      const kind = collectorLabelFor(snapshot?.url || "", loc) || t(loc, "badge.video");
      if (snapshot?.queuedCapture) message = t(loc, "toast.videoQueued", {kind});
      else if (status === "exists") message = t(loc, "feedback.exists");
      else message = t(loc, "toast.videoSaved", {kind});
    } else if (mode === "page_rich") {
      if (status === "exists") {
        message = t(loc, "feedback.exists");
      } else if (snapshot?.imagesSaved > 0) {
        message = snapshot?.imagesFailed > 0
          ? t(loc, "toast.pageSavedWithImagesFailed", {
              saved: snapshot.imagesSaved,
              failed: snapshot.imagesFailed,
            })
          : t(loc, "toast.pageSavedWithImages", {saved: snapshot.imagesSaved});
      } else if (status === "updated") {
        message = `${toastCaption("updated", loc)} ✓`;
      } else {
        message = t(loc, "toast.pageSaved");
      }
    } else if (!message.endsWith("✓")) {
      message += " ✓";
    }
    return {tone: "good", message};
  }
  return {tone: "warn", message: toastCaption(status, loc)};
}

async function notifyOutcome(tabId, result, expectedUrl = "") {
  if (!result) return;
  const locale = await getLocale();
  if (result.status === "queued" && result.item?.id) {
    await showToast(tabId, {
      tone: "saving",
      message: t(locale, "toast.queued"),
      expectedUrl,
      durationMs: TOAST_WAIT_MS,
    });
    const settled = await waitForFeedback(result.item.id, result.item.rev, TOAST_WAIT_MS);
    if (settled) {
      const activeLocale = await getLocale();
      await showToast(tabId, {...formatSettledToast(settled, activeLocale), expectedUrl});
    }
    return;
  }
  const tone = result.status === "exists" ? "good"
    : result.status === "already_queued" ? "saving"
      : "warn";
  await showToast(tabId, {
    tone,
    message: toastCaption(result.status, locale),
    expectedUrl,
  });
}

async function clipActivePage(tab, pageUrl) {
  const safePageUrl = canonicalizeClipUrl(pageUrl);
  if (!tab?.id || tab.incognito || hasRawUnsafeQuery(pageUrl) || !allowedUrl(safePageUrl)) {
    const res = await record("unsupported");
    await notifyOutcome(tab?.id, res, pageUrl);
    return res;
  }
  const host = new URL(safePageUrl).hostname;
  if (JianPosts.isXHost(host)) {
    const url = JianPosts.permalink(pageUrl);
    if (!url) {
      const res = await record("unsupported");
      await notifyOutcome(tab.id, res, pageUrl);
      return res;
    }
    let item = {mode: "post", url};
    if (typeof chrome.tabs?.sendMessage === "function") {
      try {
        const snapRes = await chrome.tabs.sendMessage(tab.id, {kind: "postSnapshot"}, {frameId: 0});
        if (snapRes && snapRes.url === url && snapRes.snapshot) {
          item = {mode: "post_rich", url, snapshot: snapRes.snapshot};
        }
      } catch {
        /* Content script unavailable (e.g. tab opened prior to extension load); fall back to public post. */
      }
    }
    const res = await enqueue([item]);
    await notifyOutcome(tab.id, res, pageUrl);
    return res;
  }
  const kind = clipKindFor(pageUrl);
  if (kind === "link_only") {
    const title = cleanTitleWithCollectors(tab.title || "", safePageUrl);
    const res = await enqueue([{mode: "link", url: safePageUrl, title}]);
    await notifyOutcome(tab.id, res, pageUrl);
    return res;
  }
  try {
    if (kind === "video_ingest") {
      const videoMetaCfg = videoMetaConfigFor(pageUrl);
      const [meta] = await chrome.scripting.executeScript({
        target: {tabId: tab.id},
        func: readVideoMeta,
        ...(videoMetaCfg ? {args: [videoMetaCfg]} : {}),
      });
      if (!meta?.result?.url || !samePageUrl(meta.result.url, pageUrl)) {
        const res = await record("unsupported");
        await notifyOutcome(tab.id, res, pageUrl);
        return res;
      }
      const canonicalUrl = canonicalizeClipUrl(meta.result.url);
      const title = cleanTitleWithCollectors(meta.result.title || tab.title || "", canonicalUrl);
      const item = {
        mode: "video_ingest",
        url: meta.result.url,
        title,
        ...(meta.result.cover_preview_url ? {cover_preview_url: meta.result.cover_preview_url} : {}),
        note: "",
        tags: [],
      };
      const res = await enqueue([item]);
      await notifyOutcome(tab.id, res, pageUrl);
      return res;
    }
    const col = matchCollector(pageUrl);
    const readGlobal = col?.readGlobal || col?.globalName;
    if (col?.scriptFile && readGlobal && col?.readMethod) {
      await chrome.scripting.executeScript({target: {tabId: tab.id}, files: [col.scriptFile]});
      const [res] = await chrome.scripting.executeScript({
        target: {tabId: tab.id},
        func: (g, m) => globalThis[g]?.[m]?.(),
        args: [readGlobal, col.readMethod],
      });
      if (!res?.result?.url || !samePageUrl(res.result.url, pageUrl)) {
        const rec = await record("unsupported");
        await notifyOutcome(tab.id, rec, pageUrl);
        return rec;
      }
      if (res.result.error) {
        const rec = await record(res.result.error);
        await notifyOutcome(tab.id, rec, pageUrl);
        return rec;
      }
      const enq = await enqueue([{mode: "page_rich", ...res.result, url: canonicalizeClipUrl(res.result.url)}]);
      await notifyOutcome(tab.id, enq, pageUrl);
      return enq;
    }
    await chrome.scripting.executeScript({target: {tabId: tab.id}, files: ["raster.js"]});
    const [page] = await chrome.scripting.executeScript({
      target: {tabId: tab.id},
      func: readRichPage,
      args: [metaSelectorsFor(pageUrl)],
    });
    if (!samePageUrl(page?.result?.url, pageUrl)) {
      const rec = await record("unsupported");
      await notifyOutcome(tab.id, rec, pageUrl);
      return rec;
    }
    if (page.result.error) {
      const rec = await record(page.result.error);
      await notifyOutcome(tab.id, rec, pageUrl);
      return rec;
    }
    const enq = await enqueue([{mode: "page_rich", ...page.result, url: canonicalizeClipUrl(page.result.url)}]);
    await notifyOutcome(tab.id, enq, pageUrl);
    return enq;
  } catch {
    const rec = await record("unsupported");
    await notifyOutcome(tab.id, rec, pageUrl);
    return rec;
  }
}

export async function rebuildContextMenus(locale = null) {
  if (!chrome.contextMenus?.removeAll || !chrome.contextMenus?.create) return;
  const loc = locale ? normalizeLocale(locale) : await getLocale();
  await chrome.contextMenus.removeAll();
  for (const [id, key] of [
    ["selection", "menu.selection"],
    ["link", "menu.link"],
    ["page", "menu.page"],
  ]) {
    chrome.contextMenus.create({
      id,
      title: t(loc, key),
      contexts: [id],
      documentUrlPatterns: ["https://*/*", "http://*/*"],
    });
  }
}

chrome.runtime.onInstalled.addListener(async ({reason}) => {
  await reconcileBadge();
  const installing = installBookmarks(reason === "install");
  await rebuildContextMenus();
  await installing;
  await drain(true);
});

chrome.runtime.onStartup?.addListener?.(async () => {
  await rebuildContextMenus();
  await reconcileBadge();
});

chrome.storage?.onChanged?.addListener?.((changes, area) => {
  if (area !== "local" || !changes || !(LOCALE_STORAGE_KEY in changes)) return;
  const nextLocale = normalizeLocale(changes[LOCALE_STORAGE_KEY]?.newValue);
  rebuildContextMenus(nextLocale).catch(() => {});
  reconcileBadge().catch(() => {});
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const safePageUrl = canonicalizeClipUrl(info.pageUrl);
  if (info.frameId || info.editable || tab.incognito ||
      hasRawUnsafeQuery(info.pageUrl) || !allowedUrl(safePageUrl)) {
    const res = await record("unsupported");
    await notifyOutcome(tab?.id, res, info.pageUrl);
    return res;
  }
  if (info.menuItemId === "link") {
    const res = await enqueue([{mode: "link", url: info.linkUrl}]);
    await notifyOutcome(tab.id, res, info.pageUrl);
    return res;
  }
  const selection = info.menuItemId === "selection";
  const isX = JianPosts.isXHost(new URL(safePageUrl).hostname);
  if (selection && !isX) {
    const res = await enqueue([{
      mode: "selection",
      url: info.pageUrl,
      title: tab.title?.slice(0, 300),
      text: info.selectionText || "",
    }]);
    await notifyOutcome(tab.id, res, info.pageUrl);
    return res;
  }
  if (!selection && info.menuItemId !== "page") return;
  if (!selection) {
    return clipActivePage(tab, info.pageUrl);
  }
  try {
    const [page] = await chrome.scripting.executeScript({
      target: {tabId: tab.id}, func: readTab, args: [info.menuItemId],
    });
    if (!samePageUrl(page?.result?.url, info.pageUrl)) {
      const rec = await record("unsupported");
      await notifyOutcome(tab.id, rec, info.pageUrl);
      return rec;
    }
    if (page.result.error) {
      const rec = await record(page.result.error);
      await notifyOutcome(tab.id, rec, info.pageUrl);
      return rec;
    }
    const {source, ...body} = page.result;
    const enq = await enqueue([{mode: info.menuItemId, ...body, url: source || canonicalizeClipUrl(body.url)}]);
    await notifyOutcome(tab.id, enq, info.pageUrl);
    return enq;
  } catch {
    const rec = await record("unsupported");
    await notifyOutcome(tab.id, rec, info.pageUrl);
    return rec;
  }
});

chrome.commands?.onCommand?.addListener(async command => {
  if (command !== "clip-current-page") return;
  const [tab] = (await chrome.tabs?.query?.({active: true, currentWindow: true})) || [];
  if (!tab?.url) return;
  await clipActivePage(tab, tab.url);
});

function collectBookmarks({picked, visibleOnly = false, rich = false, ticket}) {
  if (!picked.length || picked.length > 20) return {status: "blocked"};
  const items = picked.map(({url, text, snapshot}) => (
    rich ? {mode: "bookmark_rich", url, snapshot}
      : {mode: visibleOnly ? "bookmark_visible" : "bookmark", url, text}
  ));
  return enqueue(items, {batch: true, ticket});
}

async function dispatch(message, sender) {
  if (sender.id !== chrome.runtime.id || sender.tab?.incognito || sender.frameId > 0) return null;
  // Keep the content-script channel write-only and restricted to X permalinks.
  let isTrustedXSender = false;
  if (sender.tab && sender.frameId === 0 && typeof sender.origin === "string") {
    try {
      const originUrl = new URL(sender.origin);
      isTrustedXSender = originUrl.protocol === "https:" && !originUrl.port &&
        JianPosts.isXHost(originUrl.hostname) && new URL(sender.url).origin === sender.origin;
    } catch { isTrustedXSender = false; }
  }
  if (isTrustedXSender) {
    if (message.kind === "arm") {
      const {enabled, ticket, visibleOnly = false, richCapture = false, catchUp = false} =
        await chrome.storage.local.get(["enabled", "ticket", "visibleOnly", "richCapture", "catchUp"]);
      if (message.detail) {
        const url = JianPosts.permalink(sender.tab.url || sender.url);
        if (!enabled || !catchUp || !url || url !== message.detail) return null;
        if (richCapture) {
          return {ticket, visibleOnly: false, richCapture: true, catchUp: true};
        }
        if (!visibleOnly) return null;
        const {waitingText = []} = await chrome.storage.session.get("waitingText");
        if (!waitingText.includes(url.split("/").pop())) return null;
        return {ticket, visibleOnly: true, richCapture: false, catchUp: true};
      }
      return {
        ticket: enabled && ticket,
        visibleOnly: enabled && !richCapture && visibleOnly,
        richCapture: enabled && richCapture,
        catchUp: enabled && catchUp,
      };
    }
    // After an X pushState navigation sender.url can still be the document's
    // original /home. Chrome supplies the current top-level URL on sender.tab.
    if (message.kind === "catchUp" && typeof message.ticket === "string" && message.ticket) {
      const route = JianPosts.bookmarkRoute(sender.tab.url || sender.url);
      if (route && route === (message.route ?? "bookmarks")) return collectBookmarks(message);
    }
    if (message.kind === "bookmark" && typeof message.ticket === "string" && message.ticket) {
      const url = JianPosts.permalink(message.url);
      if (!url) return null;
      const item = message.snapshot
        ? {mode: "bookmark_rich", url, snapshot: message.snapshot}
        : typeof message.text === "string"
          ? {mode: "bookmark_visible", url, text: message.text}
          : {mode: "bookmark", url};
      return enqueue([item], {ticket: message.ticket, detailEnrich: message.detailEnrich === true});
    }
    return null;
  }
  if (sender.url !== chrome.runtime.getURL("popup.html")) return null;
  switch (message.kind) {
    case "ping":
      // Never block ping behind installBookmarks() or deliver().
      installBookmarks().catch(() => {});
      return {status: await pingHost()};
    case "state": return overview();
    case "listQueue": return {items: await listQueue()};
    case "retryItem": return retryItem(message.id);
    case "discardItem": return discardItem(message.id);
    case "getBlockedDraft": return {draft: await getBlockedDraft(message.url, message.mode)};
    case "clearDraft": return clearDraft(message.id);
    case "sync": return switchSync(message.enabled === true, message.visibleOnly === true,
      message.catchUp === true, message.richCapture === true);
    case "save": return enqueue(
      [message.clip],
      {sourceDraftId: typeof message.sourceDraftId === "string" ? message.sourceDraftId : ""},
    );
    case "batch": return collectBookmarks(message);
    case "retry": {
      drain(true);
      return overview();
    }
    default: return null;
  }
}
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  dispatch(message, sender).then(reply, () => reply({status: "failed"}));
  return true;
});
