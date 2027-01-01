import "./posts.js";
import {
  cleanTitleWithCollectors,
  clipKindFor,
  collectorHintFor,
  collectorLabelFor,
  matchCollector,
  metaSelectorsFor,
} from "./collectors.js";
import {readRichPage, readTab, readVideoMeta} from "./capture.js";
import {allowedUrl, canonicalizeClipUrl, payload, samePageUrl} from "./validation.js";

const $ = id => document.getElementById(id);
const send = (kind, data = {}) => chrome.runtime.sendMessage({kind, ...data});
const captions = {
  saved: "已保存正文", updated: "已保存新版本", excerpt: "选段已保存到摘录本",
  linked: "已保存链接", annotated: "已在纸燕中（已补充备注或标签）", exists: "已在纸燕中",
  kept: "保留本地较完整版本", queued: "正在收入纸燕…",
  already_queued: "正在等待同步，已在待收队列中",
  needs_content: "已收链接 · 待补帖子文字", removed: "此项已在纸燕中移除，未自动恢复",
  file_registered: "已登记文件链接，未下载文件", blocked: "未保存。请检查链接或内容是否含有凭证。",
  too_long: "内容过长，请缩小选段或只存链接。", tags: "最多 5 个标签，每个不超过 40 个字。",
  unsupported: "此页不支持剪藏。请打开普通网页或单条帖子。",
  capture_failed: "读取页面时出错，请刷新页面后重试（未改动原网页）。",
  empty: "没找到可保存的正文，请选择一段文字或只存链接。",
  offline: "未连接纸燕", not_ready: "请先打开正式版纸燕，准备好本机资料库。",
  retry: "纸燕暂时忙，稍后自动重试", queue_full: "待收队列已满。请先连接本机纸燕再重试。",
  upgrade_required: "需要更新桌面端",
  upgrade_required_detail: "当前纸燕版本较旧，无法接收此内容格式。待收内容已为你安全保留。",
  protocol_error: "纸燕返回了异常状态，请检查客户端版本后重试。",
  failed: "写入待收队列失败，请重试。", changed: "页面已变化，请重新打开剪藏。",
};
const queueStatusLabels = {
  pending: "待同步",
  offline: "离线暂存",
  not_ready: "待打开纸燕",
  retry: "待重试",
  upgrade_required: "需更新桌面端",
  protocol_error: "返回异常",
  paused: "已暂停",
};
const warnings = new Set(["needs_content", "removed", "blocked", "empty", "unsupported",
  "too_long", "offline", "not_ready", "retry", "queue_full", "upgrade_required",
  "protocol_error", "failed", "capture_failed"]);
const terminalSuccess = new Set(["saved", "updated", "linked", "excerpt", "annotated", "exists", "kept"]);
const restrictedPageErrorRe = /(?:cannot access contents of url|cannot access a chrome|extensions gallery cannot be scripted|no tab with id|frame was removed|cannot script|missing host permission)/i;

let tab;
let chosen;
let refreshed = 0;
let lastPingStatus = "";
let lastHasUpgradeRequired = false;
let submitting = false;
let activeSubmission = null;
let lastDraft = null;
let restoredDraftId = null;

function setSaveButtonState(saving) {
  $("save").disabled = saving;
  $("save-label").textContent = saving ? "正在收入纸燕…" : "收进纸燕";
}

function updateSetupBanner() {
  if (lastPingStatus === "ready") {
    $("setup").hidden = !lastHasUpgradeRequired;
    if (lastHasUpgradeRequired) $("setup").textContent = captions.upgrade_required_detail;
    return;
  }
  if (!lastPingStatus) return;
  $("setup").hidden = false;
  if (lastPingStatus === "not_ready") {
    $("setup").textContent = captions.not_ready;
  } else if (lastPingStatus === "blocked") {
    $("setup").textContent = "扩展连接被拦截，请在纸燕重新连接当前浏览器。";
  } else {
    $("setup").textContent = "当前未连接本机纸燕。待收内容已保存在本机队列，打开纸燕后会自动补送。";
  }
}

function notice(text = "") {
  $("local").textContent = text;
  $("local").hidden = !text;
}

