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
  const EXTERNAL_URL_RE = /url\(\s*['"]?\s*(?!#)[^)]+\)/i;

  function parseEdge(raw) {
    if (typeof raw !== "string" && typeof raw !== "number") return null;
    const m = /^\s*(\d+(?:\.\d+)?)/.exec(String(raw));
    if (!m) return null;
    const v = Number(m[1]);
    return Number.isFinite(v) && v > 0 ? v : null;
  }

  function chartSize(node) {
    const tag = (node.tagName || "").toLowerCase();
    if (typeof node.getBoundingClientRect === "function") {
      const rect = node.getBoundingClientRect();
      if (rect && rect.width >= MIN_CHART_EDGE && rect.height >= MIN_CHART_EDGE) {
        return {width: Math.round(rect.width), height: Math.round(rect.height)};
      }
    }
    const w = parseEdge(node.getAttribute?.("width") ?? node.width);
    const h = parseEdge(node.getAttribute?.("height") ?? node.height);
    if (w && h && w >= MIN_CHART_EDGE && h >= MIN_CHART_EDGE) {
      return {width: Math.round(w), height: Math.round(h)};
    }
    if (tag === "svg") {
      const vb = node.getAttribute?.("viewBox") || node.getAttribute?.("viewbox");
      if (vb) {
        const parts = vb.trim().split(/[\s,]+/).map(Number);
        if (parts.length === 4 && parts[2] >= MIN_CHART_EDGE && parts[3] >= MIN_CHART_EDGE) {
          return {width: Math.round(parts[2]), height: Math.round(parts[3])};
        }
      }
    }
    return null;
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

  function sanitizeSvgElement(root, width, height) {
    const stack = [root];
    while (stack.length) {
      const el = stack.pop();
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
        } else if (name === "style" && EXTERNAL_URL_RE.test(val)) {
          el.setAttribute(attr.name, val.replace(EXTERNAL_URL_RE, "none"));
        } else if (EXTERNAL_URL_RE.test(val)) {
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

  async function rasterizeChart(node, maxEdge = MAX_CHART_EDGE) {
    const size = chartSize(node);
    if (!size) return {ok: false, reason: "too_small"};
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
      const clone = node.cloneNode(true);
      sanitizeSvgElement(clone, size.width, size.height);
      const markup = new XMLSerializer().serializeToString(clone);
      if (!markup || markup.length > 512 * 1024) {
        return {ok: false, reason: "svg_too_large"};
      }
      const blob = new Blob([markup], {type: "image/svg+xml;charset=utf-8"});
      const url = URL.createObjectURL(blob);
      try {
        const img = new Image();
        img.decoding = "sync";
        await new Promise((resolve, reject) => {
          const timer = setTimeout(() => reject(new Error("timeout")), 3000);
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
      } catch {
        return {ok: false, reason: "svg_render_failed"};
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
    MIN_CHART_EDGE,
    chartSize,
    boundedSize,
    sanitizeSvgElement,
    sanitizeSvgMarkup,
    estimatedRawBytes,
    rasterizeChart,
    fitChartPayloads,
  };
})();
