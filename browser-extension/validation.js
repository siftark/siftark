import "./posts.js";
import {
  canonicalizeWithCollectors,
  cleanTitleWithCollectors,
  extraUnsafeKeys,
  stripQueryKeysFor,
} from "./collectors.js";

const coreUnsafeKeys = [
  "authorization", "api[-_]?key", "access[-_]?key", "access[-_]?token",
  "refresh[-_]?token", "token", "cookie", "password", "passwd", "secret",
  "private[-_]?key", "signature",
];
const coreAssignmentExtra = ["session[-_]?id", "apikey"];
const coreEmptyPrefixKeys = [
  "access[_-]?token", "api[_-]?key", "access[_-]?key", "secret", "password",
];

const benignColonWords = new Set([
  "string", "number", "boolean", "bool", "int", "float", "str", "bytes",
  "null", "none", "undefined", "void", "never", "unknown", "any", "object",
  "symbol", "bigint", "char", "array", "record", "promise", "optional",
  "required", "readonly", "function", "true", "false",
  "foo", "bar", "baz", "redacted", "todo", "tbd", "na",
]);
const basicCandidateRe = /(?<![A-Za-z0-9_])basic\s+([A-Za-z0-9+/_-]{4,}={0,2})(?![A-Za-z0-9+/_=-])/gi;
const basicStrictB64Re = /^[A-Za-z0-9+/_-]{4,}={0,2}$/;
const basicLongAuthRe = /^(?=[A-Za-z0-9+/_-]{12,}={0,2}$)(?:(?=[A-Za-z0-9+/_=-]*[0-9+/=])|(?=[A-Za-z0-9+/_]+[A-Z])(?=[A-Za-z0-9+/_]*[a-z]))[A-Za-z0-9+/_-]{12,}={0,2}$/;

function isValidShortBasicToken(token) {
  if (!basicStrictB64Re.test(token)) return false;
  const rem = token.length % 4;
  if (rem === 1 || ((rem === 2 || rem === 3) && token.includes("="))) return false;
  const padded = token + "=".repeat((4 - rem) % 4);
  const normalized = padded.replace(/-/g, "+").replace(/_/g, "/");
  try {
    const bin = atob(normalized);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const decoded = new TextDecoder("utf-8", {fatal: true}).decode(bytes);
    const colon = decoded.indexOf(":");
    if (colon <= 0 || colon === decoded.length - 1) return false;
    for (let i = 0; i < decoded.length; i++) {
      const code = decoded.charCodeAt(i);
      if (code < 0x20 || code === 0x7f) return false;
    }
    return true;
  } catch {
    return false;
  }
}

function hasBasicAuth(text) {
  if (typeof text !== "string" || !/basic/i.test(text)) return false;
  basicCandidateRe.lastIndex = 0;
  for (const match of text.matchAll(basicCandidateRe)) {
    const token = match[1];
    if (basicLongAuthRe.test(token) || isValidShortBasicToken(token)) return true;
  }
  return false;
}

function redactBasicAuth(text) {
  if (typeof text !== "string" || !/basic/i.test(text)) return text;
  basicCandidateRe.lastIndex = 0;
  return text.replace(basicCandidateRe, (full, token) =>
    (basicLongAuthRe.test(token) || isValidShortBasicToken(token)) ? "<redacted>" : full
  );
}

function isBenignColonValue(rawVal) {
  if (!rawVal) return true;
  if (rawVal.startsWith('"') || rawVal.startsWith("'") ||
      rawVal.startsWith('\\"') || rawVal.startsWith("\\'")) {
    return false;
  }
  const trimmed = rawVal.replace(/[;,|})?]+$/, "");
  if (!trimmed) return true;
  if (/^(?:<[^>]{1,32}>|\.{3})$/.test(trimmed)) return true;
  const bare = trimmed.replace(/\[\]$/, "").toLowerCase();
  return benignColonWords.has(bare);
}

let cachedKeysSig = null;
let cachedMatchers = null;

