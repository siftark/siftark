// CSP-safe bilingual i18n module for Siftark browser extension (zh-CN / en-US).
// Zero eval, zero innerHTML, zero dynamic code generation.

export const DEFAULT_LOCALE = "zh-CN";
export const SUPPORTED_LOCALES = ["zh-CN", "en-US"];
export const LOCALE_STORAGE_KEY = "ui_language";

export const MESSAGES = {
  "zh-CN": {
    "popup.title": "纸燕 · 浏览器剪藏",
    "header.brand": "纸燕",
    "lang.toggleAria": "切换界面语言为英文",
    "conn.connecting": "连接中",
    "conn.connected": "本机已连接",
    "conn.notReady": "资料库未就绪",
    "conn.offline": "未连接",
    "setup.default": "还没连上本机纸燕。请在纸燕的「浏览器剪藏」中连接当前浏览器，待收内容会留在本机。",
    "setup.blocked": "扩展连接被拦截，请在纸燕重新连接当前浏览器。",
    "setup.offline": "当前未连接本机纸燕。待收内容已保存在本机队列，打开纸燕后会自动补送。",
    "editor.loading": "读取当前页面…",
    "editor.openPage": "打开网页后就能剪藏",
    "clip.modesAria": "剪藏方式",
    "clip.addNoteTags": "+ 添加备注或标签…",
    "clip.notePlaceholder": "写点想法…",
    "clip.noteAria": "个人备注",
    "clip.tagsPlaceholder": "添加标签，用逗号隔开",
    "clip.tagsAria": "标签",
    "clip.save": "收进纸燕",
    "clip.saving": "正在收入纸燕…",
    "badge.xPost": "X 帖子",
    "badge.xPage": "X 页面",
    "badge.video": "视频",
    "badge.link": "链接",
    "badge.article": "网页正文",
    "mode.post": "公开帖子",
    "mode.postHint": "通过 X 的公开链接取得文字。引用帖和媒体请看原帖。",
    "mode.visible": "仅可见文字",
    "mode.visibleHint": "仅保存当时已展开的帖子文字，不下载图片或收集评论。",
    "mode.rich": "完整帖子",
    "mode.richHint": "保存正文、引用帖、配图、封面与详情页已展开回复；不下载视频，评论独立于正文。",
    "mode.video": "收藏视频",
    "mode.videoHint": "仅保存视频链接、干净标题和封面预览，由纸燕在后台解析字幕与详情（不抓取网页评论）。",
    "mode.page": "网页正文",
    "mode.pageHint": "保存正文、配图与图表（离线归档）。",
    "mode.collectorPageHint": "保存可见正文、配图与已展开评论（不下载视频，评论独立于正文）。",
    "mode.selection": "选中文字",
    "mode.selectionHint": "仅保存选中的 {count} 个字，最多 8,000 字。",
    "mode.selectionDisabledTitle": "请先在网页中选中文字",
    "mode.link": "只存链接",
    "mode.linkHint": "保留标题和原链接，不读取正文或下载文件。",
    "caption.saved": "已保存正文",
    "caption.updated": "已保存新版本",
    "caption.excerpt": "选段已保存到摘录本",
    "caption.linked": "已保存链接",
    "caption.annotated": "已在纸燕中（已补充备注或标签）",
    "caption.exists": "已在纸燕中",
    "caption.kept": "保留本地较完整版本",
    "caption.queued": "正在收入纸燕…",
    "caption.already_queued": "正在等待同步，已在待收队列中",
    "caption.needs_content": "已收链接 · 待补帖子文字",
    "caption.removed": "此项已在纸燕中移除，未自动恢复",
    "caption.file_registered": "已登记文件链接，未下载文件",
    "caption.blocked": "未保存。请检查链接或内容是否含有凭证。",
    "caption.too_long": "内容过长，请缩小选段或只存链接。",
    "caption.tags": "最多 5 个标签，每个不超过 40 个字。",
    "caption.unsupported": "此页不支持剪藏。请打开普通网页或单条帖子。",
    "caption.capture_failed": "读取页面时出错，请刷新页面后重试（未改动原网页）。",
    "caption.empty": "没找到可保存的正文，请选择一段文字或只存链接。",
    "caption.offline": "未连接纸燕",
    "caption.not_ready": "请先打开正式版纸燕，准备好本机资料库。",
    "caption.retry": "纸燕暂时忙，稍后自动重试",
    "caption.queue_full": "待收队列已满。请先连接本机纸燕再重试。",
    "caption.upgrade_required": "需要更新桌面端",
    "caption.upgrade_required_detail": "当前纸燕版本较旧，无法接收此内容格式。待收内容已为你安全保留。",
    "caption.protocol_error": "纸燕返回了异常状态，请检查客户端版本后重试。",
    "caption.failed": "写入待收队列失败，请重试。",
    "caption.changed": "页面已变化，请重新打开剪藏。",
    "feedback.savedFallback": "已保存",
    "feedback.videoQueued": "已收入{kind}，正在后台解析封面与字幕 ✓",
    "feedback.videoSaved": "已收入{kind} ✓",
    "feedback.exists": "已在纸燕中 ✓",
    "feedback.pageSavedWithImages": "已保存正文与 {saved} 张配图 ✓",
    "feedback.pageSavedWithImagesFailed": "已保存正文与 {saved} 张配图（{failed} 张未下载） ✓",
    "feedback.pageSavedImagesFailed": "已保存正文（{failed} 张配图未下载） ✓",
    "feedback.pageSaved": "已保存正文 ✓",
    "feedback.offlineQueued": "已离线暂存，连上纸燕后自动同步",
    "feedback.notReadyQueued": "已暂存，请先打开纸燕",
    "feedback.draftRestored": "已为你保留刚才填写的备注与标签。",
    "queue.title": "待收队列",
    "queue.summary": "待收队列（{total} 条）",
    "queue.summaryWithIssues": "待收队列（{total} 条 · {issues} 条需留意）",
    "queue.untitled": "未命名项目",
    "queue.retry": "重试",
    "queue.discard": "移除",
    "queue.status.pending": "待同步",
    "queue.status.offline": "离线暂存",
    "queue.status.not_ready": "待打开纸燕",
    "queue.status.retry": "待重试",
    "queue.status.upgrade_required": "需更新桌面端",
    "queue.status.protocol_error": "返回异常",
    "queue.status.paused": "已暂停",
    "importer.heading": "补收 X 书签",
    "importer.desc": "只列出当前页面里已加载的书签，每批最多 20 条。",
    "importer.selectAll": "全选",
    "importer.deselectAll": "取消全选",
    "importer.import": "补收所选",
    "importer.importCount": "补收所选 · {count}",
    "importer.refreshNeeded": "请刷新一次 X 书签页后再试。",
    "importer.noneFound": "没有识别到已加载的书签，请等待加载或往下滚动后再试。",
    "importer.listChanged": "书签列表已变化，请返回后重新选择。",
    "auto.label": "自动收录 X 书签",
    "auto.visit": "去书签页 ↗",
    "auto.methodLabel": "书签内容",
    "auto.methodPublic": "链接和公开文字",
    "auto.methodVisible": "链接和页面可见文字",
    "auto.methodRich": "完整帖子（含引用、配图与回复）",
    "auto.catchUp": "打开 X 书签页时自动补收前 20 条（完整帖子模式下打开已收藏详情页也会补充）",
    "auto.infoPublic": "在此浏览器点书签后，通过链接获取公开文字。取消书签后保留本地收藏。",
    "auto.infoVisible": "仅保存链接和当时已展开的帖子文字，不下载图片或收集评论。",
    "auto.infoRich": "保存已展开正文、引用帖、配图与视频封面，详情页附带已展开回复；不自动下载视频，评论独立于正文。",
    "auto.scan": "补收当前页的书签",
    "auto.backToClip": "返回剪藏",
    "auto.enabledRefreshHint": "已开启。安装前打开的 X 页面请先刷新。",
    "footer.defaultStatus": "保存到本机 · 不自动调用 AI",
    "footer.retry": "重试",
    "footer.pending": "{count} 条待收",
    "footer.paused": "{count} 条书签已暂停，恢复原收录设置后继续",
    "footer.last": "上次 {time} · {caption}",
    "footer.batchProgress": "补收进度 {done}/{total}",
    "footer.batchPartial": " · {count} 条需检查",
    "footer.batchRejected": " · {count} 条未收，请检查内容",
    "footer.batchSkipped": " · {count} 条已收或等待中",
    "footer.batchQueued": " · 另有 {count} 批排队中",
    "menu.selection": "把选段收进纸燕",
    "menu.link": "把链接收进纸燕",
    "menu.page": "剪藏此页（正文或视频）",
    "toast.saved": "已保存到纸燕",
    "toast.updated": "已保存新版本",
    "toast.excerpt": "选段已保存到摘录本",
    "toast.linked": "已保存链接",
    "toast.file_registered": "已登记文件链接，未下载文件",
    "toast.annotated": "已在纸燕中（已补充备注或标签）",
    "toast.exists": "已在纸燕中",
    "toast.kept": "已保留本地较完整版本",
    "toast.already_queued": "正在等待同步，已在待收队列中",
    "toast.queued": "正在收入纸燕…",
    "toast.needs_content": "已收链接，待补帖子文字",
    "toast.removed": "此项已在纸燕中移除",
    "toast.blocked": "未保存：请检查链接或内容",
    "toast.too_long": "内容过长，请缩小选段",
    "toast.empty": "没找到可保存的正文",
    "toast.unsupported": "此页暂不支持剪藏",
    "toast.offline": "已离线暂存，连上纸燕后自动同步",
    "toast.not_ready": "已暂存，请先打开纸燕",
    "toast.retry": "纸燕暂时忙，稍后自动重试",
    "toast.queue_full": "待收队列已满，请先连接纸燕",
    "toast.upgrade_required": "需要更新桌面端（内容已安全保留）",
    "toast.protocol_error": "同步返回异常，请检查桌面端版本",
    "toast.failed": "剪藏失败，请重试",
    "toast.videoQueued": "已收入{kind}，后台解析中 ✓",
    "toast.videoSaved": "已收入{kind} ✓",
    "toast.pageSavedWithImages": "已保存正文与 {saved} 张配图 ✓",
    "toast.pageSavedWithImagesFailed": "已保存正文与 {saved} 张配图（{failed} 张未下载） ✓",
    "toast.pageSaved": "已保存正文 ✓",
    "action.defaultTitle": "收进纸燕",
    "action.pending": "纸燕 · {count} 条待收",
    "action.pendingUpgrade": "纸燕 · {count} 条待收（需要更新桌面端）",
    "action.pendingProtocolError": "纸燕 · {count} 条待收（有异常需检查）",
    "action.pendingOffline": "纸燕 · {count} 条离线暂存，连上后自动同步",
    "action.pendingNotReady": "纸燕 · {count} 条待收（请先打开纸燕）",
    "action.attention": "纸燕 · 需要处理：{reason}",
    "action.attentionFallback": "请打开剪藏面板查看",
    "action.videoQueued": "纸燕 · 已收入{kind}，后台解析中",
    "action.videoSaved": "纸燕 · 已收入{kind}",
    "action.pageSavedImages": "纸燕 · 已保存正文与 {saved} 张配图",
    "action.exists": "纸燕 · 已在纸燕中",
    "action.annotated": "纸燕 · 已补充备注或标签",
    "action.excerpt": "纸燕 · 已保存选段",
    "action.linked": "纸燕 · 已保存链接",
    "action.file_registered": "纸燕 · 已登记文件链接",
    "action.kept": "纸燕 · 已保留本地版本",
    "action.updated": "纸燕 · 已保存新版本",
    "action.saved": "纸燕 · 已保存",
    "action.status.blocked": "内容或链接被拦截",
    "action.status.needs_content": "待补帖子文字",
    "action.status.removed": "已在纸燕中移除",
    "action.status.queue_full": "待收队列已满",
    "action.status.too_long": "内容过长",
    "action.status.empty": "没有可保存的正文",
    "action.status.unsupported": "此页暂不支持剪藏",
    "action.status.not_ready": "请先打开纸燕",
    "action.status.retry": "稍后自动重试",
    "action.status.offline": "未连接纸燕",
    "action.status.upgrade_required": "需要更新桌面端",
    "action.status.protocol_error": "桌面端返回异常",
  },
  "en-US": {
    "popup.title": "Siftark · Web Clipper",
    "header.brand": "Siftark",
    "lang.toggleAria": "Switch interface language to Chinese",
    "conn.connecting": "Connecting",
    "conn.connected": "Connected",
    "conn.notReady": "Library not ready",
    "conn.offline": "Disconnected",
    "setup.default": "Not connected to local Siftark yet. Connect this browser in Siftark's Browser Clipper settings; pending clips stay on this device.",
    "setup.blocked": "Extension connection was blocked. Please reconnect this browser in Siftark.",
    "setup.offline": "Not connected to local Siftark. Pending clips stay in your local queue and sync automatically once Siftark opens.",
    "editor.loading": "Reading current page…",
    "editor.openPage": "Open a web page to clip",
    "clip.modesAria": "Clip mode",
    "clip.addNoteTags": "+ Add note or tags…",
    "clip.notePlaceholder": "Add a note…",
    "clip.noteAria": "Personal note",
    "clip.tagsPlaceholder": "Add tags, separated by commas",
    "clip.tagsAria": "Tags",
    "clip.save": "Save to Siftark",
    "clip.saving": "Saving to Siftark…",
    "badge.xPost": "X Post",
    "badge.xPage": "X Page",
    "badge.video": "Video",
    "badge.link": "Link",
    "badge.article": "Article",
    "mode.post": "Public Post",
    "mode.postHint": "Fetches text from the public X link. Open the original post for quotes and media.",
    "mode.visible": "Visible Text",
    "mode.visibleHint": "Saves only the expanded text currently visible on the page, without downloading images or comments.",
    "mode.rich": "Full Post",
    "mode.richHint": "Saves post text, quoted post, images, video poster, and expanded replies on detail pages; videos are not downloaded and comments stay separate.",
    "mode.video": "Save Video",
    "mode.videoHint": "Saves only the video link, clean title, and cover preview; Siftark fetches captions and details in the background.",
    "mode.page": "Article",
    "mode.pageHint": "Saves article text, images, and charts for offline reading.",
    "mode.collectorPageHint": "Saves visible text, images, and expanded comments (videos are not downloaded and comments stay separate).",
    "mode.selection": "Selection",
    "mode.selectionHint": "Saves only the {count} selected characters (up to 8,000).",
    "mode.selectionDisabledTitle": "Select text on the page first",
    "mode.link": "Link Only",
    "mode.linkHint": "Saves only the title and URL without reading the body or downloading files.",
    "caption.saved": "Article saved",
    "caption.updated": "Saved updated version",
    "caption.excerpt": "Excerpt saved to notebook",
    "caption.linked": "Link saved",
    "caption.annotated": "Already in Siftark (note or tags added)",
    "caption.exists": "Already in Siftark",
    "caption.kept": "Kept fuller local version",
    "caption.queued": "Saving to Siftark…",
    "caption.already_queued": "Already in queue, waiting to sync",
    "caption.needs_content": "Link saved · post text needed",
    "caption.removed": "Removed in Siftark; not restored automatically",
    "caption.file_registered": "File link registered (not downloaded)",
    "caption.blocked": "Not saved. Check whether the URL or text contains credentials.",
    "caption.too_long": "Content is too long. Shorten the selection or save as link only.",
    "caption.tags": "Up to 5 tags, max 40 characters each.",
    "caption.unsupported": "This page cannot be clipped. Open a standard web page or a single post.",
    "caption.capture_failed": "Could not read this page. Refresh and try again (page was not modified).",
    "caption.empty": "No clippable content found. Select text or save as link only.",
    "caption.offline": "Siftark not connected",
    "caption.not_ready": "Open Siftark desktop and finish setting up your local library first.",
    "caption.retry": "Siftark is busy; will retry automatically",
    "caption.queue_full": "Pending queue is full. Connect Siftark and retry.",
    "caption.upgrade_required": "Desktop update required",
    "caption.upgrade_required_detail": "Your Siftark desktop version is older and cannot accept this clip format yet. Your clip is safely kept in the queue.",
    "caption.protocol_error": "Unexpected response from Siftark. Check your desktop app version and retry.",
    "caption.failed": "Could not queue clip. Please try again.",
    "caption.changed": "Page changed. Reopen the clipper and try again.",
    "feedback.savedFallback": "Saved",
    "feedback.videoQueued": "Saved {kind}; parsing cover & captions in background ✓",
    "feedback.videoSaved": "Saved {kind} ✓",
    "feedback.exists": "Already in Siftark ✓",
    "feedback.pageSavedWithImages": "Saved article with {saved} images ✓",
    "feedback.pageSavedWithImagesFailed": "Saved article with {saved} images ({failed} failed) ✓",
    "feedback.pageSavedImagesFailed": "Saved article ({failed} images failed) ✓",
    "feedback.pageSaved": "Saved article ✓",
    "feedback.offlineQueued": "Saved offline; will sync when Siftark connects",
    "feedback.notReadyQueued": "Queued; please open Siftark first",
    "feedback.draftRestored": "Restored your note and tags.",
    "queue.title": "Pending Queue",
    "queue.summary": "Pending queue ({total})",
    "queue.summaryWithIssues": "Pending queue ({total} · {issues} need attention)",
    "queue.untitled": "Untitled item",
    "queue.retry": "Retry",
    "queue.discard": "Remove",
    "queue.status.pending": "Pending",
    "queue.status.offline": "Queued offline",
    "queue.status.not_ready": "Open Siftark",
    "queue.status.retry": "Retrying soon",
    "queue.status.upgrade_required": "Update required",
    "queue.status.protocol_error": "Response error",
    "queue.status.paused": "Paused",
    "importer.heading": "Import X Bookmarks",
    "importer.desc": "Lists only bookmarks loaded on this page, up to 20 per batch.",
    "importer.selectAll": "Select all",
    "importer.deselectAll": "Clear all",
    "importer.import": "Import selected",
    "importer.importCount": "Import selected · {count}",
    "importer.refreshNeeded": "Refresh the X bookmarks page and try again.",
    "importer.noneFound": "No loaded bookmarks found. Wait for them to load or scroll down and retry.",
    "importer.listChanged": "The bookmark list changed. Go back and select again.",
    "auto.label": "Auto-save X bookmarks",
    "auto.visit": "Bookmarks ↗",
    "auto.methodLabel": "Capture mode",
    "auto.methodPublic": "Link and public text",
    "auto.methodVisible": "Link and visible text",
    "auto.methodRich": "Full post (quotes, images & replies)",
    "auto.catchUp": "Auto-import top 20 on X Bookmarks page (also enriches opened detail pages in Full Post mode)",
    "auto.infoPublic": "When you bookmark on X in this browser, Siftark saves the link and fetches public text. Unbookmarking keeps your local copy.",
    "auto.infoVisible": "Saves only the link and currently expanded post text, without downloading images or comments.",
    "auto.infoRich": "Saves expanded text, quoted post, images, and video poster, plus expanded replies on detail pages; videos are not downloaded and comments stay separate.",
    "auto.scan": "Import loaded bookmarks",
    "auto.backToClip": "Back to clipper",
    "auto.enabledRefreshHint": "Enabled. Refresh any X tabs opened before installation.",
    "footer.defaultStatus": "Saved locally · No automatic AI calls",
    "footer.retry": "Retry",
    "footer.pending": "{count} pending",
    "footer.paused": "{count} bookmark(s) paused; restore prior mode to resume",
    "footer.last": "Last {time} · {caption}",
    "footer.batchProgress": "Import {done}/{total}",
    "footer.batchPartial": " · {count} need review",
    "footer.batchRejected": " · {count} skipped, check content",
    "footer.batchSkipped": " · {count} already saved or queued",
    "footer.batchQueued": " · {count} more batch(es) queued",
    "menu.selection": "Clip selection to Siftark",
    "menu.link": "Save link to Siftark",
    "menu.page": "Clip this page (article or video)",
    "toast.saved": "Saved to Siftark",
    "toast.updated": "Saved updated version",
    "toast.excerpt": "Excerpt saved to notebook",
    "toast.linked": "Link saved",
    "toast.file_registered": "File link registered",
    "toast.annotated": "Already in Siftark (note or tags added)",
    "toast.exists": "Already in Siftark",
    "toast.kept": "Kept fuller local version",
    "toast.already_queued": "Already in queue, waiting to sync",
    "toast.queued": "Saving to Siftark…",
    "toast.needs_content": "Link saved; post text needed",
    "toast.removed": "Item was removed in Siftark",
    "toast.blocked": "Not saved: check URL or content",
    "toast.too_long": "Content too long; shorten selection",
    "toast.empty": "No clippable content found",
    "toast.unsupported": "This page cannot be clipped",
    "toast.offline": "Saved offline; will sync when connected",
    "toast.not_ready": "Queued; please open Siftark first",
    "toast.retry": "Siftark is busy; retrying soon",
    "toast.queue_full": "Queue is full; connect Siftark first",
    "toast.upgrade_required": "Update Siftark desktop (clip kept safely)",
    "toast.protocol_error": "Sync response error; check desktop version",
    "toast.failed": "Clip failed; please retry",
    "toast.videoQueued": "Saved {kind}; parsing in background ✓",
    "toast.videoSaved": "Saved {kind} ✓",
    "toast.pageSavedWithImages": "Saved article & {saved} images ✓",
    "toast.pageSavedWithImagesFailed": "Saved article & {saved} images ({failed} failed) ✓",
    "toast.pageSaved": "Saved article ✓",
    "action.defaultTitle": "Save to Siftark",
    "action.pending": "Siftark · {count} pending",
    "action.pendingUpgrade": "Siftark · {count} pending (desktop update required)",
    "action.pendingProtocolError": "Siftark · {count} pending (needs check)",
    "action.pendingOffline": "Siftark · {count} queued offline; will sync automatically",
    "action.pendingNotReady": "Siftark · {count} pending (open Siftark first)",
    "action.attention": "Siftark · Action needed: {reason}",
    "action.attentionFallback": "Open the clipper popup to inspect",
    "action.videoQueued": "Siftark · Saved {kind} (parsing in background)",
    "action.videoSaved": "Siftark · Saved {kind}",
    "action.pageSavedImages": "Siftark · Saved article & {saved} images",
    "action.exists": "Siftark · Already in Siftark",
    "action.annotated": "Siftark · Note or tags added",
    "action.excerpt": "Siftark · Excerpt saved",
    "action.linked": "Siftark · Link saved",
    "action.file_registered": "Siftark · File link registered",
    "action.kept": "Siftark · Kept fuller local version",
    "action.updated": "Siftark · Updated version saved",
    "action.saved": "Siftark · Saved",
    "action.status.blocked": "Blocked URL or content",
    "action.status.needs_content": "Post text needed",
    "action.status.removed": "Removed in Siftark",
    "action.status.queue_full": "Queue is full",
    "action.status.too_long": "Content too long",
    "action.status.empty": "No clippable content",
    "action.status.unsupported": "Page not supported",
    "action.status.not_ready": "Open Siftark first",
    "action.status.retry": "Retrying automatically",
    "action.status.offline": "Siftark not connected",
    "action.status.upgrade_required": "Desktop update required",
    "action.status.protocol_error": "Unexpected desktop response",
  },
};

