// Bounded, read-only SVG/canvas rasterizer for explicit v3 page clips.
// Shared between chrome.scripting.executeScript (isolated world) and Node tests.
globalThis.JianRaster = (() => {
  const MAX_CHARTS = 6;
  const MAX_CHART_EDGE = 1600;
  const MAX_CHART_PIXELS = 4_000_000;
  const MAX_RAW_PNG_TOTAL = 288 * 1024;
  const MIN_CHART_EDGE = 64;
  const FORBIDDEN_SVG_TAGS = new Set([
    "script", "foreignobject", "iframe", "object", "embed",
    "animate", "animatetransform", "animatemotion", "set", "audio", "video",
  ]);
  const MAX_SVG_ELEMENTS = 5000;
  const MAX_SVG_STYLE_ELEMENTS = 1500;
  const MAX_SVG_BYTES = 512 * 1024;
  const SVG_SHAPE_TAGS = new Set([
    "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
  ]);
  const SVG_TEXT_TAGS = new Set(["text", "tspan"]);
  const EXTERNAL_URL_RE = /url\(\s*['"]?\s*(?!#)[^)]*\)/gi;
  const CSS_COMMENT_RE = /\/\*[\s\S]*?\*\//g;
  const CSS_IMPORT_RE = /@import\b[^;]*(?:;|$)/gi;
  const CSS_EXPRESSION_RE = /expression\s*\([^)]*\)/gi;
  const CSS_BEHAVIOR_RE = /behavior\s*:[^;]*(?:;|$)/gi;

  function sanitizeCssText(raw) {
    if (typeof raw !== "string" || !raw) return "";
    return raw
      .replace(CSS_COMMENT_RE, "")
      .replace(CSS_IMPORT_RE, "")
      .replace(CSS_EXPRESSION_RE, "none")
      .replace(CSS_BEHAVIOR_RE, "")
      .replace(EXTERNAL_URL_RE, "none");
  }

  function resolveRootFontPx(node) {
    if (node && typeof getComputedStyle === "function") {
      try {
        const fs = getComputedStyle(node)?.fontSize;
        const m = /^\s*(\d+(?:\.\d+)?)\s*px\s*$/i.exec(String(fs || ""));
        if (m) {
          const v = Number(m[1]);
          if (Number.isFinite(v) && v > 0) return v;
        }
      } catch { /* ignore style lookup failure */ }
    }
    return 16;
  }

  function parseEdge(raw, rootFontPx = 16) {
    if (typeof raw === "number") {
      return Number.isFinite(raw) && raw > 0 ? raw : null;
    }
    if (typeof raw !== "string") return null;
    const m = /^\s*(\d+(?:\.\d+)?)\s*(px|pt|em|rem|%)?\s*$/i.exec(raw);
    if (!m) return null;
    const v = Number(m[1]);
    if (!Number.isFinite(v) || v <= 0) return null;
    const unit = (m[2] || "").toLowerCase();
    if (unit === "%") return null;
    if (unit === "em" || unit === "rem") return v * rootFontPx;
    if (unit === "pt") return v * (96 / 72);
    return v;
  }

  function chartSize(node) {
    const tag = (node.tagName || "").toLowerCase();
    if (typeof node.getBoundingClientRect === "function") {
      const rect = node.getBoundingClientRect();
      if (rect && rect.width >= MIN_CHART_EDGE && rect.height >= MIN_CHART_EDGE) {
        return {width: Math.round(rect.width), height: Math.round(rect.height)};
      }
    }
    const fontPx = resolveRootFontPx(node);
    const w = parseEdge(node.getAttribute?.("width") ?? node.width, fontPx);
    const h = parseEdge(node.getAttribute?.("height") ?? node.height, fontPx);
    if (w && h && w >= MIN_CHART_EDGE && h >= MIN_CHART_EDGE) {
      return {width: Math.round(w), height: Math.round(h)};
    }
    if (tag === "svg") {
      const vb = node.getAttribute?.("viewBox") || node.getAttribute?.("viewbox");
      if (vb) {
        const parts = vb.trim().split(/[\s,]+/).map(Number);
        if (parts.length === 4 && Number.isFinite(parts[2]) && Number.isFinite(parts[3]) &&
            parts[2] >= MIN_CHART_EDGE && parts[3] >= MIN_CHART_EDGE) {
          return {width: Math.round(parts[2]), height: Math.round(parts[3])};
        }
      }
    }
    return null;
  }

  function exceedsSvgLimits(root) {
    if (typeof root.outerHTML === "string" && root.outerHTML.length > MAX_SVG_BYTES) {
      return true;
    }
    let count = 0;
    const stack = [root];
    while (stack.length) {
      const el = stack.pop();
      count++;
      if (count > MAX_SVG_ELEMENTS) return true;
      const children = el.children || [];
      for (let i = 0; i < children.length; i++) stack.push(children[i]);
    }
    return false;
  }

  function boundedSize(width, height, maxEdge = MAX_CHART_EDGE) {
    const w = Math.max(1, Math.round(width));
    const h = Math.max(1, Math.round(height));
    let scale = 1;
    if (w > maxEdge || h > maxEdge) {
      scale = Math.min(scale, maxEdge / Math.max(w, h));
    }
    if (w * scale * h * scale > MAX_CHART_PIXELS) {
      scale = Math.min(scale, Math.sqrt(MAX_CHART_PIXELS / (w * h)));
    }
    return {
      width: Math.max(1, Math.round(w * scale)),
      height: Math.max(1, Math.round(h * scale)),
    };
  }

  function sanitizeSvgMarkup(svgMarkup, width, height) {
    if (typeof svgMarkup !== "string" || !svgMarkup.trim()) return "";
    if (typeof DOMParser !== "undefined" && typeof XMLSerializer !== "undefined") {
      const doc = new DOMParser().parseFromString(svgMarkup, "image/svg+xml");
      const root = doc.documentElement;
      if (!root || root.tagName.toLowerCase() !== "svg" || doc.querySelector("parsererror")) {
        return "";
      }
      sanitizeSvgElement(root, width, height);
      return new XMLSerializer().serializeToString(root);
    }
    return "";
  }

  function chartAlt(node) {
    if (!node) return "";
    const tag = (node.tagName || "").toLowerCase();
    const aria = (node.getAttribute?.("aria-label") || "").trim();
    if (aria) return aria.slice(0, 200);
    if (tag === "svg") {
      let titleEl = null;
      const children = Array.from(node.children || node.childNodes || []);
      for (const ch of children) {
        if (ch && ch.nodeType === 1 && (ch.tagName || "").toLowerCase() === "title") {
          titleEl = ch;
          break;
        }
      }
      if (!titleEl && typeof node.querySelector === "function") {
        titleEl = node.querySelector("title");
      }
      const titleText = (titleEl?.textContent || "").replace(/\s+/g, " ").trim();
      if (titleText) return titleText.slice(0, 200);
    }
    return tag === "canvas" ? "图表" : "矢量图";
  }

  function inlineSvgComputedStyles(sourceRoot, cloneRoot) {
    if (!sourceRoot || !cloneRoot || typeof getComputedStyle !== "function") return;
    let visited = 0;
    let styled = 0;
    const stack = [{src: sourceRoot, dst: cloneRoot, parentColor: "", parentFont: ""}];
    while (stack.length && visited < MAX_SVG_ELEMENTS && styled < MAX_SVG_STYLE_ELEMENTS) {
      const {src, dst, parentColor, parentFont} = stack.pop();
      visited++;
      const tag = (src.tagName || "").toLowerCase();
      let css = null;
      try { css = getComputedStyle(src); } catch { css = null; }
      const color = css?.color ? sanitizeCssText(String(css.color)).trim() : "";
      const fontFamily = css?.fontFamily ? sanitizeCssText(String(css.fontFamily)).trim() : "";
      const fontSize = css?.fontSize ? sanitizeCssText(String(css.fontSize)).trim() : "";
      const fontWeight = css?.fontWeight ? sanitizeCssText(String(css.fontWeight)).trim() : "";
      const fontSig = `${fontFamily}|${fontSize}|${fontWeight}`;

      if (css) {
        const existingStyle = (dst.getAttribute?.("style") || "").trim();
        const existingKeys = new Set(
          existingStyle
            .split(";")
            .map(part => part.split(":")[0]?.trim().toLowerCase())
            .filter(Boolean)
        );
        const decls = [];
        const pushDecl = (prop, rawVal) => {
          if (existingKeys.has(prop)) return;
          const val = sanitizeCssText(String(rawVal || "")).trim();
          if (!val || /url\(/i.test(val)) return;
          decls.push(`${prop}:${val}`);
        };
        if (src === sourceRoot) {
          if (color) pushDecl("color", color);
          if (fontFamily) pushDecl("font-family", fontFamily);
          if (fontSize) pushDecl("font-size", fontSize);
        } else {
          if (color && color !== parentColor) pushDecl("color", color);
          if (SVG_SHAPE_TAGS.has(tag)) {
            if (css.fill) pushDecl("fill", css.fill);
            if (css.stroke) pushDecl("stroke", css.stroke);
            if (css.stroke && css.stroke !== "none" && css.strokeWidth) {
              pushDecl("stroke-width", css.strokeWidth);
            }
          } else if (SVG_TEXT_TAGS.has(tag)) {
            if (css.fill) pushDecl("fill", css.fill);
            if (css.stroke && css.stroke !== "none") pushDecl("stroke", css.stroke);
            if (fontSig !== parentFont) {
              if (fontFamily) pushDecl("font-family", fontFamily);
              if (fontSize) pushDecl("font-size", fontSize);
              if (fontWeight && fontWeight !== "400" && fontWeight !== "normal") {
                pushDecl("font-weight", fontWeight);
              }
            }
            if (css.textAnchor && css.textAnchor !== "start") {
              pushDecl("text-anchor", css.textAnchor);
            }
          }
          if (css.opacity && css.opacity !== "1") pushDecl("opacity", css.opacity);
          if (css.fillOpacity && css.fillOpacity !== "1") pushDecl("fill-opacity", css.fillOpacity);
          if (css.strokeOpacity && css.strokeOpacity !== "1") pushDecl("stroke-opacity", css.strokeOpacity);
        }
        if (decls.length) {
          styled++;
          const merged = existingStyle
            ? `${decls.join(";")};${existingStyle}`
            : decls.join(";");
          dst.setAttribute?.("style", merged);
        }
      }
      const srcChildren = src.children || [];
      const dstChildren = dst.children || [];
      const len = Math.min(srcChildren.length, dstChildren.length);
      for (let i = len - 1; i >= 0; i--) {
        stack.push({
          src: srcChildren[i],
          dst: dstChildren[i],
          parentColor: color || parentColor,
          parentFont: fontSig !== "||" ? fontSig : parentFont,
        });
      }
    }
  }

  function isBlankCanvas(ctx, width, height) {
    if (!ctx || typeof ctx.getImageData !== "function" || !(width > 0 && height > 0)) {
      return false;
    }
    const imgData = ctx.getImageData(0, 0, width, height);
    const data = imgData?.data;
    if (!data || data.length < 4) return false;
    const r0 = data[0];
    const g0 = data[1];
    const b0 = data[2];
    const a0 = data[3];
    for (let i = 4; i < data.length; i += 4) {
      if (data[i] !== r0 || data[i + 1] !== g0 || data[i + 2] !== b0 || data[i + 3] !== a0) {
        return false;
      }
    }
    return true;
  }

  function sanitizeSvgElement(root, width, height) {
    const stack = [root];
    while (stack.length) {
      const el = stack.pop();
      if ((el.tagName || "").toLowerCase() === "style") {
        el.textContent = sanitizeCssText(el.textContent || "");
      }
      const children = Array.from(el.children || []);
      for (const child of children) {
        const tag = (child.tagName || "").toLowerCase();
        if (FORBIDDEN_SVG_TAGS.has(tag)) {
          child.remove();
          continue;
        }
        stack.push(child);
      }
      for (const attr of Array.from(el.attributes || [])) {
        const name = attr.name.toLowerCase();
        const val = attr.value || "";
        if (name.startsWith("on")) {
          el.removeAttribute(attr.name);
        } else if ((name === "href" || name === "xlink:href" || name === "src") &&
            val.trim() && !val.trim().startsWith("#")) {
          el.removeAttribute(attr.name);
        } else if (name === "style") {
          const cleaned = sanitizeCssText(val);
          if (cleaned !== val) el.setAttribute(attr.name, cleaned);
        } else if (/url\(\s*['"]?\s*(?!#)[^)]*\)/i.test(val)) {
          el.removeAttribute(attr.name);
        }
      }
    }
    root.setAttribute("xmlns", "http://www.w3.org/2000/svg");
    if (width && height) {
      root.setAttribute("width", String(width));
      root.setAttribute("height", String(height));
    }
  }

  function dataUrlToB64(dataUrl) {
    const prefix = "data:image/png;base64,";
    if (typeof dataUrl !== "string" || !dataUrl.startsWith(prefix)) return null;
    return dataUrl.slice(prefix.length);
  }

  function estimatedRawBytes(b64) {
    if (!b64) return 0;
    const pad = b64.endsWith("==") ? 2 : (b64.endsWith("=") ? 1 : 0);
    return Math.max(0, Math.floor((b64.length * 3) / 4) - pad);
  }

  async function renderToPng(drawFn, width, height, maxEdge = MAX_CHART_EDGE) {
    for (const edge of [Math.min(maxEdge, MAX_CHART_EDGE), 960, 640]) {
      const target = boundedSize(width, height, edge);
      const out = document.createElement("canvas");
      out.width = target.width;
      out.height = target.height;
      const ctx = out.getContext("2d");
      if (!ctx) return {ok: false, reason: "canvas_unavailable"};
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, target.width, target.height);
      try {
        drawFn(ctx, target.width, target.height);
        if (isBlankCanvas(ctx, target.width, target.height)) {
          return {ok: false, reason: "blank_canvas"};
        }
        const b64 = dataUrlToB64(out.toDataURL("image/png"));
        if (!b64) return {ok: false, reason: "encode_failed"};
        const bytes = estimatedRawBytes(b64);
        if (bytes <= 120 * 1024 || edge === 640) {
          return {ok: true, b64, bytes, width: target.width, height: target.height};
        }
      } catch (err) {
        if (err && err.name === "SecurityError") return {ok: false, reason: "tainted_canvas"};
        return {ok: false, reason: "render_failed"};
      }
    }
    return {ok: false, reason: "render_failed"};
  }

  async function rasterizeChart(node, maxEdge = MAX_CHART_EDGE, opts = {}) {
    const size = chartSize(node);
    if (!size) return {ok: false, reason: "too_small"};
    const timeoutMs = Number.isFinite(opts?.timeoutMs) ? Math.min(3000, Math.round(opts.timeoutMs)) : 3000;
    if (timeoutMs <= 0) return {ok: false, reason: "timeout"};
    const tag = (node.tagName || "").toLowerCase();
    if (tag === "canvas") {
      return renderToPng(
        (ctx, w, h) => ctx.drawImage(node, 0, 0, w, h),
        node.width || size.width,
        node.height || size.height,
        maxEdge
      );
    }
    if (tag === "svg") {
      if (exceedsSvgLimits(node)) {
        return {ok: false, reason: "svg_too_large"};
      }
      const clone = node.cloneNode(true);
      inlineSvgComputedStyles(node, clone);
      sanitizeSvgElement(clone, size.width, size.height);
      const markup = new XMLSerializer().serializeToString(clone);
      const markupBytes = typeof TextEncoder !== "undefined"
        ? new TextEncoder().encode(markup).length
        : markup.length;
      if (!markup || markupBytes > MAX_SVG_BYTES) {
        return {ok: false, reason: "svg_too_large"};
      }
      const blob = new Blob([markup], {type: "image/svg+xml;charset=utf-8"});
      const url = URL.createObjectURL(blob);
      try {
        const img = new Image();
        img.decoding = "sync";
        await new Promise((resolve, reject) => {
          const timer = setTimeout(() => reject(new Error("timeout")), Math.max(50, timeoutMs));
          img.onload = () => { clearTimeout(timer); resolve(); };
          img.onerror = () => { clearTimeout(timer); reject(new Error("svg_error")); };
          img.src = url;
        });
        return await renderToPng(
          (ctx, w, h) => ctx.drawImage(img, 0, 0, w, h),
          size.width,
          size.height,
          maxEdge
        );
      } catch (err) {
        return {ok: false, reason: err?.message === "timeout" ? "timeout" : "svg_render_failed"};
      } finally {
        URL.revokeObjectURL(url);
      }
    }
    return {ok: false, reason: "unsupported_node"};
  }

  function fitChartPayloads(charts, budgetBytes = MAX_RAW_PNG_TOTAL) {
    const kept = [];
    const dropped = [];
    let used = 0;
    for (const item of charts) {
      if (kept.length >= MAX_CHARTS) {
        dropped.push({ordinal: item.ordinal, reason: "chart_limit"});
        continue;
      }
      const rawBytes = item.bytes ?? estimatedRawBytes(item.png_b64 || "");
      if (!item.png_b64 || rawBytes <= 0) {
        dropped.push({ordinal: item.ordinal, reason: item.reason || "render_failed"});
        continue;
      }
      if (used + rawBytes > budgetBytes) {
        dropped.push({ordinal: item.ordinal, reason: "budget_exceeded"});
        continue;
      }
      used += rawBytes;
      kept.push({...item, bytes: rawBytes});
    }
    return {kept, dropped, usedBytes: used};
  }

  return {
    MAX_CHARTS,
    MAX_CHART_EDGE,
    MAX_CHART_PIXELS,
    MAX_RAW_PNG_TOTAL,
    MAX_SVG_ELEMENTS,
    MAX_SVG_BYTES,
    MIN_CHART_EDGE,
    chartAlt,
    chartSize,
    boundedSize,
    inlineSvgComputedStyles,
    isBlankCanvas,
    sanitizeCssText,
    sanitizeSvgElement,
    sanitizeSvgMarkup,
    estimatedRawBytes,
    rasterizeChart,
    fitChartPayloads,
  };
})();
