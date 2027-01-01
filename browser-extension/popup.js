import "./posts.js";
import {matchCollector, metaSelectorsFor} from "./collectors.js";
import {readRichPage, readTab} from "./capture.js";
import {allowedUrl, canonicalizeClipUrl, payload, samePageUrl} from "./validation.js";

const $ = id => document.getElementById(id);
const send = (kind, data = {}) => chrome.runtime.sendMessage({kind, ...data});
const captions = {
  saved: "已保存正文", updated: "已保存新版本", excerpt: "选段已保存到摘录本",
  linked: "已保存链接", annotated: "已添加备注", exists: "已在纸燕中", kept: "保留本地较完整版本", queued: "已加入待收队列",
  needs_content: "已收链接 · 待补帖子文字", removed: "此项已在纸燕中移除，未自动恢复",
  file_registered: "已登记文件链接，未下载文件", blocked: "未保存。请检查链接或内容是否含有凭证。",
  too_long: "内容过长，请缩小选段或只存链接。", tags: "最多 5 个标签，每个不超过 40 个字。",
  unsupported: "此页不支持剪藏。请打开普通网页或单条帖子。",
  empty: "没找到可保存的正文，请选择一段文字或只存链接。",
  offline: "未连接纸燕", not_ready: "请先打开正式版纸燕，准备好本机资料库。",
  retry: "纸燕暂时忙，稍后自动重试", queue_full: "待收队列已满。请先连接本机纸燕再重试。",
  upgrade_required: "当前纸燕版本较旧，无法接收富文本或完整帖子剪藏。请升级客户端，待收内容已安全保留。",
  protocol_error: "纸燕返回了异常状态，请检查客户端版本后重试。",
  failed: "写入待收队列失败，请重试。", changed: "页面已变化，请重新打开剪藏。"
};
const warnings = new Set(["needs_content", "removed", "blocked", "empty", "unsupported",
  "too_long", "offline", "not_ready", "retry", "queue_full", "upgrade_required",
  "protocol_error", "failed"]);
let tab;
let chosen;
let refreshed = 0;
let lastPingStatus = "";
let lastHasUpgradeRequired = false;

function updateSetupBanner() {
  if (lastPingStatus === "ready") {
    $("setup").hidden = !lastHasUpgradeRequired;
    if (lastHasUpgradeRequired) $("setup").textContent = captions.upgrade_required;
    return;
  }
  if (!lastPingStatus) return;
  $("setup").hidden = false;
  if (lastPingStatus === "not_ready") {
    $("setup").textContent = captions.not_ready;
  } else if (lastPingStatus === "blocked") {
    $("setup").textContent = "扩展连接被拦截，请在纸燕按 ⌘5 重新连接当前浏览器。";
  } else {
    $("setup").textContent = "当前未连接本机纸燕。待收内容已保存在此浏览器的本机队列，打开纸燕并按 ⌘5 重新连接后会自动补送。";
  }
}

function notice(text = "") {
  $("local").textContent = text;
  $("local").hidden = !text;
}