export function normalizeLocale(value) {
  if (typeof value === "string" && /^en(?:[-_]|$)/i.test(value.trim())) {
    return "en-US";
  }
  return DEFAULT_LOCALE;
}

export async function getLocale() {
  try {
    const res = await chrome?.storage?.local?.get?.([LOCALE_STORAGE_KEY]);
    return normalizeLocale(res?.[LOCALE_STORAGE_KEY]);
  } catch {
    return DEFAULT_LOCALE;
  }
}

export async function setLocale(locale) {
  const normalized = normalizeLocale(locale);
  try {
    await chrome?.storage?.local?.set?.({[LOCALE_STORAGE_KEY]: normalized});
  } catch {
    /* Storage unavailable in isolated unit tests. */
  }
  return normalized;
}

export function t(locale, key, params = null) {
  const loc = normalizeLocale(locale);
  const table = MESSAGES[loc] || MESSAGES[DEFAULT_LOCALE];
  const raw = Object.prototype.hasOwnProperty.call(table, key)
    ? table[key]
    : (Object.prototype.hasOwnProperty.call(MESSAGES[DEFAULT_LOCALE], key)
      ? MESSAGES[DEFAULT_LOCALE][key]
      : key);
  if (!params || typeof params !== "object") return raw;
  return raw.replace(/\{([A-Za-z0-9_]+)\}/g, (_match, name) => (
    Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : ""
  ));
}

