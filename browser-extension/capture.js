// Executed only in the active top-level tab after a user gesture.
// Keep this function self-contained for chrome.scripting.executeScript.
export function readTab(mode) {
  const url = location.href;
  const title = document.title.trim().slice(0, 300);
  const base = {url, title};
  if (mode === "link") return base;
  const ignored = 'input,textarea,select,button,form,script,style,noscript,iframe,canvas,video,' +
    'audio,nav,footer,aside,dialog,template,svg,[contenteditable]:not([contenteditable=false]),' +
    '[hidden],[inert],[aria-hidden=true],[role=navigation],[role=dialog],[role=textbox]';
  const selection = window.getSelection();
  if (mode === "selection" || mode === "inspect") {
    const controls = selection?.anchorNode?.parentElement?.closest(ignored) ||
      selection?.focusNode?.parentElement?.closest(ignored) || document.activeElement?.matches(
        'input,textarea,[contenteditable=true],[role=textbox]');
    const text = !controls && selection && !selection.isCollapsed ? selection.toString().trim() : "";
    if (text && location.hostname === "x.com") {
      // Never pin different tweets to the same timeline URL or a neighboring post.
      const posts = globalThis.JianPosts;
      const element = node => node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
      const first = element(selection.anchorNode)?.closest('[data-testid="tweetText"]');
      const last = element(selection.focusNode)?.closest('[data-testid="tweetText"]');
      const card = posts && first?.closest(posts.article);
      const source = card && first === last && posts.ownsText(card, first) && posts.urlOf(card);
      if (!source) return {...base, selection: 0, error: "unsupported"};
      if (mode === "inspect") return {...base, selection: [...text].length};
      return {url, source, text};
    }
    if (mode === "inspect") return {...base, selection: [...text].length};
    return {...base, text};
  }

  // Walk rendered text nodes. Avoid form controls, navigation, deliberately
  // hidden descendants and unrendered nodes. Never copy markup or link targets.
  // Pages can include a hidden mobile copy or a short recommendation before the article.
  function bestVisible(selector) {
    let best, longest = -1;
    for (const node of document.querySelectorAll(selector)) {
      if (node.closest(ignored) ||
          !node.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
      const size = node.innerText.trim().length;
      if (size > longest) {
        best = node;
        longest = size;
      }
    }
    return best;
  }
  const container = bestVisible("article") || bestVisible('main, [role="main"]') || document.body;
  const lines = [];
  let current = "";
  let length = 0;
  function flush() {
    const line = current.trim();
    if (line) lines.push(line);
    current = "";
  }
  function visit(node) {
    if (length > 245000) return;
    if (node.nodeType === Node.TEXT_NODE) {
      const text = node.nodeValue.replace(/\s+/g, " ");
      current += text;
      length += text.length;
      return;
    }
    if (!(node instanceof HTMLElement) || node.matches(ignored)) return;
    const css = getComputedStyle(node);
    if (css.display === "none" || css.visibility !== "visible" || css.opacity === "0" ||
        css.contentVisibility === "hidden" || css.fontSize === "0px") return;
    const block = !["inline", "contents", "inline-block"].includes(css.display) ||
      node.tagName === "BR";
    if (block) flush();
    for (const child of node.childNodes) {
      if (length > 245000) break;
      visit(child);
    }
    if (block) flush();
  }
  if (container && !container.closest(ignored)) visit(container);
  flush();
  const text = lines.join("\n\n");
  if (length > 245000 || [...text].length > 120000) return {...base, error: "too_long"};
  return {...base, text};
}

// Executed only after raster.js is injected into the active top-level tab.
// Keep self-contained for chrome.scripting.executeScript.
export async function readRichPage(metaSelectors = null) {
  const url = location.href;
  const ignored = 'input,textarea,select,button,form,script,style,noscript,iframe,video,' +
    'audio,nav,footer,aside,dialog,template,[contenteditable]:not([contenteditable=false]),' +
    '[hidden],[inert],[aria-hidden=true],[role=navigation],[role=dialog],[role=textbox]';

  function isVisibleEl(node) {
    if (!node || node.nodeType !== 1) return false;
    if (node.matches?.(ignored)) return false;
    if (typeof getComputedStyle === "function") {
      const css = getComputedStyle(node);
      if (css.display === "none" || css.visibility !== "visible" || css.opacity === "0" ||
          css.contentVisibility === "hidden" || css.fontSize === "0px") {
        return false;
      }
    }
    if (typeof node.checkVisibility === "function") {
      return node.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
    }
    return true;
  }

  function visible(node) {
    if (!node || node.closest?.(ignored)) return false;
    let cur = node;
    while (cur && cur.nodeType === 1) {
      if (!isVisibleEl(cur)) return false;
      cur = cur.parentNode;
    }
    return true;
  }

  function visibleText(root, {preserveNewlines = false} = {}) {
    let out = "";
    function walk(node) {
      if (!node) return;
      if (node.nodeType === 3) {
        out += node.nodeValue || "";
        return;
      }
      if (node.nodeType !== 1) return;
      if ((node.tagName || "").toLowerCase() === "br") {
        out += "\n";
        return;
      }
      if (!isVisibleEl(node)) return;
      for (const child of node.childNodes || []) walk(child);
    }
    if (isVisibleEl(root)) {
      for (const child of root.childNodes || []) walk(child);
    }
    if (preserveNewlines) return out.replace(/\r\n?/g, "\n").trim();
    return out.replace(/[ \t\f\v]+/g, " ").replace(/\s*\n\s*/g, "\n").trim();
  }

  const sel = metaSelectors && typeof metaSelectors === "object" ? metaSelectors : null;
  function readVisibleMeta(selector) {
    if (typeof selector !== "string" || !selector) return "";
    const el = document.querySelector(selector);
    return el && visible(el) ? visibleText(el) : "";
  }
  const title = (
    (sel?.title ? readVisibleMeta(sel.title) : "") || document.title || ""
  ).trim().slice(0, 300);
  const author = (
    (sel?.author ? readVisibleMeta(sel.author) : "") ||
    document.querySelector('meta[name="author"]')?.getAttribute("content") ||
    ""
  ).trim().slice(0, 120);
  const published_at = (
    (sel?.publishedAt ? readVisibleMeta(sel.publishedAt) : "") ||
    document.querySelector('meta[property="article:published_time"]')?.getAttribute("content") ||
    ""
  ).trim().slice(0, 64);
  const base = {url, title, author, published_at};

  function bestVisible(selector) {
    let best, longest = -1;
    for (const node of document.querySelectorAll(selector)) {
      if (!visible(node)) continue;
      const size = visibleText(node).length;
      if (size > longest) {
        best = node;
        longest = size;
      }
    }
    return best;
  }

  let container = null;
  if (Array.isArray(sel?.containers)) {
    for (const cSel of sel.containers) {
      if (typeof cSel === "string" && cSel) {
        container = bestVisible(cSel);
        if (container) break;
      }
    }
  }
  container =
    container ||
    bestVisible("article") ||
    bestVisible('main, [role="main"]') ||
    document.body;

  const blocks = [];
  const media = [];
  const pendingCharts = [];
  const unavailable = [];
  let totalChars = 0;
  let remoteCount = 0;
  let nextRef = 1;
  let truncated = false;
  const raster = globalThis.JianRaster;
  const blockTags = new Set([
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
    "section", "table", "tr", "ul",
  ]);

  function pushText(type, text, extra = {}) {
    const clean = (text || "").replace(/\s+\n/g, "\n").trim();
    if (!clean) return;
    if (totalChars >= 120000 || blocks.length >= 600) {
      truncated = true;
      return;
    }
    const slice = clean.slice(0, Math.min(16000, 120000 - totalChars));
    if (slice.length < clean.length) truncated = true;
    totalChars += slice.length;
    blocks.push({type, text: slice, ...extra});
  }

  function pickImgUrl(img) {
    const candidates = [
      img.getAttribute("data-src"),
      img.getAttribute("data-original"),
      img.getAttribute("data-actualsrc"),
      img.getAttribute("data-lazy-src"),
      img.currentSrc,
      img.getAttribute("src"),
    ];
    for (const raw of candidates) {
      const val = (raw || "").trim();
      if (!val || /^javascript:|^data:image\/svg\+xml/i.test(val)) continue;
      try {
        const abs = new URL(val, url).href;
        if (abs.startsWith("http://") || abs.startsWith("https://")) return abs;
      } catch { /* skip invalid */ }
    }
    return "";
  }

  function isBlockEl(node) {
    if (!node || node.nodeType !== 1) return false;
    const tag = (node.tagName || "").toLowerCase();
    if (blockTags.has(tag)) return true;
    if (typeof getComputedStyle === "function") {
      const disp = getComputedStyle(node).display;
      if (disp && !["inline", "contents", "inline-block"].includes(disp)) return true;
    }
    return false;
  }

  async function visitInline(node, state) {
    if (blocks.length >= 600 || totalChars >= 120000) {
      truncated = true;
      return;
    }
    if (!node) return;
    if (node.nodeType === 3) {
      state.buf += node.nodeValue || "";
      return;
    }
    if (node.nodeType !== 1) return;
    const tag = (node.tagName || "").toLowerCase();
    if (tag === "br") {
      state.buf += "\n";
      return;
    }
    if (!isVisibleEl(node)) return;
    if (tag === "img" || tag === "canvas" || tag === "svg") {
      if (state.buf.trim()) {
        pushText("paragraph", state.buf);
        state.buf = "";
      }
      await visit(node);
      return;
    }
    if (isBlockEl(node)) {
      if (state.buf.trim()) {
        pushText("paragraph", state.buf);
        state.buf = "";
      }
      await visit(node);
      return;
    }
    for (const child of node.childNodes || []) {
      await visitInline(child, state);
    }
  }

  async function visit(node) {
    if (!node) return;
    if (blocks.length >= 600 || totalChars >= 120000) {
      truncated = true;
      return;
    }
    if (node.nodeType !== 1) return;
    const tag = (node.tagName || "").toLowerCase();
    if (!isVisibleEl(node)) return;

    if (tag === "img") {
      if (remoteCount >= 48 || nextRef > 64) {
        truncated = true;
        return;
      }
      const src = pickImgUrl(node);
      if (!src) return;
      const alt = (node.getAttribute("alt") || "").trim().slice(0, 200);
      const ref = nextRef++;
      remoteCount++;
      media.push({ordinal: ref, role: "remote_image", url: src, ...(alt ? {alt} : {})});
      blocks.push({type: "figure", ref, ...(alt ? {alt} : {})});
      return;
    }

    if (tag === "canvas" || tag === "svg") {
      if (!raster) return;
      const sz = raster.chartSize(node);
      if (!sz) return;
      if (nextRef > 64) {
        truncated = true;
        return;
      }
      const ref = nextRef++;
      const alt = (node.getAttribute("aria-label") || (tag === "canvas" ? "图表" : "矢量图"))
        .trim().slice(0, 200);
      blocks.push({type: "figure", ref, ...(alt ? {alt} : {})});
      const res = await raster.rasterizeChart(node);
      if (res.ok) {
        pendingCharts.push({ordinal: ref, alt, png_b64: res.b64, bytes: res.bytes});
      } else {
        unavailable.push({ordinal: ref, reason: res.reason || "render_failed"});
      }
      return;
    }

    if (/^h[1-6]$/.test(tag)) {
      const level = Number(tag[1]);
      if (node.querySelectorAll?.("img,canvas,svg")?.length) {
        const state = {buf: ""};
        for (const child of node.childNodes || []) {
          await visitInline(child, state);
        }
        if (state.buf.trim()) pushText("heading", state.buf, {level});
      } else {
        pushText("heading", visibleText(node), {level});
      }
      return;
    }
    if (tag === "pre") {
      pushText("code", visibleText(node, {preserveNewlines: true}));
      return;
    }
    if (tag === "blockquote" || tag === "li") {
      const blockType = tag === "li" ? "list_item" : "quote";
      if (node.querySelectorAll?.("img,canvas,svg")?.length) {
        const state = {buf: ""};
        for (const child of node.childNodes || []) {
          await visitInline(child, state);
        }
        if (state.buf.trim()) pushText(blockType, state.buf);
      } else {
        pushText(blockType, visibleText(node));
      }
      return;
    }
    if (tag === "table") {
      for (const tr of node.querySelectorAll("tr")) {
        if (!visible(tr)) continue;
        const cells = Array.from(tr.querySelectorAll("th,td"))
          .filter(cell => visible(cell))
          .map(cell => visibleText(cell).replace(/\s+/g, " ").trim().replace(/\|/g, "\\|"));
        if (cells.length) {
          pushText("table_row", "| " + cells.join(" | ") + " |");
        }
        for (const mediaNode of tr.querySelectorAll?.("img,canvas,svg") || []) {
          if (visible(mediaNode)) await visit(mediaNode);
        }
      }
      return;
    }

    const state = {buf: ""};
    for (const child of node.childNodes || []) {
      await visitInline(child, state);
    }
    if (state.buf.trim()) pushText("paragraph", state.buf);
  }

  if (container && !container.closest?.(ignored)) {
    await visit(container);
  }
  if (raster && pendingCharts.length) {
    const fitted = raster.fitChartPayloads(pendingCharts);
    for (const ch of fitted.kept) {
      media.push({
        ordinal: ch.ordinal,
        role: "chart",
        png_b64: ch.png_b64,
        ...(ch.alt ? {alt: ch.alt} : {}),
      });
    }
    for (const d of fitted.dropped) {
      unavailable.push({ordinal: d.ordinal, reason: d.reason});
      truncated = true;
    }
  }
  if (!blocks.some(b => b.type !== "figure") && !media.length) {
    return {...base, error: "empty"};
  }
  return {...base, blocks, media, unavailable, truncated};
}
