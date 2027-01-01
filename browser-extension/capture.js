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
    if (text) {
      const posts = globalThis.JianPosts;
      const host = (location.hostname || "").toLowerCase().replace(/\.$/, "");
      const isX = posts?.isXHost
        ? posts.isXHost(host)
        : ["x.com", "www.x.com", "mobile.x.com", "pro.x.com",
           "twitter.com", "www.twitter.com", "mobile.twitter.com"].includes(host);
      if (isX) {
        // Never pin different tweets to the same timeline URL or a neighboring post.
        const element = node => node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
        const first = element(selection.anchorNode)?.closest('[data-testid="tweetText"]');
        const last = element(selection.focusNode)?.closest('[data-testid="tweetText"]');
        const card = posts && first?.closest(posts.article);
        const source = card && first === last && posts.ownsText(card, first) && posts.urlOf(card);
        if (!source) return {...base, selection: 0, error: "unsupported"};
        if (mode === "inspect") return {...base, selection: [...text].length};
        return {url, source, text};
      }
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

  function childNodesOf(node) {
    if (!node) return [];
    if (node.shadowRoot?.childNodes) return node.shadowRoot.childNodes;
    if ((node.tagName || "").toLowerCase() === "slot" && typeof node.assignedNodes === "function") {
      const assigned = node.assignedNodes({flatten: true});
      if (assigned && assigned.length) return assigned;
    }
    return node.childNodes || [];
  }

  function parentOf(node) {
    if (!node) return null;
    return node.parentNode || node.host || null;
  }

  function visible(node) {
    if (!node || node.closest?.(ignored)) return false;
    let cur = node;
    while (cur) {
      if (cur.nodeType === 1 && !isVisibleEl(cur)) return false;
      cur = parentOf(cur);
    }
    return true;
  }

  function safeMarkdownHref(rawHref) {
    const val = (rawHref || "").trim();
    if (!val || /^(?:javascript|data|vbscript|file):/i.test(val)) return "";
    try {
      const parsed = new URL(val, url);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "";
      if (parsed.username || parsed.password) return "";
      return parsed.href.replace(/\(/g, "%28").replace(/\)/g, "%29").replace(/\s/g, "%20");
    } catch {
      return "";
    }
  }

  function nearestAncestorTag(node, tagName, stopAt) {
    let cur = parentOf(node);
    while (cur && cur !== stopAt) {
      if (cur.nodeType === 1 && (cur.tagName || "").toLowerCase() === tagName) return cur;
      cur = parentOf(cur);
    }
    return cur === stopAt ? stopAt : null;
  }

  function hasDescendantTag(node, tagSet) {
    const stack = [...childNodesOf(node)];
    while (stack.length) {
      const cur = stack.pop();
      if (!cur || cur.nodeType !== 1) continue;
      if (tagSet.has((cur.tagName || "").toLowerCase())) return true;
      for (const ch of childNodesOf(cur)) stack.push(ch);
    }
    return false;
  }

  function detectCodeLanguage(preNode) {
    const re = /(?:^|\s)(?:language|lang)-([A-Za-z0-9_+#-]{1,24})(?:\s|$)/i;
    const candidates = [preNode];
    for (const ch of childNodesOf(preNode)) {
      if (ch.nodeType === 1 && (ch.tagName || "").toLowerCase() === "code") {
        candidates.push(ch);
        break;
      }
    }
    for (const el of candidates) {
      const attrLang = (el.getAttribute?.("data-language") || el.getAttribute?.("data-lang") || "").trim();
      if (/^[A-Za-z0-9_+#-]{1,24}$/.test(attrLang)) return attrLang.toLowerCase();
      const cls = el.getAttribute?.("class") || "";
      const m = re.exec(cls);
      if (m) return m[1].toLowerCase();
    }
    return "";
  }

  function visibleText(root, {preserveNewlines = false, preserveLinks = false, skipTags = null} = {}) {
    function walkToStr(node) {
      let out = "";
      function walk(cur) {
        if (!cur) return;
        if (cur.nodeType === 3) {
          out += cur.nodeValue || "";
          return;
        }
        if (cur.nodeType !== 1) return;
        const tag = (cur.tagName || "").toLowerCase();
        if (skipTags && skipTags.has(tag)) return;
        if (tag === "br") {
          out += "\n";
          return;
        }
        if (!isVisibleEl(cur)) return;
        if (preserveLinks && tag === "a") {
          const href = safeMarkdownHref(cur.getAttribute?.("href") || "");
          const inner = walkToStr(cur);
          if (href && inner.trim() && inner.trim() !== href) {
            const lead = inner.match(/^\s*/)[0];
            const trail = inner.match(/\s*$/)[0];
            const label = inner.trim();
            out += `${lead}[${label}](${href})${trail}`;
          } else {
            out += inner;
          }
          return;
        }
        for (const child of childNodesOf(cur)) walk(child);
      }
      if (isVisibleEl(node)) {
        for (const child of childNodesOf(node)) walk(child);
      }
      return out;
    }
    const raw = walkToStr(root);
    if (preserveNewlines) return raw.replace(/\r\n?/g, "\n").replace(/^\n+|\s+$/g, "");
    return raw.replace(/[ \t\f\v]+/g, " ").replace(/\s*\n\s*/g, "\n").trim();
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
  const chartDeadline = Date.now() + 6000;
  const raster = globalThis.JianRaster;
  const blockTags = new Set([
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
    "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
    "section", "table", "tr", "ul",
  ]);
  const richInlineDescTags = new Set(["img", "canvas", "svg", "pre", "table", "ol", "ul"]);
  const mediaDescTags = new Set(["img", "canvas", "svg"]);

  function pushText(type, text, extra = {}) {
    const clean = type === "code"
      ? (text || "").replace(/\r\n?/g, "\n").replace(/^\n+|\s+$/g, "")
      : (text || "").replace(/\s+\n/g, "\n").trim();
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

  function parseSrcset(raw) {
    if (typeof raw !== "string" || !raw.trim()) return [];
    const results = [];
    let i = 0;
    const s = raw.trim();
    while (i < s.length) {
      while (i < s.length && (s[i] === "," || /\s/.test(s[i]))) i++;
      if (i >= s.length) break;
      const urlStart = i;
      while (i < s.length && !/\s/.test(s[i])) i++;
      let candidate = s.slice(urlStart, i);
      let score = 1;
      const wsStart = i;
      while (i < s.length && /\s/.test(s[i])) i++;
      if (i >= s.length || s[i] === ",") {
        if (candidate.endsWith(",")) candidate = candidate.slice(0, -1);
        if (i < s.length && s[i] === ",") i++;
      } else {
        const descStart = i;
        while (i < s.length && s[i] !== ",") i++;
        const desc = s.slice(descStart, i).trim();
        const dm = /^(\d+(?:\.\d+)?)([wx])$/i.exec(desc);
        if (dm) score = Number(dm[1]) * (dm[2].toLowerCase() === "w" ? 1 : 1000);
        else i = wsStart;
        if (i < s.length && s[i] === ",") i++;
      }
      if (candidate) results.push({url: candidate, score});
    }
    results.sort((a, b) => b.score - a.score);
    return results.map(r => r.url);
  }

  function toHttpUrl(raw) {
    const val = (raw || "").trim();
    if (!val || /^javascript:|^data:image\/svg\+xml/i.test(val)) return "";
    try {
      const abs = new URL(val, url).href;
      return (abs.startsWith("http://") || abs.startsWith("https://")) ? abs : "";
    } catch { return ""; }
  }

  function pickImgUrl(img) {
    const direct = [
      img.getAttribute("data-src"),
      img.getAttribute("data-original"),
      img.getAttribute("data-actualsrc"),
      img.getAttribute("data-lazy-src"),
      img.currentSrc,
      img.getAttribute("src"),
    ];
    for (const raw of direct) {
      const abs = toHttpUrl(raw);
      if (abs) return abs;
    }
    for (const attr of ["data-srcset", "srcset"]) {
      for (const cand of parseSrcset(img.getAttribute?.(attr))) {
        const abs = toHttpUrl(cand);
        if (abs) return abs;
      }
    }
    const parent = parentOf(img);
    if (parent && (parent.tagName || "").toLowerCase() === "picture") {
      const sources = [...childNodesOf(parent)]
        .filter(el => el.nodeType === 1 && (el.tagName || "").toLowerCase() === "source");
      const preferred = sources.sort((a, b) => {
        const rank = el => {
          const t = (el.getAttribute?.("type") || "").toLowerCase();
          if (!t || t === "image/png" || t === "image/jpeg" || t === "image/webp") return 0;
          return 1;
        };
        return rank(a) - rank(b);
      });
      for (const source of preferred) {
        for (const attr of ["data-srcset", "srcset"]) {
          for (const cand of parseSrcset(source.getAttribute?.(attr))) {
            const abs = toHttpUrl(cand);
            if (abs) return abs;
          }
        }
      }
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

  async function visitInline(node, state, flushType = "paragraph", flushExtra = {}) {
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
        pushText(flushType, state.buf, flushExtra);
        state.buf = "";
      }
      await visit(node);
      return;
    }
    if (tag === "a") {
      const href = safeMarkdownHref(node.getAttribute?.("href") || "");
      if (href && !hasDescendantTag(node, richInlineDescTags)) {
        const text = visibleText(node, {preserveLinks: false});
        if (text && text !== href) {
          state.buf += `[${text}](${href})`;
        } else {
          state.buf += text;
        }
        return;
      }
      for (const child of childNodesOf(node)) {
        await visitInline(child, state, flushType, flushExtra);
      }
      return;
    }
    if (isBlockEl(node)) {
      if (state.buf.trim()) {
        pushText(flushType, state.buf, flushExtra);
        state.buf = "";
      }
      if (flushType === "quote" && tag === "p") {
        for (const child of childNodesOf(node)) {
          await visitInline(child, state, "quote");
        }
        if (state.buf.trim()) {
          pushText("quote", state.buf);
          state.buf = "";
        }
        return;
      }
      await visit(node);
      return;
    }
    for (const child of childNodesOf(node)) {
      await visitInline(child, state, flushType, flushExtra);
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
      const remainingMs = chartDeadline - Date.now();
      if (remainingMs <= 0) {
        unavailable.push({ordinal: ref, reason: "timeout"});
        truncated = true;
        return;
      }
      const res = await raster.rasterizeChart(node, undefined, {timeoutMs: Math.min(2500, remainingMs)});
      if (res.ok) {
        pendingCharts.push({ordinal: ref, alt, png_b64: res.b64, bytes: res.bytes});
      } else {
        unavailable.push({ordinal: ref, reason: res.reason || "render_failed"});
        if (res.reason === "timeout") truncated = true;
      }
      return;
    }

    if (/^h[1-6]$/.test(tag)) {
      const level = Number(tag[1]);
      if (hasDescendantTag(node, mediaDescTags)) {
        const state = {buf: ""};
        for (const child of childNodesOf(node)) {
          await visitInline(child, state, "heading", {level});
        }
        if (state.buf.trim()) pushText("heading", state.buf, {level});
      } else {
        pushText("heading", visibleText(node, {preserveLinks: true}), {level});
      }
      return;
    }
    if (tag === "pre") {
      const language = detectCodeLanguage(node);
      pushText("code", visibleText(node, {preserveNewlines: true}), language ? {language} : {});
      return;
    }
    if (tag === "ol") {
      const startAttr = parseInt(node.getAttribute?.("start") || "1", 10);
      let index = Number.isFinite(startAttr) ? startAttr : 1;
      for (const child of childNodesOf(node)) {
        if (!child || child.nodeType !== 1) continue;
        const cTag = (child.tagName || "").toLowerCase();
        if (cTag === "li") {
          if (!isVisibleEl(child)) continue;
          const valAttr = parseInt(child.getAttribute?.("value") || "", 10);
          if (Number.isFinite(valAttr)) index = valAttr;
          const num = index++;
          if (hasDescendantTag(child, richInlineDescTags)) {
            const state = {buf: `${num}. `};
            for (const sub of childNodesOf(child)) {
              await visitInline(sub, state, "paragraph");
            }
            if (state.buf.trim() && state.buf.trim() !== `${num}.`) {
              pushText("paragraph", state.buf);
            }
          } else {
            const itemText = visibleText(child, {preserveLinks: true});
            if (itemText) pushText("paragraph", `${num}. ${itemText}`);
          }
        } else {
          await visit(child);
        }
      }
      return;
    }
    if (tag === "blockquote" || tag === "li") {
      const blockType = tag === "li" ? "list_item" : "quote";
      if (hasDescendantTag(node, richInlineDescTags)) {
        const state = {buf: ""};
        for (const child of childNodesOf(node)) {
          await visitInline(child, state, blockType);
        }
        if (state.buf.trim()) pushText(blockType, state.buf);
      } else {
        pushText(blockType, visibleText(node, {preserveLinks: true}));
      }
      return;
    }
    if (tag === "table") {
      const skipTable = new Set(["table"]);
      for (const tr of node.querySelectorAll("tr")) {
        if (nearestAncestorTag(tr, "table", node) !== node) continue;
        if (!visible(tr)) continue;
        const cells = Array.from(tr.querySelectorAll("th,td"))
          .filter(cell => nearestAncestorTag(cell, "tr", tr) === tr && visible(cell))
          .map(cell => visibleText(cell, {preserveLinks: true, skipTags: skipTable})
            .replace(/\s+/g, " ").trim().replace(/\|/g, "\\|"));
        if (cells.length) {
          pushText("table_row", "| " + cells.join(" | ") + " |");
        }
        for (const nestedTable of tr.querySelectorAll?.("table") || []) {
          if (nearestAncestorTag(nestedTable, "tr", tr) === tr && visible(nestedTable)) {
            await visit(nestedTable);
          }
        }
        for (const mediaNode of tr.querySelectorAll?.("img,canvas,svg") || []) {
          if (nearestAncestorTag(mediaNode, "tr", tr) === tr &&
              !nearestAncestorTag(mediaNode, "table", tr) &&
              visible(mediaNode)) {
            await visit(mediaNode);
          }
        }
      }
      return;
    }

    const state = {buf: ""};
    for (const child of childNodesOf(node)) {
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
