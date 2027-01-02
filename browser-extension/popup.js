import "./posts.js";
import {
  cleanTitleWithCollectors,
  clipKindFor,
  collectorHintFor,
  collectorLabelFor,
  matchCollector,
  metaSelectorsFor,
  videoMetaConfigFor,
} from "./collectors.js";
import {readRichPage, readTab, readVideoMeta} from "./capture.js";
import {
  DEFAULT_LOCALE,
  LOCALE_STORAGE_KEY,
  applyI18nToDom,
  getLocale,
  normalizeLocale,
  setLocale,
  t,
} from "./i18n.js";
import {allowedUrl, canonicalizeClipUrl, hasRawUnsafeQuery, payload, samePageUrl} from "./validation.js";

const $ = id => document.getElementById(id);
const send = (kind, data = {}) => chrome.runtime.sendMessage({kind, ...data});

const warnings = new Set(["needs_content", "removed", "blocked", "empty", "unsupported",
  "too_long", "offline", "not_ready", "retry", "queue_full", "upgrade_required",
  "protocol_error", "failed", "capture_failed"]);
const terminalSuccess = new Set([
  "saved", "updated", "linked", "excerpt", "annotated", "exists", "kept", "file_registered",
]);
const restrictedPageErrorRe = /(?:cannot access contents of url|cannot access a chrome|extensions gallery cannot be scripted|no tab with id|frame was removed|cannot script|missing host permission)/i;

let currentLocale = DEFAULT_LOCALE;
let tab;
let tabContext = null;
let chosen = "";
let userPickedMode = false;
let selectionCount = 0;
let pageScriptable = true;
let refreshed = 0;
let lastPingStatus = "";
let lastHasUpgradeRequired = false;
let lastOverviewState = null;
let submitting = false;
let activeSubmission = null;
let lastDraft = null;
let restoredDraftId = null;

function caption(status, locale = currentLocale) {
  if (!status) return "";
  const key = `caption.${status}`;
  const val = t(locale, key);
  return val !== key ? val : t(locale, "caption.failed");
}

function queueStatusLabel(status, locale = currentLocale) {
  const key = `queue.status.${status}`;
  const val = t(locale, key);
  return val !== key ? val : status;
}

function setSaveButtonState(saving) {
  $("save").disabled = saving;
  $("save-label").textContent = t(currentLocale, saving ? "clip.saving" : "clip.save");
}

function setExtraExpanded(expanded, {focusNote = false} = {}) {
  const toggle = $("extra-toggle");
  const fields = $("extra-fields");
  if (!toggle || !fields) return;
  fields.hidden = !expanded;
  toggle.hidden = expanded;
  toggle.setAttribute("aria-expanded", String(expanded));
  if (expanded && focusNote) {
    $("note").focus();
  }
}

function updateLangToggle() {
  const btn = $("lang-toggle");
  if (!btn) return;
  btn.textContent = currentLocale === "en-US" ? "中" : "EN";
  btn.setAttribute("aria-label", t(currentLocale, "lang.toggleAria"));
}

function updateConnectionBadge() {
  if (!lastPingStatus) {
    $("connection").textContent = t(currentLocale, "conn.connecting");
    $("connection").dataset.tone = "";
    return;
  }
  const ok = lastPingStatus === "ready";
  $("connection").textContent = ok
    ? t(currentLocale, "conn.connected")
    : lastPingStatus === "not_ready"
      ? t(currentLocale, "conn.notReady")
      : t(currentLocale, "conn.offline");
  $("connection").dataset.tone = ok ? "good" : "warn";
}

