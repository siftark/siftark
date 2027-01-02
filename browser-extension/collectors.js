import localCollectors from "./collectors.local.js";
import {DEFAULT_LOCALE, normalizeLocale} from "./i18n.js";

export const CONTRACT_VERSION = 2;

const YOUTUBE_VIDEO_ID_RE = /^[A-Za-z0-9_-]{4,24}$/;
const YOUTUBE_WATCH_HOSTS = new Set(["youtube.com", "www.youtube.com", "m.youtube.com"]);
const VALID_CLIP_KINDS = new Set(["video_ingest", "page_rich", "link_only"]);
const UNSAFE_QUERY_KEY_RE = /^(?:.*(?:token|secret|password|passwd|auth|cookie|api[-_]?key|access[-_]?key|signature|session[-_]?id)|sig)$/i;

function extractYouTubeVideoId(input) {
  try {
    const u = new URL(input);
    if (u.protocol !== "https:" && u.protocol !== "http:") return "";
    if (u.username || u.password) return "";
    const host = u.hostname.toLowerCase().replace(/\.$/, "");
    if (host === "youtu.be") {
      const m = /^\/([A-Za-z0-9_-]{4,24})\/?$/.exec(u.pathname);
      return m && YOUTUBE_VIDEO_ID_RE.test(m[1]) ? m[1] : "";
    }
    if (!YOUTUBE_WATCH_HOSTS.has(host)) return "";
    const path = u.pathname;
    if (path === "/watch" || path === "/watch/") {
      const id = u.searchParams.get("v") || "";
      return YOUTUBE_VIDEO_ID_RE.test(id) ? id : "";
    }
    const shortOrLive = /^\/(?:shorts|live)\/([A-Za-z0-9_-]{4,24})\/?$/.exec(path);
    return shortOrLive && YOUTUBE_VIDEO_ID_RE.test(shortOrLive[1]) ? shortOrLive[1] : "";
  } catch {
    return "";
  }
}

function hasUnsafeQueryParam(urlObj) {
  for (const key of urlObj.searchParams.keys()) {
    if (UNSAFE_QUERY_KEY_RE.test(key)) return true;
  }
  return false;
}

const builtInCollectors = [
  {
    id: "youtube-video",
    hosts: ["youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"],
    clipKind: "video_ingest",
    label: "YouTube 视频",
    labelEn: "YouTube Video",
    hint: "仅保存视频链接、干净标题与封面预览，由纸燕在后台解析字幕与详情（不抓取网页评论）。",
    hintEn: "Saves only the video link, clean title, and cover preview; Siftark fetches captions and details in the background.",
    match: url => Boolean(extractYouTubeVideoId(url)),
    canonicalize(input) {
      const id = extractYouTubeVideoId(input);
      if (!id) return null;
      try {
        const u = new URL(input);
        if (hasUnsafeQueryParam(u)) return null;
      } catch {
        return null;
      }
      return `https://www.youtube.com/watch?v=${id}`;
    },
    cleanTitle(title) {
      if (typeof title !== "string") return "";
      const trimmed = title.trim();
      const cleaned = trimmed
        .replace(/^\(\d{1,3}\+?\)\s+/, "")
        .replace(/\s+-\s+YouTube$/i, "")
        .trim();
      return cleaned || trimmed;
    },
  },
];

function defaultCollectors() {
  return [...(Array.isArray(localCollectors) ? localCollectors : []), ...builtInCollectors];
}

let activeCollectors = [];
let exactHostIndex = new Map();
let suffixIndex = [];
let unindexedCollectors = [];

function rebuildCollectorIndex(list) {
  activeCollectors = list;
  exactHostIndex = new Map();
  suffixIndex = [];
  unindexedCollectors = [];
  for (let order = 0; order < list.length; order++) {
    const col = list[order];
    if (!col || typeof col !== "object") continue;
    const hasHosts = Array.isArray(col.hosts) && col.hosts.length > 0;
    const hasSuffixes = Array.isArray(col.hostSuffixes) && col.hostSuffixes.length > 0;
    if (!hasHosts && !hasSuffixes) {
      if (typeof col.match === "function") {
        unindexedCollectors.push({order, col});
      }
      continue;
    }
    if (hasHosts) {
      for (const h of col.hosts) {
        if (typeof h !== "string" || !h.trim()) continue;
        const key = h.trim().toLowerCase().replace(/\.$/, "");
        let bucket = exactHostIndex.get(key);
        if (!bucket) {
          bucket = [];
          exactHostIndex.set(key, bucket);
        }
        bucket.push({order, col});
      }
    }
    if (hasSuffixes) {
      for (const s of col.hostSuffixes) {
        if (typeof s !== "string" || !s.trim()) continue;
        const clean = s.trim().toLowerCase().replace(/^\./, "").replace(/\.$/, "");
        if (clean) suffixIndex.push({order, suffix: clean, col});
      }
    }
  }
}

rebuildCollectorIndex(defaultCollectors());

export function getCollectors() {
  return activeCollectors;
}

export function setCollectorsForTest(list) {
  rebuildCollectorIndex(Array.isArray(list) ? [...list] : defaultCollectors());
}

function normalizeHost(input) {
  try {
    return new URL(input).hostname.toLowerCase().replace(/\.$/, "");
  } catch {
    return "";
  }
}

function resolveField(field, url, locale = DEFAULT_LOCALE) {
  if (typeof field === "function") {
    try {
      return field(url, locale);
    } catch {
      return null;
    }
  }
  return field;
}