export function pick(locale, zh, en) {
  return normalizeLocale(locale) === "en-US" ? (en ?? zh ?? "") : (zh ?? en ?? "");
}

export function applyI18nToDom(doc, locale) {
  if (!doc) return normalizeLocale(locale);
  const loc = normalizeLocale(locale);
  if (doc.documentElement) {
    doc.documentElement.lang = loc;
  }
  const titleEl = doc.querySelector?.("title[data-i18n]");
  if (titleEl) {
    const key = titleEl.getAttribute("data-i18n");
    if (key) {
      const translated = t(loc, key);
      titleEl.textContent = translated;
      if ("title" in doc) doc.title = translated;
    }
  }
  for (const el of doc.querySelectorAll?.("[data-i18n]") || []) {
    if (el === titleEl) continue;
    const key = el.getAttribute("data-i18n");
    if (key) el.textContent = t(loc, key);
  }
  for (const el of doc.querySelectorAll?.("[data-i18n-placeholder]") || []) {
    const key = el.getAttribute("data-i18n-placeholder");
    if (key) {
      const translated = t(loc, key);
      el.setAttribute?.("placeholder", translated);
      if ("placeholder" in el) el.placeholder = translated;
    }
  }
  for (const el of doc.querySelectorAll?.("[data-i18n-aria-label]") || []) {
    const key = el.getAttribute("data-i18n-aria-label");
    if (key) el.setAttribute?.("aria-label", t(loc, key));
  }
  for (const el of doc.querySelectorAll?.("[data-i18n-title]") || []) {
    const key = el.getAttribute("data-i18n-title");
    if (key) {
      const translated = t(loc, key);
      el.setAttribute?.("title", translated);
      if ("title" in el) el.title = translated;
    }
  }
  return loc;
}
