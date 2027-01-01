import localCollectors from "./collectors.local.js";

let activeCollectors = Array.isArray(localCollectors) ? [...localCollectors] : [];

export function getCollectors() {
  return activeCollectors;
}

export function setCollectorsForTest(list) {
  activeCollectors = Array.isArray(list)
    ? [...list]
    : (Array.isArray(localCollectors) ? [...localCollectors] : []);
}

function normalizeHost(input) {
  try {
    return new URL(input).hostname.toLowerCase().replace(/\.$/, "");
  } catch {
    return "";
  }
}

export function matchCollector(url) {
  if (typeof url !== "string" || !url) return null;
  const host = normalizeHost(url);
  for (const col of activeCollectors) {
    if (!col || typeof col !== "object") continue;
    if (typeof col.match === "function") {
      try {
        if (col.match(url)) return col;
      } catch {
        continue;
      }
      continue;
    }
    if (!host) continue;
    if (Array.isArray(col.hosts) && col.hosts.some(h => typeof h === "string" && h.toLowerCase() === host)) {
      return col;
    }
    if (Array.isArray(col.hostSuffixes) && col.hostSuffixes.some(s => {
      if (typeof s !== "string" || !s) return false;
      const clean = s.toLowerCase().replace(/^\./, "");
      return host === clean || host.endsWith("." + clean);
    })) {
      return col;
    }
  }
  return null;
}

export function canonicalizeWithCollectors(input) {
  if (typeof input !== "string" || !input) return input;
  let current = input;
  for (const col of activeCollectors) {
    if (!col || typeof col.canonicalize !== "function") continue;
    try {
      const next = col.canonicalize(current);
      if (typeof next === "string" && next) {
        current = next;
      }
    } catch {
      /* Ignore faulty collector canonicalizer and preserve current URL. */
    }
  }
  return current;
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

export function metaSelectorsFor(url) {
  const col = matchCollector(url);
  return col?.metaSelectors && typeof col.metaSelectors === "object" ? col.metaSelectors : null;
}