function showFeedbackCard(state, headline, detail = "") {
  const card = $("feedback-card");
  if (!state || !headline) {
    card.hidden = true;
    card.removeAttribute("data-state");
    $("fb-headline").textContent = "";
    $("fb-detail").textContent = "";
    $("fb-detail").hidden = true;
    return;
  }
  card.dataset.state = state;
  $("fb-headline").textContent = headline;
  $("fb-detail").textContent = detail;
  $("fb-detail").hidden = !detail;
  card.hidden = false;
}

function formatFeedbackCard(fb) {
  const status = fb.status;
  const title = fb.title || "";
  const mode = fb.savedAs || fb.mode || "";
  if (terminalSuccess.has(status)) {
    let headline = captions[status] || "已保存";
    if (mode === "video_ingest") {
      const kind = collectorLabelFor(fb.url || "") || "视频";
      if (fb.queuedCapture) headline = `已收入${kind}，正在后台解析封面与字幕 ✓`;
      else if (status === "annotated") headline = "已在纸燕中（已补充备注或标签）";
      else if (status === "exists") headline = "已在纸燕中 ✓";
      else headline = `已收入${kind} ✓`;
    } else if (mode === "page_rich") {
      if (status === "annotated") headline = "已在纸燕中（已补充备注或标签）";
      else if (status === "exists") headline = "已在纸燕中 ✓";
      else if (fb.imagesSaved > 0) {
        const failedPart = fb.imagesFailed > 0 ? `（${fb.imagesFailed} 张未下载）` : "";
        headline = `已保存正文与 ${fb.imagesSaved} 张配图${failedPart} ✓`;
      } else if (fb.imagesFailed > 0) {
        headline = `已保存正文（${fb.imagesFailed} 张配图未下载） ✓`;
      } else {
        headline = "已保存正文 ✓";
      }
    } else if (status !== "annotated" && !headline.endsWith("✓")) {
      headline += " ✓";
    }
    return {state: "good", headline, detail: title};
  }
  if (status === "offline") {
    return {state: "warn", headline: "已离线暂存，连上纸燕后自动同步", detail: title};
  }
  if (status === "not_ready") {
    return {state: "warn", headline: "已暂存，请先打开纸燕", detail: title};
  }
  if (status === "retry") {
    return {state: "warn", headline: captions.retry, detail: title};
  }
  if (status === "upgrade_required") {
    return {state: "warn", headline: captions.upgrade_required, detail: title || captions.upgrade_required_detail};
  }
  return {
    state: "warn",
    headline: captions[status] || captions.failed,
    detail: title,
  };
}

function renderQueuePanel(queueItems) {
  const panel = $("queue-panel");
  const list = $("queue-list");
  if (!Array.isArray(queueItems) || !queueItems.length) {
    panel.hidden = true;
    list.replaceChildren();
    return;
  }
  panel.hidden = false;
  const issueCount = queueItems.filter(q =>
    ["upgrade_required", "protocol_error", "offline", "not_ready", "retry"].includes(q.status)
  ).length;
  $("queue-summary").textContent = issueCount
    ? `待收队列（${queueItems.length} 条 · ${issueCount} 条需留意）`
    : `待收队列（${queueItems.length} 条）`;
  list.replaceChildren();
  for (const item of queueItems) {
    const li = document.createElement("li");
    li.className = "queue-item";
    const meta = document.createElement("div");
    meta.className = "queue-meta";
    const titleEl = document.createElement("div");
    titleEl.className = "queue-title";
    let hostLabel = "";
    try { hostLabel = new URL(item.url).hostname; } catch { hostLabel = item.url; }
    titleEl.textContent = item.title || hostLabel || "未命名项目";
    const subEl = document.createElement("div");
    subEl.className = "queue-sub";
    const stLabel = queueStatusLabels[item.status] || item.status;
    subEl.textContent = stLabel;
    if (["upgrade_required", "protocol_error", "offline", "not_ready", "retry"].includes(item.status)) {
      subEl.dataset.tone = "warn";
    }
    meta.append(titleEl, subEl);

    const actions = document.createElement("div");
    actions.className = "queue-actions";
    if (!item.paused) {
      const retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.textContent = "重试";
      retryBtn.onclick = async () => {
        retryBtn.disabled = true;
        await send("retryItem", {id: item.id});
        await refresh();
      };
      actions.append(retryBtn);
    }
    const discardBtn = document.createElement("button");
    discardBtn.type = "button";
    discardBtn.className = "discard";
    discardBtn.textContent = "移除";
    discardBtn.onclick = async () => {
      discardBtn.disabled = true;
      await send("discardItem", {id: item.id});
      if (activeSubmission?.id === item.id) {
        activeSubmission = null;
        showFeedbackCard("", "");
      }
      await refresh();
    };
    actions.append(discardBtn);
    li.append(meta, actions);
    list.append(li);
  }
}