export function matchCollector(url) {
  if (typeof url !== "string" || !url) return null;
  const host = normalizeHost(url);
  const candidates = [];
  if (host) {
    const exact = exactHostIndex.get(host);
    if (exact) {
      for (const entry of exact) candidates.push(entry);
    }
    for (const entry of suffixIndex) {
      if (host === entry.suffix || host.endsWith("." + entry.suffix)) {
        candidates.push(entry);
      }
    }
  }
  for (const entry of unindexedCollectors) {
    candidates.push(entry);
  }
  if (!candidates.length) return null;
  if (candidates.length > 1) {
    candidates.sort((a, b) => a.order - b.order);
  }
  let lastOrder = -1;
  for (const {order, col} of candidates) {
    if (order === lastOrder) continue;
    lastOrder = order;
    if (typeof col.match === "function") {
      try {
        if (col.match(url)) return col;
      } catch {
        continue;
      }
      continue;
    }
    if (host) return col;
  }
  return null;
}

export function clipKindFor(url) {
  const col = matchCollector(url);
  if (!col) return null;
  const raw = resolveField(col.clipKind, url);
  if (typeof raw === "string" && VALID_CLIP_KINDS.has(raw)) return raw;
  if (col.scriptFile) return "page_rich";
  return null;
}

export function collectorLabelFor(url, locale = DEFAULT_LOCALE) {
  const col = matchCollector(url);
  if (!col) return "";
  const loc = normalizeLocale(locale);
  if (loc === "en-US") {
    const enField = col.labelEn ?? col.modeLabelEn;
    if (enField !== undefined && enField !== null) {
      const enVal = resolveField(enField, url, loc);
      if (typeof enVal === "string" && enVal.trim()) return enVal.trim();
    }
  }
  const raw = resolveField(col.label ?? col.modeLabel, url, loc);
  return typeof raw === "string" ? raw.trim() : "";
}

export function collectorHintFor(url, locale = DEFAULT_LOCALE) {
  const col = matchCollector(url);
  if (!col) return "";
  const loc = normalizeLocale(locale);
  if (loc === "en-US") {
    const enField = col.hintEn ?? col.modeHintEn;
    if (enField !== undefined && enField !== null) {
      const enVal = resolveField(enField, url, loc);
      if (typeof enVal === "string" && enVal.trim()) return enVal.trim();
    }
  }
  const raw = resolveField(col.hint ?? col.modeHint, url, loc);
  return typeof raw === "string" ? raw.trim() : "";
}

export function cleanTitleWithCollectors(title, url) {
  const fallback = typeof title === "string" ? title.trim().slice(0, 300) : "";
  const col = matchCollector(url);
  if (!col || typeof col.cleanTitle !== "function") return fallback;
  try {
    const next = col.cleanTitle(fallback, url);
    if (typeof next === "string" && next.trim()) return next.trim().slice(0, 300);
    return fallback;
  } catch {
    return fallback;
  }
}

export function canonicalizeWithCollectors(input) {
  if (typeof input !== "string" || !input) return input;
  const col = matchCollector(input);
  if (!col || typeof col.canonicalize !== "function") return input;
  try {
    const next = col.canonicalize(input);
    return typeof next === "string" && next ? next : input;
  } catch {
    /* Ignore faulty collector canonicalizer and preserve original URL. */
    return input;
  }
}

export function extraShortLinkHosts() {
  const hosts = new Set();
  for (const col of activeCollectors) {
    if (!col || !Array.isArray(col.shortLinkHosts)) continue;
    for (const h of col.shortLinkHosts) {
      if (typeof h === "string" && h.trim()) {
        hosts.add(h.trim().toLowerCase().replace(/\.$/, ""));
      }
    }
  }
  return hosts;
}

const safeKeyRe = /^[A-Za-z0-9_-]{1,64}$/;

export function extraUnsafeKeys() {
  const seen = new Set();
  const keys = [];
  for (const col of activeCollectors) {
    if (!col || typeof col !== "object") continue;
    const raw = Array.isArray(col.unsafeQueryKeys)
      ? col.unsafeQueryKeys
      : (Array.isArray(col.unsafeKeys) ? col.unsafeKeys : []);
    for (const key of raw) {
      if (typeof key !== "string") continue;
      const trimmed = key.trim();
      const lower = trimmed.toLowerCase();
      if (safeKeyRe.test(trimmed) && !seen.has(lower)) {
        seen.add(lower);
        keys.push(trimmed);
      }
    }
  }
  return keys;
}

export function stripQueryKeysFor(url) {
  const col = matchCollector(url);
  const raw = Array.isArray(col?.stripQueryKeys) ? col.stripQueryKeys : [];
  const out = new Set();
  for (const key of raw) {
    if (typeof key !== "string") continue;
    const trimmed = key.trim().toLowerCase();
    if (trimmed && safeKeyRe.test(trimmed)) out.add(trimmed);
  }
  return out;
}

export function metaSelectorsFor(url) {
  const col = matchCollector(url);
  return col?.metaSelectors && typeof col.metaSelectors === "object" ? col.metaSelectors : null;
}

export function videoMetaConfigFor(url) {
  const col = matchCollector(url);
  if (!col) return null;
  const sel = col.metaSelectors && typeof col.metaSelectors === "object" ? col.metaSelectors : null;
  const coverPreview = sel?.coverPreview;
  const coverUpgradeHosts = Array.isArray(col.coverUpgradeHosts)
    ? col.coverUpgradeHosts
    : (Array.isArray(sel?.coverUpgradeHosts) ? sel.coverUpgradeHosts : null);
  if (!coverPreview && !coverUpgradeHosts) return null;
  return {
    ...(coverPreview ? {coverPreview} : {}),
    ...(coverUpgradeHosts ? {coverUpgradeHosts} : {}),
  };
}