function getUnsafeMatchers() {
  const extra = extraUnsafeKeys();
  const sig = extra.join("|");
  if (cachedMatchers && cachedKeysSig === sig) return cachedMatchers;
  const escapedExtra = extra.map(k => k.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const allAssign = [...coreUnsafeKeys, ...coreAssignmentExtra, ...escapedExtra].join("|");
  const allPrefix = [...coreEmptyPrefixKeys, ...escapedExtra].join("|");
  const headerKeys = "set-cookie|cookie|authorization";
  cachedKeysSig = sig;
  cachedMatchers = {
    unsafeHeader: new RegExp(`\\b(?:${headerKeys})\\s*:\\s*[^\\r\\n]+`, "gi"),
    unsafeAssignment: new RegExp(
      `(?<![A-Za-z0-9_])(${allAssign})\\s*([:=])\\s*(?:(?:bearer|basic)\\s+)?(\\\\"(?:\\\\.|[^"\\\\])*\\\\"|\\\\'(?:\\\\.|[^'\\\\])*\\\\'|"(?:\\\\.|[^"\\\\])*"|'(?:\\\\.|[^'\\\\])*'|[^\\s,;<>&"'，。；！？、]+)`,
      "gi",
    ),
    unsafeToken: /\b(?:sk-[\w-]{16,}|gh[pousr]_[\w-]{20,}|bearer\s+[A-Za-z0-9._+/=~-]{8,}|eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,})/gi,
    unsafeEmptyPrefix: new RegExp(
      `(?:(?:\\b(?:token)|(?:${allPrefix}))\\s*=|authorization\\s*:|set-cookie|\\0)`,
      "gi",
    ),
    unsafePrefix: new RegExp(
      `(?:(?:\\b(?:token)|(?:${allPrefix}))\\s*=|authorization\\s*:|set-cookie)`,
      "gi",
    ),
  };
  return cachedMatchers;
}