async function refresh() {
  const seq = ++refreshed;
  const state = await send("state");
  if (seq !== refreshed || !state) return;
  const {enabled, visibleOnly, richCapture = false, catchUp, pending, paused, last, batch,
    batchQueueCount = 0, hasUpgradeRequired = false} = state;
  lastHasUpgradeRequired = Boolean(hasUpgradeRequired || last?.status === "upgrade_required");
  updateSetupBanner();
  $("catch-up").checked = catchUp;
  $("catch-up").disabled = !enabled;
  $("catch-row").hidden = !enabled;
  $("method").value = richCapture ? "rich" : (visibleOnly ? "visible" : "public");
  $("method").disabled = false;
  $("way").hidden = !enabled && $("scan").hidden;
  $("sync-info").textContent = richCapture ?
    "保存已展开正文、引用帖、配图与视频封面，详情页附带已展开回复；不自动下载视频，评论独立于正文。" :
    visibleOnly ?
    "仅保存链接和当时已展开的帖子文字，不下载图片或收集评论。" :
    "在此浏览器点书签后，通过链接获取公开文字。取消书签后保留本地收藏。";
  $("sync").checked = enabled;
  $("sync").disabled = false;
  $("retry").hidden = !pending && lastPingStatus !== "offline" &&
    last?.status !== "upgrade_required" && last?.status !== "protocol_error";
  const parts = [];
  if (pending) parts.push(pending + " 条待收");
  if (paused) parts.push(paused + " 条书签已暂停，恢复原收录设置后继续");
  if (last) {
    const time = new Date(last.at).toLocaleTimeString("zh-CN", {hour:"2-digit", minute:"2-digit"});
    parts.push("上次 " + time + " · " + (captions[last.status] || ""));
  }
  $("status").textContent = parts.join(" · ") || "保存到本机 · 不自动调用 AI";
  $("status").dataset.tone = (lastHasUpgradeRequired || warnings.has(last?.status)) ? "warn" : "";
  $("progress").hidden = !batch || (!pending && $("scan").hidden);
  if (batch) {
    $("progress").textContent = "补收进度 " + batch.done + "/" + batch.total +
      (batch.partial ? " · " + batch.partial + " 条需检查" : "") +
      (batch.rejected ? " · " + batch.rejected + " 条未收，请检查内容" : "") +
      (batch.skipped ? " · " + batch.skipped + " 条已收或等待中" : "") +
      (batchQueueCount ? " · 另有 " + batchQueueCount + " 批排队中" : "");
  }
}

async function connect() {
  const {status} = await send("ping");
  lastPingStatus = status;
  const ok = status === "ready";
  $("connection").textContent = ok ? "本机已连接" : status === "not_ready" ? "资料库未就绪" : "未连接";
  $("connection").dataset.tone = ok ? "good" : "warn";
  updateSetupBanner();
  if (ok && (await send("state")).pending) await send("retry");
  await refresh();
}

function option(mode, name, hint, disabled = false) {
  const button = document.createElement("button");
  button.type = "button";
  button.id = "mode-" + mode;
  button.textContent = name;
  button.disabled = disabled;
  button.setAttribute("aria-pressed", "false");
  if (disabled) button.title = "请先在网页中选中文字";
  button.onclick = () => {
    chosen = mode;
    notice();
    for (const other of $("modes").children) {
      other.setAttribute("aria-pressed", String(other === button));
    }
    $("hint").textContent = hint;
  };
  $("modes").append(button);
}

async function read(mode) {
  const [page] = await chrome.scripting.executeScript({
    target: {tabId: tab.id}, func: readTab, args: [mode]
  });
  if (!samePageUrl(page?.result?.url, tab.url)) throw new Error("changed");
  return page.result;
}