function hasDraftTags(draft) {
  return Array.isArray(draft?.tags) ? draft.tags.length > 0 : Boolean(draft?.tags);
}

function restoreDraftIfEmpty(draft) {
  if (!draft || (!draft.note && !hasDraftTags(draft))) return "";
  if (!$("note").value && !$("tags").value) {
    $("note").value = draft.note || "";
    $("tags").value = Array.isArray(draft.tags) ? draft.tags.join(", ") : String(draft.tags || "");
    restoredDraftId = draft.id || null;
    lastDraft = null;
    return "已为你保留刚才填写的备注与标签。";
  }
  return "";
}

const draftRestoreStatuses = new Set([
  "blocked", "removed", "tags", "too_long", "empty", "unsupported", "failed",
]);

async function restorePersistedBlockedDraft(url, mode = "") {
  if (!url) return false;
  const res = await send("getBlockedDraft", {url, mode}).catch(() => null);
  const draft = res?.draft;
  if (!draft || (!draft.note && !hasDraftTags(draft))) return false;
  if ($("note").value || $("tags").value) return false;
  const msg = restoreDraftIfEmpty(draft);
  if (!msg) return false;
  const modeBtnId = draft.mode === "video_ingest" ? "mode-video"
    : draft.mode === "page_rich" ? "mode-page"
      : draft.mode === "link" ? "mode-link"
        : draft.mode === "selection" ? "mode-selection"
          : draft.mode === "post" ? "mode-post"
            : draft.mode === "post_visible" ? "mode-visible"
              : draft.mode === "post_rich" ? "mode-rich"
                : "";
  const modeBtn = modeBtnId ? $(modeBtnId) : null;
  if (modeBtn && !modeBtn.disabled) modeBtn.click();
  notice(msg);
  showFeedbackCard("warn", captions[draft.status] || captions.blocked, msg);
  return true;
}

function updateActiveFeedback(queueItems, feedbacks) {
  if (!activeSubmission) return false;
  const fb = feedbacks?.[activeSubmission.id];
  if (fb && fb.rev === activeSubmission.rev) {
    const view = formatFeedbackCard(fb);
    let detail = view.detail;
    if (terminalSuccess.has(fb.status)) {
      if (lastDraft?.id === fb.id && lastDraft?.rev === fb.rev) lastDraft = null;
      if (restoredDraftId === fb.id) restoredDraftId = null;
    } else if (draftRestoreStatuses.has(fb.status)) {
      if (lastDraft?.id === fb.id && lastDraft?.rev === fb.rev) {
        const restored = restoreDraftIfEmpty(lastDraft);
        if (restored) {
          notice(restored);
          detail = detail ? `${detail} · ${restored}` : restored;
        }
      } else if (!$("note").value && !$("tags").value && fb.url) {
        restorePersistedBlockedDraft(fb.url, fb.mode).catch(() => {});
      }
    }
    showFeedbackCard(view.state, view.headline, detail);
    return fb.status === "retry" && !queueItems.some(q => q.id === activeSubmission.id);
  }
  const queuedRow = queueItems.find(q => q.id === activeSubmission.id);
  if (queuedRow) {
    if (queuedRow.status === "upgrade_required") {
      showFeedbackCard("warn", captions.upgrade_required, activeSubmission.title || captions.upgrade_required_detail);
      return false;
    }
    if (queuedRow.status === "protocol_error") {
      showFeedbackCard("warn", captions.protocol_error, activeSubmission.title);
      return false;
    }
    if (queuedRow.status === "offline" || lastPingStatus === "offline") {
      showFeedbackCard("warn", "已离线暂存，连上纸燕后自动同步", activeSubmission.title);
      return false;
    }
    if (queuedRow.status === "not_ready" || lastPingStatus === "not_ready") {
      showFeedbackCard("warn", "已暂存，请先打开纸燕", activeSubmission.title);
      return false;
    }
    if (queuedRow.status === "retry") {
      showFeedbackCard("warn", captions.retry, activeSubmission.title);
      return false;
    }
    showFeedbackCard("saving", "正在收入纸燕…", activeSubmission.title);
    return true;
  }
  return false;
}