const encodedTokenRe = /(?:^|(?<=[?&#\s"'()]))([^\s'"<>()\[\]&?#\\，。；！？、]*%[0-9a-f]{2}[^\s'"<>()\[\]&?#\\，。；！？、]*?\s*(?:[:=]|%3[ad])\s*(?:\\"(?:\\.|[^"\\])*\\"|\\'(?:\\.|[^'\\])*\\'|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|[^\s'"<>()\[\]&?#，。；！？、]*%[0-9a-f]{2}[^\s'"<>()\[\]&?#，。；！？、]*)/gi;
function safeDecodeOnce(s) {
  return s.replace(/(?:%[0-9a-f]{2})+/gi, seq => {
    try { return decodeURIComponent(seq); }
    catch { return seq.replace(/%[0-9a-f]{2}/gi, h => String.fromCharCode(parseInt(h.slice(1), 16))); }
  });
}
function decode2(s) {
  const d1 = safeDecodeOnce(s);
  return [d1, safeDecodeOnce(d1)];
}
function hasUnsafeAssignment(text, matchers) {
  matchers.unsafeAssignment.lastIndex = 0;
  for (const m of text.matchAll(matchers.unsafeAssignment)) {
    const key = m[1].toLowerCase();
    const sep = m[2];
    const val = m[3];
    if (sep === "=" || key === "authorization" || key === "cookie") return true;
    if (!isBenignColonValue(val)) return true;
  }
  return false;
}
function hasPlainUnsafe(text) {
  const matchers = getUnsafeMatchers();
  matchers.unsafeHeader.lastIndex = 0;
  matchers.unsafeToken.lastIndex = 0;
  matchers.unsafeEmptyPrefix.lastIndex = 0;
  return (
    matchers.unsafeHeader.test(text) ||
    matchers.unsafeToken.test(text) ||
    matchers.unsafeEmptyPrefix.test(text) ||
    hasUnsafeAssignment(text, matchers) ||
    hasBasicAuth(text)
  );
}
function hasEncodedUnsafe(text) {
  if (!text.includes("%")) return false;
  for (const match of text.matchAll(encodedTokenRe)) {
    const [d1, d2] = decode2(match[1]);
    if (hasPlainUnsafe(d1) || hasPlainUnsafe(d2)) return true;
  }
  return false;
}
function hasUnsafe(text) {
  return hasPlainUnsafe(text) || hasEncodedUnsafe(text);
}
const tildeHomePath = /(?<![A-Za-z0-9_~])~(?:[/\\]|(?:[A-Za-z0-9._-]+\/\.[^\s'"<>()\[\]]*))/;
const bidiControl = /[\u202a-\u202e\u2066-\u2069]/;
const maxBytes = 752 * 1024;
const maxRawPngTotal = 288 * 1024;
const codeLangRe = /^[A-Za-z0-9_+#.-]{1,24}$/;

function hasUnsafeTilde(text) {
  return tildeHomePath.test(text);
}

export function hasRawUnsafeQuery(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl) return false;
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return false;
  }
  if (parsed.username || parsed.password) return true;
  const stripKeys = stripQueryKeysFor(rawUrl);
  for (const [key, value] of parsed.searchParams) {
    if (stripKeys.has(key.toLowerCase())) continue;
    const assignment = key + "=" + (value || "_");
    if (hasUnsafe(assignment) || (/%[0-9a-f]{2}/i.test(assignment) &&
        hasUnsafe(safeDecodeOnce(assignment)))) {
      return true;
    }
  }
  return false;
}

export function canonicalizeClipUrl(input) {
  if (typeof input !== "string" || !input) return input;
  return canonicalizeWithCollectors(input);
}

const volatileQueryKeys = new Set([
  "t", "time_continue", "start", "start_time", "timestamp", "playback_time",
]);

export function samePageUrl(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  const ca = canonicalizeClipUrl(a);
  const cb = canonicalizeClipUrl(b);
  if (ca === cb) return true;
  try {
    const ua = new URL(ca);
    const ub = new URL(cb);
    ua.hash = "";
    ub.hash = "";
    const normPath = p => p.replace(/\/+$/, "") || "/";
    const normQuery = params => [...params.entries()]
      .filter(([k]) => !volatileQueryKeys.has(k.toLowerCase()))
      .sort((x, y) => x[0] === y[0] ? x[1].localeCompare(y[1]) : x[0].localeCompare(y[0]))
      .map(([k, v]) => `${k}=${v}`)
      .join("&");
    return ua.origin === ub.origin &&
      normPath(ua.pathname) === normPath(ub.pathname) &&
      normQuery(ua.searchParams) === normQuery(ub.searchParams);
  } catch {
    return false;
  }
}

export function allowedUrl(input) {
  try {
    const url = new URL(input);
    const host = url.hostname.toLowerCase().replace(/\.$/, "");
    if (!["http:", "https:"].includes(url.protocol) || !host.includes(".") ||
        url.username || url.password || url.port === "0" ||
        /[\\\x00-\x20\x7f<>"\s]/.test(input) || input.length > 4096 ||
        /\.(local|internal|localhost|home\.arpa)$/.test(host) ||
        /^(0|10|127|169\.254|192\.168|172\.(1[6-9]|2\d|3[01])|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\./.test(host)) return false;
    for (const [key, value] of url.searchParams) {
      const assignment = key + "=" + (value || "_");
      if (hasUnsafe(assignment) || (/%[0-9a-f]{2}/i.test(assignment) &&
          hasUnsafe(safeDecodeOnce(assignment)))) return false;
    }
    if (hasUnsafeTilde(input) || bidiControl.test(input)) return false;
    const decoded = safeDecodeOnce(input);
    if (hasUnsafeTilde(decoded) || bidiControl.test(decoded)) return false;
    return !hasUnsafe(input) && !hasUnsafe(decoded);
  } catch { return false; }
}

const tweetIdRe = /^[1-9][0-9]{0,19}$/;
const handleRe = /^[A-Za-z0-9_]{1,15}$/;
const mediaPrefixes = ["/media/", "/card_img/", "/ext_tw_video_thumb/",
  "/amplify_video_thumb/", "/tweet_video_thumb/", "/profile_images/"];

function statusParts(input) {
  const canonical = JianPosts.permalink(input || "");
  if (!canonical) return null;
  const parts = canonical.split("/");
  return {url: canonical, handle: parts[3] || "", id: parts[5] || ""};
}

function allowedXMediaUrl(input) {
  try {
    if (typeof input !== "string" || !input || input.length > 2048 || !allowedUrl(input)) {
      return false;
    }
    const url = new URL(input);
    return url.protocol === "https:" && url.hostname === "pbs.twimg.com" &&
      !url.username && !url.password && (!url.port || url.port === "443") &&
      !url.pathname.includes("..") && !url.pathname.includes("\\") &&
      mediaPrefixes.some(p => url.pathname.startsWith(p));
  } catch { return false; }
}

function richPayload(item) {
  const {mode, snapshot, note = "", tags = []} = item;
  if (hasRawUnsafeQuery(snapshot?.url)) return {error: "blocked"};
  const mainParts = statusParts(snapshot?.url || "");
  if (!snapshot || typeof snapshot !== "object" || !mainParts) {
    return {error: "blocked"};
  }
  if (typeof note !== "string" || hasUnsafe(note) || note.length > 2000) return {error: "blocked"};
  if (tags.length > 5 || tags.some(tag => !tag || tag.length > 40 || hasUnsafe(tag))) {
    return {error: "tags"};
  }
  if (mode === "bookmark_rich" && (note || tags.length)) return {error: "blocked"};
  const main = snapshot.main;
  if (!main || !tweetIdRe.test(main.id || "") || !handleRe.test(main.handle || "") ||
      main.id !== mainParts.id || main.handle.toLowerCase() !== mainParts.handle.toLowerCase() ||
      typeof main.text !== "string" || hasUnsafe(main.text) ||
      typeof (main.author_name || "") !== "string" || hasUnsafe(main.author_name || "")) {
    return {error: "blocked"};
  }
  const packet = {
    v: 2,
    op: "save",
    mode,
    url: mainParts.url,
    scope: snapshot.scope === "detail" ? "detail" : "card",
    main: {
      id: main.id,
      handle: main.handle,
      author_name: (main.author_name || "").slice(0, 120),
      text: main.text.slice(0, 120000),
      expanded: main.expanded !== false,
    },
    replies: [],
    comments: [],
    media: [],
    has_video: snapshot.has_video === true,
    truncated: snapshot.truncated === true,
  };
  if (snapshot.quote && typeof snapshot.quote.text === "string" && snapshot.quote.text.trim()) {
    const q = snapshot.quote;
    const qParts = q.url ? statusParts(q.url) : null;
    if (q.url && !qParts) return {error: "blocked"};
    const qUrl = qParts ? qParts.url : "";
    const rawQId = q.id && tweetIdRe.test(q.id) ? q.id : "";
    const qHandle = (q.handle || "").replace(/^@/, "");
    if (rawQId && qParts && qParts.id !== rawQId) return {error: "blocked"};
    const effectiveQId = qParts ? qParts.id : "";
    if (qHandle && qParts && qParts.handle.toLowerCase() !== qHandle.toLowerCase()) {
      return {error: "blocked"};
    }
    if (hasUnsafe(q.text) || hasUnsafe(q.handle || "") || hasUnsafe(q.author_name || "")) {
      return {error: "blocked"};
    }
    if (effectiveQId === main.id || rawQId === main.id) return {error: "blocked"};
    packet.quote = {
      id: effectiveQId,
      url: qUrl,
      handle: (qHandle || (qParts ? qParts.handle : "")).slice(0, 15),
      author_name: (q.author_name || "").slice(0, 120),
      text: q.text.slice(0, 30000),
    };
  }
  const rawReplies = Array.isArray(snapshot.replies) ? snapshot.replies : [];
  if (rawReplies.length > 40) packet.truncated = true;
  const replyIds = new Set();
  for (const r of rawReplies.slice(0, 40)) {
    const rParts = statusParts(r?.url || "");
    if (!rParts || !tweetIdRe.test(r.id || "") || r.id === main.id || replyIds.has(r.id) ||
        rParts.id !== r.id || !handleRe.test(r.handle || "") ||
        rParts.handle.toLowerCase() !== r.handle.toLowerCase() ||
        r.handle.toLowerCase() !== main.handle.toLowerCase() ||
        typeof (r.author_name || "") !== "string" || hasUnsafe(r.author_name || "") ||
        typeof r.text !== "string" || !r.text.trim() || hasUnsafe(r.text)) continue;
    replyIds.add(r.id);
    packet.replies.push({
      id: r.id, url: rParts.url, handle: r.handle,
      author_name: (r.author_name || "").slice(0, 120), text: r.text.slice(0, 12000),
    });
  }
  const rawComments = Array.isArray(snapshot.comments) ? snapshot.comments : [];
  if (rawComments.length > 60) packet.truncated = true;
  const commentIds = new Set();
  for (const c of rawComments.slice(0, 60)) {
    const cParts = statusParts(c?.url || "");
    if (!cParts || !tweetIdRe.test(c.id || "") || c.id === main.id || replyIds.has(c.id) ||
        commentIds.has(c.id) || cParts.id !== c.id || !handleRe.test(c.handle || "") ||
        cParts.handle.toLowerCase() !== c.handle.toLowerCase() ||
        typeof (c.author_name || "") !== "string" || hasUnsafe(c.author_name || "") ||
        typeof c.text !== "string" || !c.text.trim() || hasUnsafe(c.text)) continue;
    commentIds.add(c.id);
    packet.comments.push({
      id: c.id, url: cParts.url, handle: c.handle,
      author_name: (c.author_name || "").slice(0, 120), text: c.text.slice(0, 6000),
    });
  }
  const owners = new Set([main.id, ...replyIds, ...(packet.quote?.id ? [packet.quote.id] : [])]);
  const rawMedia = Array.isArray(snapshot.media) ? snapshot.media : [];
  if (rawMedia.length > 24) packet.truncated = true;
  let avatarSeen = false;
  for (const m of rawMedia.slice(0, 24)) {
    if (!m || !allowedXMediaUrl(m.url) || !["photo", "video_poster", "avatar"].includes(m.role)) continue;
    if (m.role === "avatar") {
      if (avatarSeen || m.owner !== main.id || !new URL(m.url).pathname.startsWith("/profile_images/")) continue;
      avatarSeen = true;
    } else if (!owners.has(m.owner) || new URL(m.url).pathname.startsWith("/profile_images/")) continue;
    packet.media.push({owner: m.owner, role: m.role, ordinal: packet.media.length + 1, url: m.url});
  }
  if (note) packet.note = note;
  if (tags.length) packet.tags = tags;
  const hasNonAvatar = packet.media.some(m => m.role !== "avatar");
  if (mode === "post_rich" && !packet.main.text && !packet.quote && !hasNonAvatar && !packet.has_video) {
    return {error: "empty"};
  }
  const enc = new TextEncoder();
  while (enc.encode(JSON.stringify(packet)).length > maxBytes && packet.comments.length) {
    packet.comments.pop();
    packet.truncated = true;
  }
  while (enc.encode(JSON.stringify(packet)).length > maxBytes && packet.replies.length) {
    const removed = packet.replies.pop();
    packet.media = packet.media
      .filter(m => m.owner !== removed.id)
      .map((m, idx) => ({...m, ordinal: idx + 1}));
    packet.truncated = true;
  }
  if (enc.encode(JSON.stringify(packet)).length > maxBytes) return {error: "too_long"};
  return {packet};
}

const b64Re = /^[A-Za-z0-9+/]+={0,2}$/;

function rawB64Bytes(b64) {
  if (typeof b64 !== "string" || !b64 || b64.length % 4 !== 0 || !b64Re.test(b64)) return -1;
  const pad = b64.endsWith("==") ? 2 : (b64.endsWith("=") ? 1 : 0);
  return (b64.length / 4) * 3 - pad;
}

function sanitizeBlockText(raw) {
  if (raw.includes("\0")) return {ok: false, text: ""};
  const {unsafeHeader, unsafeAssignment, unsafeToken, unsafePrefix} = getUnsafeMatchers();
  const encodedCleaned = raw.replace(encodedTokenRe, (match, g1) => {
    const [d1, d2] = decode2(g1);
    return (hasPlainUnsafe(d1) || hasPlainUnsafe(d2)) ? "<redacted>" : match;
  });
  const afterAssign = encodedCleaned
    .replace(unsafeHeader, "<redacted>")
    .replace(unsafeAssignment, (full, key, sep, val) => {
      const k = key.toLowerCase();
      if (sep === "=" || k === "authorization" || k === "cookie" || !isBenignColonValue(val)) {
        return "<redacted>";
      }
      return full;
    })
    .replace(unsafeToken, "<redacted>")
    .replace(unsafePrefix, "<redacted>");
  const cleaned = redactBasicAuth(afterAssign);
  if (hasUnsafe(cleaned) || !cleaned.replace(/<redacted>/g, "").trim()) {
    return {ok: false, text: ""};
  }
  return {ok: true, text: cleaned};
}

function truncateCleanly(text, maxLen) {
  if (text.length <= maxLen) return text;
  let end = maxLen;
  const tag = "<redacted>";
  const lastOpen = text.lastIndexOf("<", end - 1);
  if (lastOpen >= 0 && lastOpen + tag.length > end && text.startsWith(tag, lastOpen)) {
    end = lastOpen;
  }
  return text.slice(0, end);
}

function richPagePayload(item) {
  if (hasRawUnsafeQuery(item?.url)) return {error: "blocked"};
  const cleanUrl = canonicalizeClipUrl(item?.url);
  const {title = "", author = "", published_at = "", blocks = [], media = [],
    unavailable = [], note = "", tags = []} = item;
  if (!allowedUrl(cleanUrl) || typeof title !== "string" || title.length > 300 ||
      typeof author !== "string" || author.length > 120 ||
      typeof published_at !== "string" || published_at.length > 64 ||
      typeof note !== "string" || note.length > 2000 ||
      [title, author, published_at, note].some(v => hasUnsafe(v))) {
    return {error: "blocked"};
  }
  if (tags.length > 5 || tags.some(tag => !tag || tag.length > 40 || hasUnsafe(tag))) {
    return {error: "tags"};
  }
  const cleanBlocks = [];
  let truncated = item.truncated === true || (Array.isArray(blocks) && blocks.length > 600);
  let totalText = 0;
  for (const b of (Array.isArray(blocks) ? blocks : []).slice(0, 600)) {
    if (!b || typeof b !== "object") continue;
    if (b.type === "figure") {
      const ref = Number(b.ref);
      const rawAlt = typeof b.alt === "string" ? b.alt.slice(0, 200) : "";
      const alt = hasUnsafe(rawAlt) ? "" : rawAlt;
      if (Number.isInteger(ref) && ref >= 1 && ref <= 64) {
        cleanBlocks.push(alt ? {type: "figure", ref, alt} : {type: "figure", ref});
      }
      continue;
    }
    const allowedTypes = ["heading", "paragraph", "quote", "code", "list_item", "table_row", "table"];
    if (!allowedTypes.includes(b.type) || typeof b.text !== "string") continue;
    if (b.text.length > 16000) truncated = true;
    let text = b.text.slice(0, 16000);
    if (!text.trim()) continue;
    if (hasUnsafe(text)) {
      const res = sanitizeBlockText(text);
      if (!res.ok) {
        truncated = true;
        continue;
      }
      text = res.text;
    }
    if (totalText + text.length > 120000) {
      const remaining = 120000 - totalText;
      truncated = true;
      if (remaining <= 0) break;
      text = truncateCleanly(text, remaining);
      if (!text.trim() || hasUnsafe(text)) break;
    }
    totalText += text.length;
    const row = {type: b.type, text};
    if (b.type === "heading" && Number.isInteger(b.level) && b.level >= 1 && b.level <= 6) {
      row.level = b.level;
    }
    if (b.type === "code" && typeof b.language === "string") {
      const lang = b.language.trim().toLowerCase();
      if (lang && codeLangRe.test(lang) && !hasUnsafe(lang)) {
        row.language = lang;
      }
    }
    cleanBlocks.push(row);
  }
  const cleanMedia = [];
  const cleanUnavailable = [];
  let remoteCount = 0;
  let chartCount = 0;
  let rawPngTotal = 0;
  const rawMedia = Array.isArray(media) ? media : [];
  if (rawMedia.length > 64) truncated = true;
  for (const m of rawMedia.slice(0, 64)) {
    if (!m || !Number.isInteger(m.ordinal) || m.ordinal < 1 || m.ordinal > 64) continue;
    if (m.role === "remote_image") {
      if (remoteCount >= 48) {
        if (cleanUnavailable.length < 128) cleanUnavailable.push({ordinal: m.ordinal, reason: "budget_exceeded"});
        else truncated = true;
        continue;
      }
      if (typeof m.url !== "string" || m.url.length > 2048 || !allowedUrl(m.url)) {
        if (cleanUnavailable.length < 128) cleanUnavailable.push({ordinal: m.ordinal, reason: "filtered"});
        else truncated = true;
        continue;
      }
      const alt = typeof m.alt === "string" && !hasUnsafe(m.alt) ? m.alt.slice(0, 200) : "";
      cleanMedia.push({ordinal: m.ordinal, role: "remote_image", url: m.url, ...(alt ? {alt} : {})});
      remoteCount++;
    } else if (m.role === "chart") {
      const size = rawB64Bytes(m.png_b64);
      if (size <= 0 || chartCount >= 6 || rawPngTotal + size > maxRawPngTotal) {
        if (cleanUnavailable.length < 128) cleanUnavailable.push({ordinal: m.ordinal, reason: "budget_exceeded"});
        else truncated = true;
        continue;
      }
      const alt = typeof m.alt === "string" && !hasUnsafe(m.alt) ? m.alt.slice(0, 200) : "";
      cleanMedia.push({ordinal: m.ordinal, role: "chart", png_b64: m.png_b64, ...(alt ? {alt} : {})});
      chartCount++;
      rawPngTotal += size;
    }
  }
  const rawUnavailable = Array.isArray(unavailable) ? unavailable : [];
  const unavailCap = 128;
  for (const u of rawUnavailable) {
    if (cleanUnavailable.length >= unavailCap) {
      truncated = true;
      break;
    }
    if (!u || !Number.isInteger(u.ordinal) || u.ordinal < 1 || u.ordinal > 64) continue;
    const reason = typeof u.reason === "string" ? u.reason.replace(/[^a-z0-9_:-]/gi, "").slice(0, 40) : "render_failed";
    cleanUnavailable.push({ordinal: u.ordinal, reason: reason || "render_failed"});
  }
  const cleanComments = [];
  const rawComments = Array.isArray(item.comments) ? item.comments : [];
  if (rawComments.length > 60) truncated = true;
  for (const c of rawComments.slice(0, 60)) {
    if (!c || typeof c !== "object" || typeof c.text !== "string") {
      truncated = true;
      continue;
    }
    const rawId = typeof c.id === "string" && c.id.trim() ? c.id.trim().slice(0, 64) : "c" + (cleanComments.length + 1);
    const rawAuthor = typeof c.author_name === "string" ? c.author_name.trim().slice(0, 120) : "用户";
    const rawHandle = typeof c.handle === "string" ? c.handle.trim().slice(0, 64) : "";
    const rawUrl = typeof c.url === "string" ? c.url.trim() : "";
    if (hasUnsafe(rawId) || hasUnsafe(rawAuthor) || hasUnsafe(rawHandle) ||
        (rawUrl && (rawUrl.length > 2048 || !allowedUrl(rawUrl)))) {
      truncated = true;
      continue;
    }
    let text = c.text.slice(0, 6000);
    if (!text.trim()) continue;
    if (hasUnsafe(text)) {
      const res = sanitizeBlockText(text);
      if (!res.ok) {
        truncated = true;
        continue;
      }
      text = res.text;
    }
    cleanComments.push({
      id: rawId,
      author_name: rawAuthor || (rawHandle ? "@" + rawHandle : "用户"),
      ...(rawHandle ? {handle: rawHandle} : {}),
      ...(rawUrl ? {url: rawUrl} : {}),
      text,
    });
  }
  const hasContent =
    cleanBlocks.some(b => b.type !== "figure") ||
    cleanMedia.length > 0 ||
    cleanComments.length > 0 ||
    (item.has_video === true && Boolean(title));
  if (!hasContent) return {error: "empty"};
  const packet = {
    v: 3,
    op: "save",
    mode: "page_rich",
    url: cleanUrl,
    ...(title ? {title} : {}),
    ...(author ? {author} : {}),
    ...(published_at ? {published_at} : {}),
    blocks: cleanBlocks,
    media: cleanMedia,
    ...(cleanComments.length ? {comments: cleanComments} : {}),
    ...(item.has_video === true ? {has_video: true} : {}),
    ...(cleanUnavailable.length ? {unavailable: cleanUnavailable} : {}),
    truncated,
    ...(note ? {note} : {}),
    ...(tags.length ? {tags} : {}),
  };
  const enc = new TextEncoder();
  // Drop comments first, then largest inline PNG charts, then tail blocks before rejecting.
  while (enc.encode(JSON.stringify(packet)).length > maxBytes && packet.comments?.length) {
    packet.comments.pop();
    if (!packet.comments.length) delete packet.comments;
    packet.truncated = true;
  }
  while (enc.encode(JSON.stringify(packet)).length > maxBytes) {
    let idx = -1;
    let largest = -1;
    for (let i = 0; i < packet.media.length; i++) {
      if (packet.media[i].role === "chart" && packet.media[i].png_b64.length > largest) {
        largest = packet.media[i].png_b64.length;
        idx = i;
      }
    }
    if (idx < 0) break;
    const [removed] = packet.media.splice(idx, 1);
    packet.unavailable = [...(packet.unavailable || []), {ordinal: removed.ordinal, reason: "budget_exceeded"}];
    packet.truncated = true;
  }
  let currentBytes = enc.encode(JSON.stringify(packet)).length;
  if (currentBytes > maxBytes && packet.blocks.length > 0) {
    let estBytes = currentBytes;
    while (packet.blocks.length > 1 && estBytes > maxBytes) {
      const dropped = packet.blocks.pop();
      packet.truncated = true;
      estBytes -= enc.encode(JSON.stringify(dropped)).length + 1;
      if (dropped?.type === "figure") {
        const mIdx = packet.media.findIndex(m => m.ordinal === dropped.ref);
        if (mIdx >= 0) {
          const [mDropped] = packet.media.splice(mIdx, 1);
          estBytes -= enc.encode(JSON.stringify(mDropped)).length + 1;
        }
      }
      if (estBytes <= maxBytes) {
        estBytes = enc.encode(JSON.stringify(packet)).length;
      }
    }
    currentBytes = enc.encode(JSON.stringify(packet)).length;
    // If a single remaining text block still exceeds maxBytes (e.g. multi-byte UTF-8), trim cleanly.
    if (currentBytes > maxBytes && packet.blocks.length === 1 && packet.blocks[0].type !== "figure") {
      const only = packet.blocks[0];
      const excess = currentBytes - maxBytes;
      const keepChars = Math.max(0, only.text.length - Math.ceil(excess / 1) - 32);
      const nextText = truncateCleanly(only.text, keepChars);
      if (nextText.trim() && !hasUnsafe(nextText)) {
        only.text = nextText;
        packet.truncated = true;
        currentBytes = enc.encode(JSON.stringify(packet)).length;
        while (currentBytes > maxBytes && only.text.length > 16) {
          only.text = truncateCleanly(only.text, Math.floor(only.text.length * 0.8));
          if (!only.text.trim() || hasUnsafe(only.text)) break;
          currentBytes = enc.encode(JSON.stringify(packet)).length;
        }
      }
    }
    const stillHasContent =
      packet.blocks.some(b => b.type !== "figure" && typeof b.text === "string" && b.text.trim()) ||
      packet.media.length > 0 ||
      Boolean(packet.comments?.length) ||
      (packet.has_video === true && Boolean(packet.title));
    if (!stillHasContent || currentBytes > maxBytes) {
      return {error: "too_long"};
    }
  } else if (currentBytes > maxBytes) {
    return {error: "too_long"};
  }
  return {packet};
}

const deliveryIdRe = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function safeHttpsCoverUrl(raw) {
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > 2048 || !allowedUrl(trimmed)) return "";
  try {
    const parsed = new URL(trimmed);
    const host = parsed.hostname.toLowerCase().replace(/\.$/, "");
    const port = parsed.port || "";
    if (parsed.protocol !== "https:" || (port && port !== "443") || host.startsWith("[")) {
      return "";
    }
    return parsed.href;
  } catch {
    return "";
  }
}

function videoIngestPayload(item) {
  if (hasRawUnsafeQuery(item?.url)) return {error: "blocked"};
  const cleanUrl = canonicalizeClipUrl(item?.url);
  const rawTitle = item?.title ?? "";
  const note = item?.note ?? "";
  const tags = Array.isArray(item?.tags) ? item.tags : [];
  if (!allowedUrl(cleanUrl) || typeof rawTitle !== "string" || rawTitle.length > 300 ||
      typeof note !== "string" || note.length > 2000 ||
      hasUnsafe(rawTitle) || hasUnsafe(note)) {
    return {error: "blocked"};
  }
  if (tags.length > 5 || tags.some(tag => typeof tag !== "string" || !tag || tag.length > 40 || hasUnsafe(tag))) {
    return {error: "tags"};
  }
  const title = cleanTitleWithCollectors(rawTitle, cleanUrl);
  const rawId = typeof item?.delivery_id === "string" ? item.delivery_id.trim() : "";
  const delivery_id = deliveryIdRe.test(rawId) ? rawId : crypto.randomUUID();
  const cover_preview_url = safeHttpsCoverUrl(item?.cover_preview_url);
  const packet = {
    v: 4,
    op: "save",
    mode: "video_ingest",
    delivery_id,
    url: cleanUrl,
    title,
    ...(cover_preview_url ? {cover_preview_url} : {}),
    note,
    tags,
  };
  if (new TextEncoder().encode(JSON.stringify(packet)).length > maxBytes) {
    return {error: "too_long"};
  }
  return {packet};
}

export function payload(item) {
  if (item?.mode === "bookmark_rich" || item?.mode === "post_rich") return richPayload(item);
  if (item?.mode === "page_rich") return richPagePayload(item);
  if (item?.mode === "video_ingest") return videoIngestPayload(item);
  const {mode, title = "", text = "", note = "", tags = []} = item;
  if (hasRawUnsafeQuery(item?.url)) return {error: "blocked"};
  const url = canonicalizeClipUrl(item?.url);
  if (!["link", "page", "selection", "post", "bookmark", "post_visible", "bookmark_visible"].includes(mode) ||
      !allowedUrl(url) || [title, text, note].some(v => typeof v !== "string" || hasUnsafe(v)) ||
      title.length > 300 || note.length > 2000) return {error: "blocked"};
  if (tags.length > 5 || tags.some(tag => !tag || tag.length > 40 || hasUnsafe(tag))) {
    return {error: "tags"};
  }
  if (/^(bookmark|post)/.test(mode) && !JianPosts.permalink(url)) return {error: "blocked"};
  if (mode.startsWith("bookmark") && (title || note || tags.length)) return {error: "blocked"};
  if (mode !== "bookmark_visible" &&
      ["page", "selection", "post_visible"].includes(mode) !== !!text.trim()) return {error: "empty"};
  if ([...text].length > (mode === "selection" ? 8000 : 120000)) return {error: "too_long"};
  const packet = {v: 1, op: "save", mode, url};
  if (title) packet.title = title;
  if (note) packet.note = note;
  if (text) packet.text = text;
  if (tags.length) packet.tags = tags;
  if (new TextEncoder().encode(JSON.stringify(packet)).length > maxBytes) return {error: "too_long"};
  return {packet};
}