function updateSetupBanner() {
  if (lastPingStatus === "ready") {
    $("setup").hidden = !lastHasUpgradeRequired;
    if (lastHasUpgradeRequired) $("setup").textContent = caption("upgrade_required_detail");
    return;
  }
  if (!lastPingStatus) return;
  $("setup").hidden = false;
  if (lastPingStatus === "not_ready") {
    $("setup").textContent = caption("not_ready");
  } else if (lastPingStatus === "blocked") {
    $("setup").textContent = t(currentLocale, "setup.blocked");
  } else {
    $("setup").textContent = t(currentLocale, "setup.offline");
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

function formatFeedbackCard(fb, locale = currentLocale) {
  const status = fb.status;
  const title = fb.title || "";
  const mode = fb.savedAs || fb.mode || "";
  if (terminalSuccess.has(status)) {
    let headline = caption(status, locale) || t(locale, "feedback.savedFallback");
    if (status === "annotated") {
      headline = caption("annotated", locale);
    } else if (status === "kept") {
      headline = `${caption("kept", locale)} ✓`;
    } else if (status === "file_registered") {
      headline = `${caption("file_registered", locale)} ✓`;
    } else if (mode === "video_ingest") {
      const kind = collectorLabelFor(fb.url || "", locale) || t(locale, "badge.video");
      if (fb.queuedCapture) headline = t(locale, "feedback.videoQueued", {kind});
      else if (status === "exists") headline = t(locale, "feedback.exists");
      else headline = t(locale, "feedback.videoSaved", {kind});
    } else if (mode === "page_rich") {
      if (status === "exists") {
        headline = t(locale, "feedback.exists");
      } else if (fb.imagesSaved > 0) {
        headline = fb.imagesFailed > 0
          ? t(locale, "feedback.pageSavedWithImagesFailed", {saved: fb.imagesSaved, failed: fb.imagesFailed})
          : t(locale, "feedback.pageSavedWithImages", {saved: fb.imagesSaved});
      } else if (fb.imagesFailed > 0) {
        headline = t(locale, "feedback.pageSavedImagesFailed", {failed: fb.imagesFailed});
      } else if (status === "updated") {
        headline = `${caption("updated", locale)} ✓`;
      } else {
        headline = t(locale, "feedback.pageSaved");
      }
    } else if (!headline.endsWith("✓")) {
      headline += " ✓";
    }
    return {state: "good", headline, detail: title};
  }
  if (status === "offline") {
    return {state: "warn", headline: t(locale, "feedback.offlineQueued"), detail: title};
  }
  if (status === "not_ready") {
    return {state: "warn", headline: t(locale, "feedback.notReadyQueued"), detail: title};
  }
  if (status === "retry") {
    return {state: "warn", headline: caption("retry", locale), detail: title};
  }
  if (status === "upgrade_required") {
    return {
      state: "warn",
      headline: caption("upgrade_required", locale),
      detail: title || caption("upgrade_required_detail", locale),
    };
  }
  return {
    state: "warn",
    headline: caption(status, locale) || caption("failed", locale),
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
    ? t(currentLocale, "queue.summaryWithIssues", {total: queueItems.length, issues: issueCount})
    : t(currentLocale, "queue.summary", {total: queueItems.length});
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
    titleEl.textContent = item.title || hostLabel || t(currentLocale, "queue.untitled");
    const subEl = document.createElement("div");
    subEl.className = "queue-sub";
    subEl.textContent = queueStatusLabel(item.status);
    if (["upgrade_required", "protocol_error", "offline", "not_ready", "retry"].includes(item.status)) {
      subEl.dataset.tone = "warn";
    }
    meta.append(titleEl, subEl);

    const actions = document.createElement("div");
    actions.className = "queue-actions";
    if (!item.paused) {
      const retryBtn = document.createElement("button");
      retryBtn.type = "button";
      retryBtn.textContent = t(currentLocale, "queue.retry");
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
    discardBtn.textContent = t(currentLocale, "queue.discard");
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
    setExtraExpanded(true);
    restoredDraftId = draft.id || null;
    lastDraft = null;
    return t(currentLocale, "feedback.draftRestored");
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
  showFeedbackCard("warn", caption(draft.status) || caption("blocked"), msg);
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
      showFeedbackCard("warn", caption("upgrade_required"), activeSubmission.title || caption("upgrade_required_detail"));
      return false;
    }
    if (queuedRow.status === "protocol_error") {
      showFeedbackCard("warn", caption("protocol_error"), activeSubmission.title);
      return false;
    }
    if (queuedRow.status === "offline" || lastPingStatus === "offline") {
      showFeedbackCard("warn", t(currentLocale, "feedback.offlineQueued"), activeSubmission.title);
      return false;
    }
    if (queuedRow.status === "not_ready" || lastPingStatus === "not_ready") {
      showFeedbackCard("warn", t(currentLocale, "feedback.notReadyQueued"), activeSubmission.title);
      return false;
    }
    if (queuedRow.status === "retry") {
      showFeedbackCard("warn", caption("retry"), activeSubmission.title);
      return false;
    }
    showFeedbackCard("saving", t(currentLocale, "clip.saving"), activeSubmission.title);
    return true;
  }
  return false;
}

function renderOverviewState(state) {
  if (!state) return;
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
  $("sync-info").textContent = t(
    currentLocale,
    richCapture ? "auto.infoRich" : (visibleOnly ? "auto.infoVisible" : "auto.infoPublic"),
  );
  $("sync").checked = enabled;
  $("sync").disabled = false;

  // Never show #retry while actively submitting / sending in flight.
  $("retry").hidden = inFlight || (
    !pending && lastPingStatus !== "offline" &&
    last?.status !== "upgrade_required" && last?.status !== "protocol_error"
  );

  const parts = [];
  if (pending) parts.push(t(currentLocale, "footer.pending", {count: pending}));
  if (paused) parts.push(t(currentLocale, "footer.paused", {count: paused}));
  if (last) {
    const time = new Date(last.at).toLocaleTimeString(currentLocale, {hour: "2-digit", minute: "2-digit"});
    parts.push(t(currentLocale, "footer.last", {time, caption: caption(last.status)}));
  }
  $("status").textContent = parts.join(" · ") || t(currentLocale, "footer.defaultStatus");
  $("status").dataset.tone = (lastHasUpgradeRequired || warnings.has(last?.status)) ? "warn" : "";
  $("progress").hidden = !batch || (!pending && $("scan").hidden);
  if (batch) {
    $("progress").textContent =
      t(currentLocale, "footer.batchProgress", {done: batch.done, total: batch.total}) +
      (batch.partial ? t(currentLocale, "footer.batchPartial", {count: batch.partial}) : "") +
      (batch.rejected ? t(currentLocale, "footer.batchRejected", {count: batch.rejected}) : "") +
      (batch.skipped ? t(currentLocale, "footer.batchSkipped", {count: batch.skipped}) : "") +
      (batchQueueCount ? t(currentLocale, "footer.batchQueued", {count: batchQueueCount}) : "");
  }
}

async function refresh() {
  const seq = ++refreshed;
  const state = await send("state");
  if (seq !== refreshed || !state) return;
  lastOverviewState = state;
  renderOverviewState(state);
}

async function connect() {
  const res = await send("ping");
  const status = res?.status || "offline";
  lastPingStatus = status;
  const ok = status === "ready";
  updateConnectionBadge();
  updateSetupBanner();
  if (ok && (await send("state"))?.pending) await send("retry");
  await refresh();
}

function selectMode(mode, {byUser = false} = {}) {
  const btn = $("mode-" + mode);
  if (!btn || btn.disabled) return false;
  chosen = mode;
  if (byUser) userPickedMode = true;
  notice();
  for (const other of $("modes").children) {
    other.setAttribute("aria-pressed", String(other === btn));
  }
  $("hint").textContent = btn.dataset.hint || "";
  return true;
}

function option(mode, name, hint, disabled = false) {
  const button = document.createElement("button");
  button.type = "button";
  button.id = "mode-" + mode;
  button.textContent = name;
  button.disabled = disabled;
  button.dataset.hint = hint;
  button.setAttribute("aria-pressed", "false");
  if (disabled && mode === "selection") {
    button.title = t(currentLocale, "mode.selectionDisabledTitle");
  }
  button.onclick = () => selectMode(mode, {byUser: true});
  $("modes").append(button);
}

function renderTabModes({preserveChosen = false} = {}) {
  if (!tabContext) return;
  const {post, col, clipKind, isX} = tabContext;
  const label = collectorLabelFor(tab.url, currentLocale);
  const hint = collectorHintFor(tab.url, currentLocale);

  const badgeText = post ? t(currentLocale, "badge.xPost")
    : clipKind === "video_ingest" ? (label || t(currentLocale, "badge.video"))
      : clipKind === "link_only" ? (label || t(currentLocale, "badge.link"))
        : col ? (label || t(currentLocale, "badge.article"))
          : isX ? t(currentLocale, "badge.xPage")
            : t(currentLocale, "badge.article");
  $("kind-badge").textContent = badgeText;
  $("kind-badge").hidden = !badgeText;

  $("modes").replaceChildren();
  let defaultMode;
  if (post) {
    option("rich", t(currentLocale, "mode.rich"), t(currentLocale, "mode.richHint"));
    option("post", t(currentLocale, "mode.post"), t(currentLocale, "mode.postHint"));
    option("visible", t(currentLocale, "mode.visible"), t(currentLocale, "mode.visibleHint"));
    defaultMode = selectionCount ? "selection" : "rich";
  } else if (clipKind === "video_ingest") {
    option("video", t(currentLocale, "mode.video"), hint || t(currentLocale, "mode.videoHint"));
    defaultMode = "video";
  } else if (clipKind === "link_only") {
    defaultMode = selectionCount ? "selection" : "link";
  } else if (col?.scriptFile) {
    option("page", label || t(currentLocale, "mode.page"), hint || t(currentLocale, "mode.collectorPageHint"));
    defaultMode = selectionCount ? "selection" : "page";
  } else if (!isX && pageScriptable) {
    option("page", label || t(currentLocale, "mode.page"), hint || t(currentLocale, "mode.pageHint"));
    defaultMode = selectionCount ? "selection" : "page";
  } else {
    defaultMode = selectionCount ? "selection" : "link";
  }
  option(
    "selection",
    t(currentLocale, "mode.selection"),
    t(currentLocale, "mode.selectionHint", {count: selectionCount}),
    !selectionCount,
  );
  option(
    "link",
    t(currentLocale, "mode.link"),
    hint && clipKind === "link_only" ? hint : t(currentLocale, "mode.linkHint"),
  );

  const targetMode = preserveChosen && chosen && $("mode-" + chosen) && !$("mode-" + chosen).disabled
    ? chosen
    : defaultMode;
  selectMode(targetMode);
}

function applyLocaleUi(locale) {
  currentLocale = applyI18nToDom(document, locale);
  updateLangToggle();
  setSaveButtonState(submitting);
  updateConnectionBadge();
  updateSetupBanner();
  if (tabContext) {
    renderTabModes({preserveChosen: true});
  } else if (tab !== undefined && (!tab?.url || !allowedUrl(canonicalizeClipUrl(tab.url)) || tab.incognito)) {
    $("title").textContent = t(currentLocale, "editor.openPage");
  }
  if (!$("scan").hidden) {
    $("scan").textContent = t(currentLocale, $("importer").hidden ? "auto.scan" : "auto.backToClip");
  }
  if (!$("importer").hidden) {
    count();
  }
  if (lastOverviewState) {
    renderOverviewState(lastOverviewState);
  }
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
  if (msg === "changed") return caption("changed");
  if (msg === "unsupported" || restrictedPageErrorRe.test(msg)) return caption("unsupported");
  return caption("capture_failed");
}

async function initTab() {
  [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  if (!tab?.url || hasRawUnsafeQuery(tab.url) || !allowedUrl(canonicalizeClipUrl(tab.url)) || tab.incognito) {
    tabContext = null;
    $("title").textContent = t(currentLocale, "editor.openPage");
    $("kind-badge").hidden = true;
    $("auto-section").hidden = true;
    return;
  }
  const url = new URL(tab.url);
  const post = JianPosts.permalink(tab.url);
  const col = matchCollector(tab.url);
  const clipKind = clipKindFor(tab.url);
  const isX = JianPosts.isXHost(url.hostname);
  const canonicalUrl = canonicalizeClipUrl(tab.url);

  tabContext = {url, post, col, clipKind, isX, canonicalUrl};
  selectionCount = 0;
  pageScriptable = true;
  userPickedMode = false;

  // Hide X bookmark auto-sync section on non-X pages without altering persisted settings.
  $("auto-section").hidden = !isX;
  $("domain").textContent = url.hostname;
  const displayTitle = (clipKind === "video_ingest" || clipKind === "link_only")
    ? (cleanTitleWithCollectors(tab.title || "", canonicalUrl) || url.hostname)
    : (tab.title || url.hostname);
  $("title").textContent = displayTitle;

  // Render #clip and #save immediately from tab.url + tab.title (zero startup waterfall).
  renderTabModes();
  $("clip").hidden = false;
  $("save").focus({preventScroll: true});

  // Restore any persisted blocked draft asynchronously without blocking first paint.
  restorePersistedBlockedDraft(canonicalUrl).catch(() => {});

  if (isX) {
    const route = JianPosts.bookmarkRoute(tab.url);
    const applyBookmarkControls = activeBookmarks => {
      $("scan").hidden = !activeBookmarks;
      $("visit").hidden = !$("scan").hidden;
      if (!$("scan").hidden) $("way").hidden = false;
    };
    if (route === "bookmarks") {
      applyBookmarkControls(true);
    } else if (route === "history") {
      applyBookmarkControls(false);
      chrome.tabs.sendMessage(tab.id, {kind: "onBookmarks"}, {frameId: 0})
        .then(ok => applyBookmarkControls(Boolean(ok)))
        .catch(() => {});
    } else {
      applyBookmarkControls(false);
    }
  }

  // Skip inspect on video_ingest and link_only pages; run asynchronously elsewhere.
  if (clipKind !== "video_ingest" && clipKind !== "link_only") {
    read("inspect").then(page => {
      const nextSelection = page?.selection || 0;
      const nextScriptable = Boolean(page?.url);
      if (nextSelection === selectionCount && nextScriptable === pageScriptable) return;
      selectionCount = nextSelection;
      pageScriptable = nextScriptable;
      const shouldPreserve = userPickedMode || submitting || (nextSelection === 0 && pageScriptable);
      renderTabModes({preserveChosen: shouldPreserve});
    }).catch(() => {
      if (!isX && !col && pageScriptable) {
        pageScriptable = false;
        renderTabModes({preserveChosen: userPickedMode || submitting});
      }
    });
  }
}

$("extra-toggle").onclick = () => setExtraExpanded(true, {focusNote: true});
$("lang-toggle").onclick = async () => {
  const next = currentLocale === "en-US" ? "zh-CN" : "en-US";
  const saved = await setLocale(next);
  applyLocaleUi(saved);
};

for (const field of [$("note"), $("tags")]) {
  field.addEventListener("keydown", event => {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      $("clip").requestSubmit();
    }
  });
}

$("clip").addEventListener("submit", async event => {
  event.preventDefault();
  if (submitting) return;
  submitting = true;
  setSaveButtonState(true);
  $("retry").hidden = true;
  notice();
  showFeedbackCard("saving", t(currentLocale, "clip.saving"), $("title").textContent || "");
  try {
    const [active] = await chrome.tabs.query({active: true, currentWindow: true});
    if (active?.id !== tab.id || !samePageUrl(active.url, tab.url)) {
      showFeedbackCard("warn", caption("changed"));
      return notice(caption("changed"));
    }
    let clip;
    if (chosen === "video") {
      // NEVER call readRichPage() or inject raster.js on video_ingest pages.
      const videoMetaCfg = videoMetaConfigFor(tab.url);
      const [meta] = await chrome.scripting.executeScript({
        target: {tabId: tab.id},
        func: readVideoMeta,
        ...(videoMetaCfg ? {args: [videoMetaCfg]} : {}),
      });
      if (!meta?.result?.url || !samePageUrl(meta.result.url, tab.url)) {
        showFeedbackCard("warn", caption("changed"));
        return notice(caption("changed"));
      }
      const canonicalUrl = canonicalizeClipUrl(meta.result.url);
      const cleanTitle = cleanTitleWithCollectors(meta.result.title || tab.title || "", canonicalUrl);
      clip = {
        mode: "video_ingest",
        url: meta.result.url,
        title: cleanTitle,
        ...(meta.result.cover_preview_url ? {cover_preview_url: meta.result.cover_preview_url} : {}),
      };
    } else if (chosen === "visible") {
      const result = await chrome.tabs.sendMessage(tab.id, {kind: "postText"}, {frameId: 0});
      if (!result || result.url !== JianPosts.permalink(tab.url)) {
        showFeedbackCard("warn", caption("changed"));
        return notice(caption("changed"));
      }
      clip = {mode: "post_visible", url: result.url, text: result.text || ""};
    } else if (chosen === "rich") {
      const result = await chrome.tabs.sendMessage(tab.id, {kind: "postSnapshot"}, {frameId: 0});
      if (!result || result.url !== JianPosts.permalink(tab.url)) {
        showFeedbackCard("warn", caption("changed"));
        return notice(caption("changed"));
      }
      clip = result.snapshot
        ? {mode: "post_rich", url: result.url, snapshot: result.snapshot}
        : {mode: "post_visible", url: result.url, text: ""};
    } else if (chosen === "post") {
      clip = {mode: "post", url: JianPosts.permalink(tab.url)};
    } else if (chosen === "link") {
      clip = {mode: "link", url: tab.url, title: tab.title?.slice(0, 300)};
    } else if (chosen === "page") {
      if (clipKindFor(tab.url) === "link_only") {
        const canonicalUrl = canonicalizeClipUrl(tab.url);
        clip = {mode: "link", url: tab.url, title: cleanTitleWithCollectors(tab.title || "", canonicalUrl)};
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
            showFeedbackCard("warn", caption("changed"));
            return notice(caption("changed"));
          }
          if (res.result.error) {
            showFeedbackCard("warn", caption(res.result.error));
            return notice(caption(res.result.error));
          }
          clip = {mode: "page_rich", ...res.result, url: res.result.url};
        } else {
          await chrome.scripting.executeScript({target: {tabId: tab.id}, files: ["raster.js"]});
          const [rich] = await chrome.scripting.executeScript({
            target: {tabId: tab.id},
            func: readRichPage,
            args: [metaSelectorsFor(tab.url)],
          });
          if (!samePageUrl(rich?.result?.url, tab.url)) {
            showFeedbackCard("warn", caption("changed"));
            return notice(caption("changed"));
          }
          if (rich.result.error) {
            showFeedbackCard("warn", caption(rich.result.error));
            return notice(caption(rich.result.error));
          }
          clip = {mode: "page_rich", ...rich.result, url: rich.result.url};
        }
      }
    } else {
      const {source, ...page} = await read(chosen);
      if (page.error) {
        showFeedbackCard("warn", caption(page.error));
        return notice(caption(page.error));
      }
      clip = {mode: chosen, ...page, url: source || page.url};
    }
    const rawNote = $("note").value;
    const rawTags = $("tags").value;
    clip.note = rawNote.trim();
    clip.tags = [...new Set(rawTags.split(/[,，]/).map(t => t.trim()).filter(Boolean))];
    const check = payload(clip);
    if (check.error) {
      showFeedbackCard("warn", caption(check.error));
      return notice(caption(check.error));
    }
    const draftToClear = restoredDraftId || "";
    const result = await send("save", {clip, sourceDraftId: draftToClear});
    if (!result) {
      showFeedbackCard("warn", caption("failed"));
      return notice(caption("failed"));
    }
    if (result.status === "already_queued" && result.item) {
      activeSubmission = {
        id: result.item.id,
        rev: result.item.rev || 1,
        title: result.item.title || clip.title || "",
        mode: result.item.mode || clip.mode,
        url: result.item.url || clip.url,
      };
      showFeedbackCard("saving", caption("already_queued"), activeSubmission.title);
      await refresh();
      return;
    }
    if (result.status !== "queued") {
      const tone = result.status === "exists" ? "good" : "warn";
      showFeedbackCard(tone, caption(result.status), clip.title || "");
      return notice(result.status === "exists" ? "" : caption(result.status));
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
      showFeedbackCard("saving", t(currentLocale, "clip.saving"), activeSubmission.title);
    }
    $("note").value = "";
    $("tags").value = "";
    setExtraExpanded(false);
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
  if (state.enabled !== enabled) notice(caption("failed"));
  else if (event.target === $("sync") && enabled) notice(t(currentLocale, "auto.enabledRefreshHint"));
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
  $("import").textContent = n
    ? t(currentLocale, "importer.importCount", {count: n})
    : t(currentLocale, "importer.import");
  $("import").disabled = !n;
  $("all").textContent = t(
    currentLocale,
    n === $("posts").children.length ? "importer.deselectAll" : "importer.selectAll",
  );
}

$("scan").onclick = async () => {
  notice();
  if (!$("importer").hidden) {
    $("editor").hidden = false;
    $("importer").hidden = true;
    $("scan").textContent = t(currentLocale, "auto.scan");
    return;
  }
  const posts = await chrome.tabs.sendMessage(tab.id, {kind: "scan"}, {frameId: 0}).catch(() => null);
  if (!posts) return notice(t(currentLocale, "importer.refreshNeeded"));
  if (!posts.length) return notice(t(currentLocale, "importer.noneFound"));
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
  $("scan").textContent = t(currentLocale, "auto.backToClip");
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
    notice(t(currentLocale, "importer.listChanged"));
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
  else notice(caption(lastStatus));
  count();
  await refresh();
};

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  if (LOCALE_STORAGE_KEY in changes) {
    applyLocaleUi(normalizeLocale(changes[LOCALE_STORAGE_KEY]?.newValue));
  }
  refresh();
});

getLocale().then(loc => {
  if (loc !== currentLocale) applyLocaleUi(loc);
  else updateLangToggle();
}).catch(() => {});
initTab().catch(err => notice(classifyError(err)));
refresh();
connect();