async function refresh() {
  const seq = ++refreshed;
  const state = await send("state");
  if (seq !== refreshed || !state) return;
  const {
    enabled, visibleOnly, richCapture = false, catchUp, pending, paused,
    last, feedbacks = {}, batch, batchQueueCount = 0,
    hasUpgradeRequired = false, queueItems = [],
  } = state;
  lastHasUpgradeRequired = Boolean(hasUpgradeRequired || last?.status === "upgrade_required");
  updateSetupBanner();
  renderQueuePanel(queueItems);
  const activeInFlight = updateActiveFeedback(queueItems, feedbacks);
  const inFlight = submitting || activeInFlight;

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

  // Never show #retry while actively submitting / sending in flight.
  $("retry").hidden = inFlight || (
    !pending && lastPingStatus !== "offline" &&
    last?.status !== "upgrade_required" && last?.status !== "protocol_error"
  );

  const parts = [];
  if (pending) parts.push(pending + " 条待收");
  if (paused) parts.push(paused + " 条书签已暂停，恢复原收录设置后继续");
  if (last) {
    const time = new Date(last.at).toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit"});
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
  const res = await send("ping");
  const status = res?.status || "offline";
  lastPingStatus = status;
  const ok = status === "ready";
  $("connection").textContent = ok ? "本机已连接" : status === "not_ready" ? "资料库未就绪" : "未连接";
  $("connection").dataset.tone = ok ? "good" : "warn";
  updateSetupBanner();
  if (ok && (await send("state"))?.pending) await send("retry");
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
    target: {tabId: tab.id}, func: readTab, args: [mode],
  });
  if (!samePageUrl(page?.result?.url, tab.url)) throw new Error("changed");
  return page.result;
}

function classifyError(error) {
  const msg = String(error?.message || "");
  if (msg === "changed") return captions.changed;
  if (msg === "unsupported" || restrictedPageErrorRe.test(msg)) return captions.unsupported;
  return captions.capture_failed;
}

