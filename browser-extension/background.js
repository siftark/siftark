import "./posts.js";
import {
  cleanTitleWithCollectors,
  clipKindFor,
  collectorLabelFor,
  matchCollector,
  metaSelectorsFor,
} from "./collectors.js";
import {readRichPage, readTab, readVideoMeta} from "./capture.js";
import {allowedUrl, canonicalizeClipUrl, samePageUrl} from "./validation.js";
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

const toastCaptions = {
  saved: "已保存到纸燕",
  updated: "已保存新版本",
  excerpt: "选段已保存到摘录本",
  linked: "已保存链接",
  annotated: "已在纸燕中（已补充备注或标签）",
  exists: "已在纸燕中",
  kept: "已保留本地较完整版本",
  already_queued: "正在等待同步，已在待收队列中",
  queued: "正在收入纸燕…",
  needs_content: "已收链接，待补帖子文字",
  removed: "此项已在纸燕中移除",
  blocked: "未保存：请检查链接或内容",
  too_long: "内容过长，请缩小选段",
  empty: "没找到可保存的正文",
  unsupported: "此页暂不支持剪藏",
  offline: "已离线暂存，连上纸燕后自动同步",
  not_ready: "已暂存，请先打开纸燕",
  retry: "纸燕暂时忙，稍后自动重试",
  queue_full: "待收队列已满，请先连接纸燕",
  upgrade_required: "需要更新桌面端（内容已安全保留）",
  protocol_error: "同步返回异常，请检查桌面端版本",
  failed: "剪藏失败，请重试",
};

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

function formatSettledToast(snapshot) {
  const status = snapshot?.status || "failed";
  const mode = snapshot?.savedAs || snapshot?.mode || "";
  if (["saved", "updated", "linked", "excerpt", "annotated", "exists", "kept"].includes(status)) {
    let message = toastCaptions[status] || "已保存";
    if (mode === "video_ingest") {
      const kind = collectorLabelFor(snapshot?.url || "") || "视频";
      if (snapshot?.queuedCapture) message = `已收入${kind}，后台解析中 ✓`;
      else if (status === "annotated") message = "已在纸燕中（已补充备注或标签）";
      else if (status === "exists") message = "已在纸燕中 ✓";
      else message = `已收入${kind} ✓`;
    } else if (mode === "page_rich") {
      if (status === "annotated") message = "已在纸燕中（已补充备注或标签）";
      else if (status === "exists") message = "已在纸燕中 ✓";
      else if (snapshot?.imagesSaved > 0) {
        const failPart = snapshot?.imagesFailed > 0 ? `（${snapshot.imagesFailed} 张未下载）` : "";
        message = `已保存正文与 ${snapshot.imagesSaved} 张配图${failPart} ✓`;
      } else {
        message = "已保存正文 ✓";
      }
    } else if (!message.endsWith("✓") && status !== "annotated") {
      message += " ✓";
    }
    return {tone: "good", message};
  }
  return {tone: "warn", message: toastCaptions[status] || toastCaptions.failed};
}

async function notifyOutcome(tabId, result, expectedUrl = "") {
  if (!result) return;
  if (result.status === "queued" && result.item?.id) {
    await showToast(tabId, {
      tone: "saving",
      message: "正在收入纸燕…",
      expectedUrl,
      durationMs: 2500,
    });
    const settled = await waitForFeedback(result.item.id, result.item.rev, 2800);
    if (settled) {
      await showToast(tabId, {...formatSettledToast(settled), expectedUrl});
    }
    return;
  }
  const tone = result.status === "exists" ? "good"
    : result.status === "already_queued" ? "saving"
      : "warn";
  await showToast(tabId, {
    tone,
    message: toastCaptions[result.status] || toastCaptions.failed,
    expectedUrl,
  });
}

async function clipActivePage(tab, pageUrl) {
  const safePageUrl = canonicalizeClipUrl(pageUrl);
  if (!tab?.id || tab.incognito || !allowedUrl(safePageUrl)) {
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
    const res = await enqueue([{mode: "post", url}]);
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
      const [meta] = await chrome.scripting.executeScript({
        target: {tabId: tab.id},
        func: readVideoMeta,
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
        url: canonicalUrl,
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

chrome.runtime.onInstalled.addListener(async ({reason}) => {
  await reconcileBadge();
  const installing = installBookmarks(reason === "install");
  await chrome.contextMenus.removeAll();
  for (const [id, title] of [
    ["selection", "把选段收进纸燕"],
    ["link", "把链接收进纸燕"],
    ["page", "剪藏此页（正文或视频）"],
  ]) {
    chrome.contextMenus.create({
      id, title, contexts: [id], documentUrlPatterns: ["https://*/*", "http://*/*"],
    });
  }
  await installing;
  await drain(true);
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const safePageUrl = canonicalizeClipUrl(info.pageUrl);
  if (info.frameId || info.editable || tab.incognito || !allowedUrl(safePageUrl)) {
    const res = await record("unsupported");
    await notifyOutcome(tab?.id, res, info.pageUrl);
    return res;
  }
  if (info.menuItemId === "link") {
    const res = await enqueue([{mode: "link", url: canonicalizeClipUrl(info.linkUrl)}]);
    await notifyOutcome(tab.id, res, info.pageUrl);
    return res;
  }
  const selection = info.menuItemId === "selection";
  const isX = JianPosts.isXHost(new URL(safePageUrl).hostname);
  if (selection && !isX) {
    const res = await enqueue([{
      mode: "selection",
      url: safePageUrl,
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