async function initTab() {
  [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  if (!tab?.url || !allowedUrl(canonicalizeClipUrl(tab.url)) || tab.incognito) {
    $("title").textContent = "打开网页后就能剪藏";
    return;
  }
  const url = new URL(tab.url);
  const post = JianPosts.permalink(tab.url);
  const col = matchCollector(tab.url);
  const isX = JianPosts.isXHost(url.hostname);
  $("domain").textContent = url.hostname;
  $("title").textContent = tab.title || url.hostname;
  const route = JianPosts.bookmarkRoute(tab.url);
  const activeBookmarks = route === "bookmarks" || (route === "history" &&
    await chrome.tabs.sendMessage(tab.id, {kind: "onBookmarks"}, {frameId: 0}).catch(() => false));
  $("scan").hidden = !activeBookmarks;
  $("visit").hidden = !$("scan").hidden;
  if (!$("scan").hidden) $("way").hidden = false;
  const page = await read("inspect").catch(() => ({}));
  const selection = page.selection || 0;
  if (post) {
    option("post", "公开帖子", "通过 X 的公开链接取得文字。引用帖和媒体请看原帖。");
    option("visible", "仅可见文字", "仅保存当时已展开的帖子文字，不下载图片或收集评论。");
    option("rich", "完整帖子", "保存正文、引用帖、配图、封面与详情页已展开回复；不下载视频，评论独立于正文。");
  } else if (col?.scriptFile) {
    option(
      "page",
      col.label || col.modeLabel || "网页正文",
      col.hint || col.modeHint || "保存可见正文、配图与已展开评论（不下载视频，评论独立于正文）。",
    );
  } else if (!isX && page.url) {
    option(
      "page",
      col?.label || col?.modeLabel || "网页正文",
      col?.hint || col?.modeHint || "保存正文、配图与图表（离线归档）。",
    );
  }
  option("selection", "选中文字", "仅保存选中的 " + selection + " 个字，最多 8,000 字。", !selection);
  option("link", "只存链接", "保留标题和原链接，不读取正文或下载文件。");
  $("clip").hidden = false;
  $("mode-" + (selection ? "selection" : post ? "post" : isX || !page.url ? "link" : "page")).click();
}

$("clip").addEventListener("submit", async event => {
  event.preventDefault();
  $("save").disabled = true;
  notice();
  try {
    const [active] = await chrome.tabs.query({active: true, currentWindow: true});
    if (active?.id !== tab.id || !samePageUrl(active.url, tab.url)) return notice(captions.changed);
    let clip;
    if (chosen === "visible") {
      const result = await chrome.tabs.sendMessage(tab.id, {kind: "postText"}, {frameId: 0});
      if (!result || result.url !== JianPosts.permalink(tab.url)) return notice(captions.changed);
      clip = {mode: "post_visible", url: result.url, text: result.text || ""};
    } else if (chosen === "rich") {
      const result = await chrome.tabs.sendMessage(tab.id, {kind: "postSnapshot"}, {frameId: 0});
      if (!result || result.url !== JianPosts.permalink(tab.url)) return notice(captions.changed);
      clip = result.snapshot
        ? {mode: "post_rich", url: result.url, snapshot: result.snapshot}
        : {mode: "post_visible", url: result.url, text: ""};
    } else if (chosen === "post") {
      clip = {mode: "post", url: JianPosts.permalink(tab.url)};
    } else if (chosen === "link") {
      clip = {mode: "link", url: canonicalizeClipUrl(tab.url), title: tab.title?.slice(0, 300)};
    } else if (chosen === "page") {
      const col = matchCollector(tab.url);
      const readGlobal = col?.readGlobal || col?.globalName;
      if (col?.scriptFile && readGlobal && col?.readMethod) {
        await chrome.scripting.executeScript({target: {tabId: tab.id}, files: [col.scriptFile]});
        const [res] = await chrome.scripting.executeScript({
          target: {tabId: tab.id},
          func: (g, m) => globalThis[g]?.[m]?.(),
          args: [readGlobal, col.readMethod],
        });
        if (!res?.result?.url || !samePageUrl(res.result.url, tab.url)) {
          return notice(captions.changed);
        }
        if (res.result.error) return notice(captions[res.result.error]);
        clip = {mode: "page_rich", ...res.result, url: canonicalizeClipUrl(res.result.url)};
      } else {
        await chrome.scripting.executeScript({target: {tabId: tab.id}, files: ["raster.js"]});
        const [rich] = await chrome.scripting.executeScript({
          target: {tabId: tab.id},
          func: readRichPage,
          args: [metaSelectorsFor(tab.url)],
        });
        if (!samePageUrl(rich?.result?.url, tab.url)) return notice(captions.changed);
        if (rich.result.error) return notice(captions[rich.result.error]);
        clip = {mode: "page_rich", ...rich.result, url: canonicalizeClipUrl(rich.result.url)};
      }
    } else {
      const {source, ...page} = await read(chosen);
      if (page.error) return notice(captions[page.error]);
      clip = {mode: chosen, ...page, url: source || canonicalizeClipUrl(page.url)};
    }
    clip.note = $("note").value.trim();
    clip.tags = [...new Set($("tags").value.split(/[,，]/).map(t => t.trim()).filter(Boolean))];
    const check = payload(clip);
    if (check.error) return notice(captions[check.error]);
    const result = await send("save", {clip});
    if (result.status !== "queued") return notice(captions[result.status] || captions.failed);
    $("note").value = "";
    $("tags").value = "";
    await refresh();
  } catch (error) {
    notice(error.message === "changed" ? captions.changed : captions.unsupported);
  } finally {
    $("save").disabled = false;
  }
});

async function updateSync(event) {
  $("sync").disabled = $("method").disabled = $("catch-up").disabled = true;
  const enabled = $("sync").checked;
  const method = $("method").value;
  const visibleOnly = method === "visible";
  const richCapture = method === "rich";
  const catchUp = enabled && $("catch-up").checked;
  const state = await send("sync", {enabled, visibleOnly, richCapture, catchUp});
  if (tab?.url && JianPosts.bookmarkRoute(tab.url)) {
    await chrome.tabs.sendMessage(tab.id, {kind: "refreshWatch"}, {frameId: 0}).catch(() => {});
  }
  if (state.enabled !== enabled) notice(captions.failed);
  else if (event.target === $("sync") && enabled) notice("已开启。安装前打开的 X 页面请先刷新。");
  else notice();
  await refresh();
}
$("sync").onchange = $("method").onchange = $("catch-up").onchange = updateSync;
$("retry").onclick = async () => {
  await send("retry");
  await connect();
  await refresh();
};

function count() {
  const n = $("posts").querySelectorAll("input:checked").length;
  $("import").textContent = "补收所选" + (n ? " · " + n : "");
  $("import").disabled = !n;
  $("all").textContent = n === $("posts").children.length ? "取消全选" : "全选";
}

$("scan").onclick = async () => {
  notice();
  if (!$("importer").hidden) {
    $("editor").hidden = false;
    $("importer").hidden = true;
    $("scan").textContent = "补收当前页的书签";
    return;
  }
  const posts = await chrome.tabs.sendMessage(tab.id, {kind: "scan"}, {frameId: 0}).catch(() => null);
  if (!posts) return notice("请刷新一次 X 书签页后再试。");
  if (!posts.length) return notice("没有识别到已加载的书签，请等待加载或往下滚动后再试。");
  $("posts").replaceChildren();
  for (const {url, preview} of posts) {
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = url;
    input.checked = true;
    input.onchange = count;
    const text = document.createElement("span");
    const user = document.createElement("b");
    user.textContent = "@" + url.split("/")[3];
    text.append(user, preview || url);
    label.append(input, text);
    $("posts").append(label);
  }
  $("editor").hidden = true;
  $("importer").hidden = false;
  $("scan").textContent = "返回剪藏";
  count();
};
$("all").onclick = () => {
  const enable = !!$("posts").querySelector("input:not(:checked)");
  for (const input of $("posts").querySelectorAll("input")) input.checked = enable;
  count();
};
$("import").onclick = async () => {
  const urls = Array.from($("posts").querySelectorAll("input:checked"), el => el.value);
  $("import").disabled = true;
  const method = $("method").value;
  const visibleOnly = method === "visible";
  const rich = method === "rich";
  const picked = await chrome.tabs.sendMessage(tab.id, {kind: "picked", urls,
    visibleOnly: visibleOnly || rich, rich}, {frameId: 0}).catch(() => null);
  if (!picked || picked.length !== urls.length) {
    notice("书签列表已变化，请返回后重新选择。");
    count();
    return;
  }
  let lastStatus = "queued";
  for (let i = 0; i < picked.length; i += 20) {
    const result = await send("batch", {picked: picked.slice(i, i + 20), visibleOnly, rich});
    if (result.status !== "queued") {
      lastStatus = result.status;
      break;
    }
  }
  if (lastStatus === "queued") $("scan").click();
  else notice(captions[lastStatus] || captions.failed);
  count();
  await refresh();
};

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local") refresh();
});
initTab().catch(() => notice(captions.unsupported));
refresh();
connect();