async function initTab() {
  [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  if (!tab?.url || !allowedUrl(canonicalizeClipUrl(tab.url)) || tab.incognito) {
    $("title").textContent = "打开网页后就能剪藏";
    $("kind-badge").hidden = true;
    $("auto-section").hidden = true;
    return;
  }
  const url = new URL(tab.url);
  const post = JianPosts.permalink(tab.url);
  const col = matchCollector(tab.url);
  const clipKind = clipKindFor(tab.url);
  const label = collectorLabelFor(tab.url);
  const hint = collectorHintFor(tab.url);
  const isX = JianPosts.isXHost(url.hostname);

  // Hide X bookmark auto-sync section on non-X pages without altering persisted settings.
  $("auto-section").hidden = !isX;

  const badgeText = post ? "X 帖子"
    : clipKind === "video_ingest" ? (label || "视频")
      : clipKind === "link_only" ? (label || "链接")
        : col ? (label || "网页正文")
          : isX ? "X 页面"
            : "网页正文";
  $("kind-badge").textContent = badgeText;
  $("kind-badge").hidden = !badgeText;

  $("domain").textContent = url.hostname;
  const canonicalUrl = canonicalizeClipUrl(tab.url);
  const displayTitle = (clipKind === "video_ingest" || clipKind === "link_only")
    ? (cleanTitleWithCollectors(tab.title || "", canonicalUrl) || url.hostname)
    : (tab.title || url.hostname);
  $("title").textContent = displayTitle;

  if (isX) {
    const route = JianPosts.bookmarkRoute(tab.url);
    const activeBookmarks = route === "bookmarks" || (route === "history" &&
      await chrome.tabs.sendMessage(tab.id, {kind: "onBookmarks"}, {frameId: 0}).catch(() => false));
    $("scan").hidden = !activeBookmarks;
    $("visit").hidden = !$("scan").hidden;
    if (!$("scan").hidden) $("way").hidden = false;
  }

  const page = await read("inspect").catch(() => ({}));
  const selection = page.selection || 0;
  let defaultMode;
  if (post) {
    option("post", "公开帖子", "通过 X 的公开链接取得文字。引用帖和媒体请看原帖。");
    option("visible", "仅可见文字", "仅保存当时已展开的帖子文字，不下载图片或收集评论。");
    option("rich", "完整帖子", "保存正文、引用帖、配图、封面与详情页已展开回复；不下载视频，评论独立于正文。");
    defaultMode = selection ? "selection" : "post";
  } else if (clipKind === "video_ingest") {
    option(
      "video",
      "收藏视频",
      hint || "仅保存视频链接、干净标题和封面预览，由纸燕在后台解析字幕与详情（不抓取网页评论）。",
    );
    defaultMode = "video";
  } else if (clipKind === "link_only") {
    defaultMode = selection ? "selection" : "link";
  } else if (col?.scriptFile) {
    option(
      "page",
      label || "网页正文",
      hint || "保存可见正文、配图与已展开评论（不下载视频，评论独立于正文）。",
    );
    defaultMode = selection ? "selection" : "page";
  } else if (!isX && page.url) {
    option(
      "page",
      label || "网页正文",
      hint || "保存正文、配图与图表（离线归档）。",
    );
    defaultMode = selection ? "selection" : "page";
  } else {
    defaultMode = selection ? "selection" : "link";
  }
  option("selection", "选中文字", "仅保存选中的 " + selection + " 个字，最多 8,000 字。", !selection);
  option("link", "只存链接", hint && clipKind === "link_only" ? hint : "保留标题和原链接，不读取正文或下载文件。");
  $("clip").hidden = false;
  $("mode-" + defaultMode).click();
  await restorePersistedBlockedDraft(canonicalUrl);
}

$("clip").addEventListener("submit", async event => {
  event.preventDefault();
  if (submitting) return;
  submitting = true;
  setSaveButtonState(true);
  $("retry").hidden = true;
  notice();
  showFeedbackCard("saving", "正在收入纸燕…", $("title").textContent || "");
  try {
    const [active] = await chrome.tabs.query({active: true, currentWindow: true});
    if (active?.id !== tab.id || !samePageUrl(active.url, tab.url)) {
      showFeedbackCard("warn", captions.changed);
      return notice(captions.changed);
    }
    let clip;
    if (chosen === "video") {
      // NEVER call readRichPage() or inject raster.js on video_ingest pages.
      const [meta] = await chrome.scripting.executeScript({
        target: {tabId: tab.id},
        func: readVideoMeta,
      });
      if (!meta?.result?.url || !samePageUrl(meta.result.url, tab.url)) {
        showFeedbackCard("warn", captions.changed);
        return notice(captions.changed);
      }
      const canonicalUrl = canonicalizeClipUrl(meta.result.url);
      const cleanTitle = cleanTitleWithCollectors(meta.result.title || tab.title || "", canonicalUrl);
      clip = {
        mode: "video_ingest",
        url: canonicalUrl,
        title: cleanTitle,
        ...(meta.result.cover_preview_url ? {cover_preview_url: meta.result.cover_preview_url} : {}),
      };
    } else if (chosen === "visible") {
      const result = await chrome.tabs.sendMessage(tab.id, {kind: "postText"}, {frameId: 0});
      if (!result || result.url !== JianPosts.permalink(tab.url)) {
        showFeedbackCard("warn", captions.changed);
        return notice(captions.changed);
      }
      clip = {mode: "post_visible", url: result.url, text: result.text || ""};
    } else if (chosen === "rich") {
      const result = await chrome.tabs.sendMessage(tab.id, {kind: "postSnapshot"}, {frameId: 0});
      if (!result || result.url !== JianPosts.permalink(tab.url)) {
        showFeedbackCard("warn", captions.changed);
        return notice(captions.changed);
      }
      clip = result.snapshot
        ? {mode: "post_rich", url: result.url, snapshot: result.snapshot}
        : {mode: "post_visible", url: result.url, text: ""};
    } else if (chosen === "post") {
      clip = {mode: "post", url: JianPosts.permalink(tab.url)};
    } else if (chosen === "link") {
      clip = {mode: "link", url: canonicalizeClipUrl(tab.url), title: tab.title?.slice(0, 300)};
    } else if (chosen === "page") {
      if (clipKindFor(tab.url) === "link_only") {
        const canonicalUrl = canonicalizeClipUrl(tab.url);
        clip = {mode: "link", url: canonicalUrl, title: cleanTitleWithCollectors(tab.title || "", canonicalUrl)};
      } else {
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
            showFeedbackCard("warn", captions.changed);
            return notice(captions.changed);
          }
          if (res.result.error) {
            showFeedbackCard("warn", captions[res.result.error] || captions.failed);
            return notice(captions[res.result.error]);
          }
          clip = {mode: "page_rich", ...res.result, url: canonicalizeClipUrl(res.result.url)};
        } else {
          await chrome.scripting.executeScript({target: {tabId: tab.id}, files: ["raster.js"]});
          const [rich] = await chrome.scripting.executeScript({
            target: {tabId: tab.id},
            func: readRichPage,
            args: [metaSelectorsFor(tab.url)],
          });
          if (!samePageUrl(rich?.result?.url, tab.url)) {
            showFeedbackCard("warn", captions.changed);
            return notice(captions.changed);
          }
          if (rich.result.error) {
            showFeedbackCard("warn", captions[rich.result.error] || captions.failed);
            return notice(captions[rich.result.error]);
          }
          clip = {mode: "page_rich", ...rich.result, url: canonicalizeClipUrl(rich.result.url)};
        }
      }
    } else {
      const {source, ...page} = await read(chosen);
      if (page.error) {
        showFeedbackCard("warn", captions[page.error] || captions.failed);
        return notice(captions[page.error]);
      }
      clip = {mode: chosen, ...page, url: source || canonicalizeClipUrl(page.url)};
    }
    const rawNote = $("note").value;
    const rawTags = $("tags").value;
    clip.note = rawNote.trim();
    clip.tags = [...new Set(rawTags.split(/[,，]/).map(t => t.trim()).filter(Boolean))];
    const check = payload(clip);
    if (check.error) {
      showFeedbackCard("warn", captions[check.error] || captions.failed);
      return notice(captions[check.error]);
    }
    const draftToClear = restoredDraftId || "";
    const result = await send("save", {clip, sourceDraftId: draftToClear});
    if (!result) {
      showFeedbackCard("warn", captions.failed);
      return notice(captions.failed);
    }
    if (result.status === "already_queued" && result.item) {
      activeSubmission = {
        id: result.item.id,
        rev: result.item.rev || 1,
        title: result.item.title || clip.title || "",
        mode: result.item.mode || clip.mode,
        url: result.item.url || clip.url,
      };
      showFeedbackCard("saving", captions.already_queued, activeSubmission.title);
      await refresh();
      return;
    }
    if (result.status !== "queued") {
      const tone = result.status === "exists" ? "good" : "warn";
      showFeedbackCard(tone, captions[result.status] || captions.failed, clip.title || "");
      return notice(result.status === "exists" ? "" : (captions[result.status] || captions.failed));
    }
    if (result.item) {
      restoredDraftId = null;
      lastDraft = {id: result.item.id, rev: result.item.rev || 1, note: rawNote, tags: rawTags};
      activeSubmission = {
        id: result.item.id,
        rev: result.item.rev || 1,
        title: result.item.title || clip.title || "",
        mode: result.item.mode || clip.mode,
        url: result.item.url || clip.url,
      };
      showFeedbackCard("saving", "正在收入纸燕…", activeSubmission.title);
    }
    $("note").value = "";
    $("tags").value = "";
    submitting = false;
    setSaveButtonState(false);
    await refresh();
    return;
  } catch (error) {
    const msg = classifyError(error);
    showFeedbackCard("warn", msg);
    notice(msg);
  } finally {
    submitting = false;
    setSaveButtonState(false);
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
initTab().catch(err => notice(classifyError(err)));
refresh();
connect();
