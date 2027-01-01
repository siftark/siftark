import "./posts.js";
import {matchCollector, metaSelectorsFor} from "./collectors.js";
import {readRichPage, readTab} from "./capture.js";
import {allowedUrl, canonicalizeClipUrl, samePageUrl} from "./validation.js";
import {drain, enqueue, installBookmarks, native, overview, record, switchSync} from "./outbox.js";

chrome.runtime.onInstalled.addListener(async ({reason}) => {
  const installing = installBookmarks(reason === "install");
  await chrome.contextMenus.removeAll();
  for (const [id, title] of [["selection", "把选段收进纸燕"], ["link", "把链接收进纸燕"],
                            ["page", "剪藏此页正文"]]) {
    chrome.contextMenus.create({
      id, title, contexts: [id], documentUrlPatterns: ["https://*/*", "http://*/*"]
    });
  }
  await installing;
  await drain(true);
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const safePageUrl = canonicalizeClipUrl(info.pageUrl);
  if (info.frameId || info.editable || tab.incognito || !allowedUrl(safePageUrl)) {
    return record("unsupported");
  }
  if (info.menuItemId === "link") {
    return enqueue([{mode: "link", url: canonicalizeClipUrl(info.linkUrl)}]);
  }
  const selection = info.menuItemId === "selection";
  const isX = JianPosts.isXHost(new URL(safePageUrl).hostname);
  if (selection && !isX) {
    return enqueue([{mode: "selection", url: safePageUrl, title: tab.title?.slice(0, 300),
      text: info.selectionText || ""}]);
  }
  if (!selection && info.menuItemId !== "page") return;
  if (!selection && isX) {
    const url = JianPosts.permalink(info.pageUrl);
    return url ? enqueue([{mode: "post", url}]) : record("unsupported");
  }
  try {
    if (!selection) {
      const col = matchCollector(info.pageUrl);
      const readGlobal = col?.readGlobal || col?.globalName;
      if (col?.scriptFile && readGlobal && col?.readMethod) {
        await chrome.scripting.executeScript({target: {tabId: tab.id}, files: [col.scriptFile]});
        const [res] = await chrome.scripting.executeScript({
          target: {tabId: tab.id},
          func: (g, m) => globalThis[g]?.[m]?.(),
          args: [readGlobal, col.readMethod],
        });
        if (!res?.result?.url || !samePageUrl(res.result.url, info.pageUrl)) {
          return record("unsupported");
        }
        if (res.result.error) return record(res.result.error);
        return enqueue([{mode: "page_rich", ...res.result, url: canonicalizeClipUrl(res.result.url)}]);
      }
      await chrome.scripting.executeScript({target: {tabId: tab.id}, files: ["raster.js"]});
      const [page] = await chrome.scripting.executeScript({
        target: {tabId: tab.id},
        func: readRichPage,
        args: [metaSelectorsFor(info.pageUrl)],
      });
      if (!samePageUrl(page?.result?.url, info.pageUrl)) return record("unsupported");
      if (page.result.error) return record(page.result.error);
      return enqueue([{mode: "page_rich", ...page.result, url: canonicalizeClipUrl(page.result.url)}]);
    }
    const [page] = await chrome.scripting.executeScript({
      target: {tabId: tab.id}, func: readTab, args: [info.menuItemId]
    });
    if (!samePageUrl(page?.result?.url, info.pageUrl)) return record("unsupported");
    if (page.result.error) return record(page.result.error);
    const {source, ...body} = page.result;
    return enqueue([{mode: info.menuItemId, ...body, url: source || canonicalizeClipUrl(body.url)}]);
  } catch { return record("unsupported"); }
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
      await installBookmarks();
      return {status: await native({v: 1, op: "ping"})};
    case "state": return overview();
    case "sync": return switchSync(message.enabled === true, message.visibleOnly === true,
      message.catchUp === true, message.richCapture === true);
    case "save": return enqueue([message.clip]);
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
