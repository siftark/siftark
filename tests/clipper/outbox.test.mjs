// Exercise the actual service worker with an in-memory Chrome API. No browser or user data.
import assert from "node:assert/strict";
import {beforeEach, test} from "node:test";

const extension = "chrome-extension://lelolfnjjhaojeebbomcagliehhmninm/";
const local = {};
const session = {};
const delivered = [];
const alarms = new Set();
let connected;
let dispatch;
let install;
let status;
function area(store) {
  return {
    async get(keys) {
      return structuredClone(Object.fromEntries([keys].flat().map(k => [k, store[k]])));
    },
    async set(update) { Object.assign(store, structuredClone(update)); },
    async remove(key) { delete store[key]; },
    async setAccessLevel(options) { assert.equal(options.accessLevel, "TRUSTED_CONTEXTS"); }
  };
}

const event = {addListener() {}};
globalThis.chrome = {
  runtime: {
    id: extension.split("/")[2], getURL: path => extension + path,
    onMessage: {addListener(listener) { dispatch = listener; }},
    onInstalled: {addListener(fn) { install = fn; }}, onStartup: event,
    async sendNativeMessage(host, message) {
      assert.equal(host, "app.siftark.clipper");
      if (!connected) throw new Error("not registered");
      delivered.push(message);
      return {v: 1, status: typeof status === "function" ? status(message) : status};
    },
  },
  storage: {local: area(local), session: area(session)},
  contextMenus: {onClicked: event, async removeAll() {}, create() {}},
  action: {async setBadgeBackgroundColor() {}, async setBadgeText() {}},
  alarms: {onAlarm: event, get: name => alarms.has(name), create: name => alarms.add(name),
    clear: name => alarms.delete(name)}
};
await import("../../browser-extension/background.js");
const {drain, enqueue, switchSync, overview} = await import("../../browser-extension/outbox.js");
const {payload} = await import("../../browser-extension/validation.js");
const url = id => "https://x.com/author/status/" + id;
const card = (id, text) => ({url: url(id), ...(text ? {text} : {})});
const origin = "https://x.com";
const sender = {id: chrome.runtime.id, origin, url: origin + "/home", frameId: 0,
  tab: {id: 1, url: origin + "/i/bookmarks"}};
const send = (data, overrides = {}) =>
  new Promise(resolve => dispatch(data, {...sender, ...overrides}, resolve));

beforeEach(async () => {
  await drain();
  for (const store of [local, session]) for (const key of Object.keys(store)) delete store[key];
  delivered.length = 0;
  alarms.clear();
  connected = true;
  status = "saved";
});

test("content script cannot use desktop commands, read other clips or send from another origin", async () => {
  for (const kind of ["state", "save", "register_chrome", "register_browser", "sync", "retry", "batch", "ping"]) {
    assert.equal(await send({kind}), null);
  }
  for (const override of [{id: "other"}, {origin: "https://example.org"}, {frameId: 2},
    {tab: {incognito: true}}, {url: "https://example.org/"}]) {
    assert.equal(await send({kind: "arm"}, override), null);
  }
  assert.equal(delivered.length, 0);
});

test("unsafe URLs and credential-like text never enter browser storage", async () => {
  for (const bad of ["http://127.0.0.1/a", "http://0x7f000001/", "http://[::1]/",
    "https://me:word@example.org", "https://example.org/?%61pi%5fkey=example",
    "https://example.org/?link=token%3Dexample", "https://example.org/?redirect=%2574oken%253Dbad",
    "file:///tmp/test", "javascript:void(0)"]) {
    assert.equal(payload({mode: "link", url: bad}).error, "blocked", bad);
  }
  for (const text of ["Bearer synthetic", "Set-Cookie: example", "eyJ0123456789abcdef.xxxx.yyyy"]) {
    assert.equal(payload({mode: "page", text, url: url(12)}).error, "blocked");
  }
  const rejected = await enqueue([{mode: "page", url: url(12), text: "password=synthetic"}]);
  assert.equal(rejected.status, "blocked");
  assert.equal(local.queue, undefined);
  assert.ok(!JSON.stringify(local).includes("synthetic"));
});

test("a new consent ticket invalidates earlier clicks and a stale SPA origin cannot start catch-up", async () => {
  await switchSync(true, false, true);
  const {ticket} = await send({kind: "arm"});
  await switchSync(false, false, false);
  await switchSync(true, false, true);
  assert.equal((await send({kind: "bookmark", url: url(23), ticket})).status, "paused");
  const data = {kind: "catchUp", picked: [card(24)], ticket: local.ticket};
  assert.equal(await send(data, {url: sender.tab.url, tab: {url: sender.url}}), null);
  assert.equal((await send({...data, visibleOnly: true})).status, "paused");
  assert.equal(delivered.length, 0);
});

test("mode and catch-up changes pause old records, explicit saves still go through", async () => {
  await switchSync(true, false, true);
  connected = false;
  const {ticket} = local;
  await send({kind: "catchUp", picked: [card(30)], ticket});
  await send({kind: "bookmark", url: url(31), ticket});
  await drain();
  assert.equal((await overview()).pending, 2);
  assert.ok(alarms.has("deliver-clips"));
  connected = true;
  await switchSync(true, true, false);
  await drain();
  assert.equal((await overview()).paused, 2);
  assert.ok(!alarms.size);
  await enqueue([{mode: "link", url: url(32)}]);
  await drain(true);
  assert.deepEqual(delivered.map(p => p.url), [url(32)]);
  await switchSync(true, false, false);
  await drain();
  assert.equal((await overview()).paused, 1);
  await switchSync(true, false, true);
  await drain();
  assert.deepEqual(delivered.map(p => p.url), [url(32), url(31), url(30)]);
  assert.deepEqual(local.queue, []);
});

test("catch-up isolates rejected rows and remembers delivered IDs only for this session", async () => {
  await switchSync(true, true, true);
  const data = {kind: "catchUp", visibleOnly: true, ticket: local.ticket,
    picked: [card(51, "可见内容"), card(52, "token=synthetic"), card(53, "另一篇")]};
  assert.equal((await send(data)).count, 2);
  await drain();
  assert.equal(local.batch.rejected, 1);
  assert.equal(local.batch.done, 2);
  assert.equal((await send({...data, picked: [card(51), card(53)]})).status, "exists");
  assert.deepEqual(delivered.map(p => p.url), [url(51), url(53)]);
  assert.deepEqual(session.received.sort(), ["51", "53"]);
  assert.ok(!JSON.stringify(local).includes("synthetic"));
  assert.ok(!JSON.stringify(local).includes("可见内容"));
  await switchSync(false, false, false);
  assert.deepEqual(session, {});
});

test("concurrent retries merge, back off and wake after browser restart", async () => {
  await switchSync(true, false, false);
  status = "retry";
  const entries = Array.from({length: 30}, (_, i) => i % 10 + 1);
  await Promise.all(entries.map(n =>
    send({kind: "bookmark", ticket: local.ticket, url: url(n)})));
  await drain();
  assert.equal(local.queue.length, 10);
  assert.ok(local.retryAt > Date.now());
  assert.ok(alarms.size);
  status = "exists";
  delivered.length = 0;
  const restarted = await import("../../browser-extension/outbox.js?restart");
  await restarted.drain(true);
  assert.equal(local.queue.length, 0);
  assert.equal(new Set(delivered.map(p => p.url)).size, 10);
  assert.equal(alarms.has("deliver-clips"), false);
  assert.equal(alarms.has("clear-badge"), true);
});

test("a full queue rejects the next batch without removing prior clips", async () => {
  connected = false;
  const packet = {v: 1, op: "save", mode: "link", url: "https://example.org/"};
  local.queue = Array.from({length: 500}, (_, i) => ({id: i, packet}));
  assert.equal((await enqueue([{mode: "link", url: url(4)}])).status, "queue_full");
  assert.equal(local.queue.length, 500);
  assert.equal(local.queue[499].id, 499);
});

test("first install reads the local grant and confirms both persisted settings exactly once", async () => {
  status = packet => {
    if (packet.op === "claim_bookmarks") return "enable_visible_bookmarks";
    if (packet.op === "confirm_bookmarks") {
      assert.equal(local.enabled && local.visibleOnly && local.catchUp, true);
      assert.ok(local.ticket);
      return "confirmed";
    }
    throw Error("unexpected packet");
  };
  await install({reason: "install"});
  assert.equal(local.enabled && local.visibleOnly && local.catchUp, true);
  assert.equal(delivered.length, 2);
  assert.equal(delivered[0].delivery, delivered[1].delivery);
  assert.equal(local.setupDelivery, undefined);
  await switchSync(false, true, false);
  await install({reason: "update"});
  await install({reason: "install"});
  assert.equal(local.enabled, false);
  assert.equal(delivered.length, 2);
});

test("ordinary profiles stay off. An unreachable host can resume setup until an explicit change", async () => {
  status = "no_setup";
  await install({reason: "update"});
  assert.equal(delivered.length, 0);
  await install({reason: "install"});
  assert.equal((await overview()).enabled, false);
  assert.equal(local.setupDelivery, undefined);
  connected = false;
  await install({reason: "install"});
  assert.ok(local.setupDelivery);
  const id = local.setupDelivery;
  connected = true;
  status = p => p.op === "claim_bookmarks" ? "enable_visible_bookmarks" : "retry";
  await install({reason: "chrome_update"});
  assert.ok(local.enabled && local.catchUp && local.visibleOnly && local.ticket);
  assert.equal(local.setupDelivery, id);
  status = "confirmed";
  await install({reason: "update"});
  assert.equal(local.setupDelivery, undefined);
  assert.equal(delivered.filter(p => p.delivery === id && p.op === "claim_bookmarks").length, 1);
  await switchSync(false, false, false);
  await install({reason: "update"});
  assert.equal(local.enabled, false);
});

test("only a matching X History route can deliver catch-up and fill a waiting article", async () => {
  await switchSync(true, true, true, false);
  const {ticket} = local;
  const data = {kind: "catchUp", route: "history", visibleOnly: true, ticket, picked: [card(712, "")]};
  for (const path of ["/i/bookmarks", "/i/history/likes", "/home", "/i/history-other"]) {
    assert.equal(await send(data, {tab: {url: origin + path}}), null);
  }
  assert.equal(await send({...data, route:"bookmarks"}, {tab: {url: origin + "/i/history"}}), null);
  status = "needs_content";
  assert.equal((await send(data, {tab: {url: origin + "/i/history"}})).status, "queued");
  await drain();
  const arm = id => send({kind: "arm", detail: url(id)}, {tab: {url: url(id)}});
  assert.ok((await arm(712)).ticket);
  assert.equal(await arm(735), null);
  assert.equal(await send({kind: "arm", detail: url(712)}, {tab: {url: url(713)}}), null);
  status = "updated";
  await send({kind: "bookmark", ...card(712, "只有已打开的文章文字"), detailEnrich: true, ticket});
  await drain();
  assert.equal(await arm(712), null);
  assert.equal(JSON.stringify(session).includes("只有已打开"), false);
  await switchSync(false, true, false, false);
  assert.deepEqual(session, {});
});

test("legacy visibleOnly stays v1 text-only, richCapture is explicit opt-in, and catchUp off pauses detailEnrich", async () => {
  await switchSync(true, true, true, false);
  const legacyArm = await send({kind: "arm"});
  assert.equal(legacyArm.visibleOnly, true);
  assert.equal(legacyArm.richCapture, false);
  const makeSnap = (scope, {replies = [], comments = []} = {}) => ({
    url: url(901),
    scope,
    main: {id: "901", handle: "author", author_name: "Author", text: "Hello rich X", expanded: true},
    replies,
    comments,
    media: [{owner: "901", role: "photo", ordinal: 1, url: "https://pbs.twimg.com/media/demo.jpg"}],
    has_video: false,
    truncated: false,
  });
  // Legacy text-only mode rejects rich snapshot packets.
  assert.equal((await send({kind: "bookmark", url: url(901), snapshot: makeSnap("card"), ticket: local.ticket})).status, "paused");

  // Explicit rich opt-in accepts v2 snapshots and pauses detailEnrich if catchUp is turned off.
  await switchSync(true, false, true, true);
  connected = false;
  assert.equal((await send({
    kind: "bookmark", url: url(901), snapshot: makeSnap("detail"), detailEnrich: true, ticket: local.ticket
  })).status, "queued");
  await switchSync(true, false, false, true);
  assert.equal((await overview()).paused, 1);
  connected = true;
  await drain(true);
  assert.equal(delivered.length, 0);
});

test("validation rejects spoofed handles in reply permalinks and encoded credentials in media URLs", () => {
  const base = {
    mode: "bookmark_rich",
    snapshot: {
      url: url(910),
      scope: "detail",
      main: {id: "910", handle: "author", author_name: "Author", text: "Main", expanded: true},
      replies: [{id: "911", url: "https://x.com/evil/status/911", handle: "author", text: "Spoof"}],
      comments: [{id: "912", url: "https://x.com/evil/status/912", handle: "carol", text: "Spoof"}],
      media: [{owner: "910", role: "photo", ordinal: 1, url: "https://pbs.twimg.com/media/a.jpg?token%3Dsecret"}],
      has_video: false,
      truncated: false,
    },
  };
  const checked = payload(base);
  assert.ok(checked.packet);
  assert.equal(checked.packet.replies.length, 0);
  assert.equal(checked.packet.comments.length, 0);
  assert.equal(checked.packet.media.length, 0);
  assert.equal(payload({
    ...base,
    snapshot: {...base.snapshot, url: "https://x.com/mallory/status/910"},
  }).error, "blocked");
  // N01: double-encoded credential inside media URL must be rejected.
  assert.equal(payload({
    ...base,
    snapshot: {
      ...base.snapshot,
      replies: [],
      comments: [],
      media: [{owner: "910", role: "photo", ordinal: 1, url: "https://pbs.twimg.com/media/a.jpg?redirect=%2574oken%253Dbad"}],
    },
  }).packet.media.length, 0);
  // B06: quote with URL missing id derives id and blocks self-quote via URL.
  const qDerived = payload({
    ...base,
    snapshot: {
      ...base.snapshot,
      replies: [],
      comments: [],
      media: [],
      quote: {url: "https://x.com/bob/status/920", text: "Quoted"},
    },
  });
  assert.equal(qDerived.packet.quote.id, "920");
  assert.equal(qDerived.packet.quote.handle, "bob");
  assert.equal(payload({
    ...base,
    snapshot: {
      ...base.snapshot,
      replies: [],
      comments: [],
      media: [],
      quote: {url: url(910), text: "Self quote via URL"},
    },
  }).error, "blocked");
});

test("revoking consent during capability check aborts send; kept does not cache richReceived", async () => {
  await switchSync(true, false, true, true);
  const {ticket} = local;
  const snap = {
    url: url(950),
    scope: "detail",
    main: {id: "950", handle: "author", author_name: "Author", text: "Rich post", expanded: true},
    replies: [],
    comments: [],
    media: [],
    has_video: false,
    truncated: false,
  };
  let capCalls = 0;
  status = packet => {
    if (packet.op === "capabilities") {
      capCalls++;
      // Simulate user turning off richCapture while capabilities RPC is in flight.
      local.richCapture = false;
      local.visibleOnly = true;
      return "v2";
    }
    return "saved";
  };
  assert.equal((await send({kind: "bookmark", url: url(950), snapshot: snap, ticket})).status, "queued");
  await drain(true);
  assert.equal(capCalls, 1);
  assert.equal(delivered.filter(p => p.op === "save").length, 0);
  assert.equal(local.queue.length, 1);

  // Restore richCapture and verify "kept" is terminal without caching richReceived.
  local.richCapture = true;
  local.visibleOnly = false;
  status = packet => (packet.op === "capabilities" ? "v2" : "kept");
  await drain(true);
  assert.equal(local.queue.length, 0);
  assert.equal((session.richReceived || []).length, 0);
});

test("v2 capability negotiation keeps v2 queued without blocking v1 and hashes reply/comment contents", async () => {
  await switchSync(true, false, true, true);
  const {ticket} = local;
  const makeSnap = (scope, replies = [], comments = []) => ({
    url: url(901),
    scope,
    main: {id: "901", handle: "author", author_name: "Author", text: "Hello rich X", expanded: true},
    replies,
    comments,
    media: [{owner: "901", role: "photo", ordinal: 1, url: "https://pbs.twimg.com/media/demo.jpg"}],
    has_video: false,
    truncated: false,
  });
  status = packet => (packet.op === "capabilities" ? "blocked" : "saved");
  assert.equal((await send({kind: "bookmark", url: url(901), snapshot: makeSnap("card"), ticket})).status, "queued");
  await enqueue([{mode: "link", url: "https://example.org/v1-ok"}]);
  await drain(true);
  assert.equal(local.queue.length, 1);
  assert.equal(local.queue[0].packet.v, 2);
  assert.ok(delivered.some(p => p.url === "https://example.org/v1-ok"));

  status = packet => (packet.op === "capabilities" ? "v2" : "saved");
  delivered.length = 0;
  await drain(true);
  assert.equal(local.queue.length, 0);
  assert.deepEqual(delivered.map(p => p.op), ["capabilities", "save"]);
  assert.equal(delivered[1].v, 2);
  assert.equal(delivered[1].scope, "card");

  const replyA = {id: "902", url: "https://x.com/author/status/902", handle: "author", text: "Follow-up A"};
  const replyB = {id: "902", url: "https://x.com/author/status/902", handle: "author", text: "Follow-up B"};
  const commentA = {id: "903", url: "https://x.com/carol/status/903", handle: "carol", text: "Comment A"};
  const commentB = {id: "903", url: "https://x.com/carol/status/903", handle: "carol", text: "Comment B"};
  assert.equal((await send({kind: "bookmark", url: url(901), snapshot: makeSnap("detail", [replyA], [commentA]), ticket})).status, "queued");
  await drain();
  assert.equal((await send({kind: "bookmark", url: url(901), snapshot: makeSnap("detail", [replyB], [commentA]), ticket})).status, "queued");
  await drain();
  assert.equal((await send({kind: "bookmark", url: url(901), snapshot: makeSnap("detail", [replyB], [commentB]), ticket})).status, "queued");
  await drain();
  assert.equal((await send({kind: "bookmark", url: url(901), snapshot: makeSnap("detail", [replyB], [commentB]), ticket})).status, "exists");
});

function createMockPortRuntime(handler) {
  const ports = [];
  const connectNative = host => {
    assert.equal(host, "app.siftark.clipper");
    const msgListeners = [];
    const disconnectListeners = [];
    const sent = [];
    let disconnected = false;
    const port = {
      sent,
      get disconnected() { return disconnected; },
      onMessage: {addListener(fn) { msgListeners.push(fn); }},
      onDisconnect: {addListener(fn) { disconnectListeners.push(fn); }},
      postMessage(message) {
        if (disconnected) throw new Error("port disconnected");
        sent.push(message);
        const reply = handler(message, port, ports.length);
        if (reply === undefined) return;
        queueMicrotask(() => {
          if (disconnected) return;
          for (const fn of msgListeners) fn(reply);
        });
      },
      disconnect() {
        disconnected = true;
      },
      simulateRemoteDisconnect() {
        if (disconnected) return;
        disconnected = true;
        for (const fn of disconnectListeners) fn();
      },
    };
    ports.push(port);
    return port;
  };
  return {ports, connectNative};
}

test("persistent connectNative port reuses connection, caches capabilities per live port, and invalidates on disconnect", async () => {
  await switchSync(true, false, true, true);
  const {ticket} = local;
  const makeSnap = id => ({
    url: url(id),
    scope: "detail",
    main: {id: String(id), handle: "author", author_name: "Author", text: `Post ${id}`, expanded: true},
    replies: [],
    comments: [],
    media: [],
    has_video: false,
    truncated: false,
  });

  const {ports, connectNative} = createMockPortRuntime(message => {
    if (message.op === "capabilities") return {v: 1, status: "v2"};
    return {v: 1, status: "saved"};
  });
  const prevConnect = globalThis.chrome.runtime.connectNative;
  const prevSend = globalThis.chrome.runtime.sendNativeMessage;
  globalThis.chrome.runtime.connectNative = connectNative;
  globalThis.chrome.runtime.sendNativeMessage = async () => {
    throw new Error("one-shot fallback must not be used when connectNative exists");
  };
  try {
    await send({kind: "bookmark", url: url(961), snapshot: makeSnap(961), ticket});
    await send({kind: "bookmark", url: url(962), snapshot: makeSnap(962), ticket});
    await drain(true);
    assert.equal(ports.length, 1);
    assert.deepEqual(ports[0].sent.map(m => m.op), ["capabilities", "capabilities", "save", "save"]);
    assert.equal(ports[0].sent[1].target, "v4_receipt");
    assert.equal(local.queue.length, 0);

    // Remote disconnect clears cached capabilities immediately; next packet reconnects and re-probes.
    ports[0].simulateRemoteDisconnect();
    await send({kind: "bookmark", url: url(963), snapshot: makeSnap(963), ticket});
    await drain(true);
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent.map(m => m.op), ["capabilities", "capabilities", "save"]);
    assert.equal(ports[1].sent[1].target, "v4_receipt");
    assert.equal(local.queue.length, 0);
  } finally {
    for (const p of ports) p.simulateRemoteDisconnect();
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
    globalThis.chrome.runtime.sendNativeMessage = prevSend;
  }
});

test("connectNative port falls back to sendNativeMessage when unavailable and closes after 15s idle", async () => {
  // Verify fallback path cleanly when connectNative is undefined.
  await enqueue([{mode: "link", url: "https://example.org/fallback-oneshot"}]);
  await drain(true);
  assert.deepEqual(delivered.map(p => p.url), ["https://example.org/fallback-oneshot"]);

  // Verify idle close after 15s tears down port and forces a fresh connect + capability probe.
  const scheduled = [];
  const prevSetTimeout = globalThis.setTimeout;
  const prevClearTimeout = globalThis.clearTimeout;
  const prevConnect = globalThis.chrome.runtime.connectNative;
  const {ports, connectNative} = createMockPortRuntime(message => (
    {v: 1, status: message.op === "capabilities" ? "v3" : "saved"}
  ));
  globalThis.chrome.runtime.connectNative = connectNative;
  globalThis.setTimeout = (fn, ms) => {
    const token = {fn, ms, cleared: false, unref() { return this; }};
    scheduled.push(token);
    return token;
  };
  globalThis.clearTimeout = token => {
    if (token && typeof token === "object") token.cleared = true;
  };
  try {
    await enqueue([
      {mode: "page_rich", url: "https://example.org/idle-1", blocks: [{type: "paragraph", text: "A"}]},
    ]);
    await drain(true);
    assert.equal(ports.length, 1);
    assert.deepEqual(ports[0].sent.map(m => m.op), ["capabilities", "capabilities", "save"]);
    assert.equal(ports[0].sent[1].target, "v4_receipt");
    const idleTimer = scheduled.findLast(t => !t.cleared && t.ms === 15_000);
    assert.ok(idleTimer);
    assert.equal(idleTimer.ms, 15_000);
    idleTimer.fn();
    assert.equal(ports[0].disconnected, true);

    await enqueue([
      {mode: "page_rich", url: "https://example.org/idle-2", blocks: [{type: "paragraph", text: "B"}]},
    ]);
    await drain(true);
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent.map(m => m.op), ["capabilities", "capabilities", "save"]);
    assert.equal(ports[1].sent[1].target, "v4_receipt");
  } finally {
    for (const p of ports) p.simulateRemoteDisconnect();
    globalThis.setTimeout = prevSetTimeout;
    globalThis.clearTimeout = prevClearTimeout;
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
  }
});

test("retry reply closes port, clears cached capabilities, keeps queue durable, and reconnects", async () => {
  await switchSync(true, false, true, true);
  const {ticket} = local;
  const makeSnap = id => ({
    url: url(id),
    scope: "detail",
    main: {id: String(id), handle: "author", author_name: "Author", text: `Retry ${id}`, expanded: true},
    replies: [],
    comments: [],
    media: [],
    has_video: false,
    truncated: false,
  });
  let attempt = 0;
  const {ports, connectNative} = createMockPortRuntime(message => {
    if (message.op === "capabilities") return {v: 1, status: "v2"};
    attempt++;
    return {v: 1, status: attempt === 1 ? "retry" : "saved"};
  });
  const prevConnect = globalThis.chrome.runtime.connectNative;
  globalThis.chrome.runtime.connectNative = connectNative;
  try {
    await send({kind: "bookmark", url: url(971), snapshot: makeSnap(971), ticket});
    await drain(false);
    assert.equal(ports.length, 1);
    assert.equal(ports[0].disconnected, true);
    assert.equal(local.queue.length, 1);
    assert.equal(local.last.status, "retry");

    await drain(true);
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent.map(m => m.op), ["capabilities", "capabilities", "save"]);
    assert.equal(local.queue.length, 0);
    assert.equal(local.last.status, "saved");
  } finally {
    for (const p of ports) p.simulateRemoteDisconnect();
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
  }
});

test("plain v1 clip after retry performs ping handshake and stays queued when fresh port is blocked", async () => {
  await switchSync(true, false, false, false);
  let portCount = 0;
  const {ports, connectNative} = createMockPortRuntime(message => {
    const portIndex = portCount;
    if (portIndex === 1) {
      return {v: 1, status: "retry"};
    }
    if (portIndex === 2) {
      if (message.op === "ping") return {v: 1, status: "blocked"};
      throw new Error("save must not be sent after blocked handshake");
    }
    if (message.op === "ping") return {v: 1, status: "ready"};
    if (message.op === "capabilities") return {v: 1, status: "v4_receipt"};
    if (message.op === "save" && message.v === 4) {
      return {
        v: 4,
        status: "saved",
        saved_as: message.mode === "selection" ? "selection" : "link",
        queued_capture: false,
        images_saved: 0,
        images_failed: 0,
      };
    }
    return {v: 1, status: "saved"};
  });
  const trackedConnect = host => {
    portCount++;
    return connectNative(host);
  };
  const prevConnect = globalThis.chrome.runtime.connectNative;
  globalThis.chrome.runtime.connectNative = trackedConnect;
  try {
    const enq = await enqueue([{mode: "selection", url: url(972), text: "Important note text"}]);
    assert.equal(enq.status, "queued");

    await drain(false);
    assert.equal(ports.length, 1);
    assert.equal(ports[0].disconnected, true);
    assert.equal(local.queue.length, 1);
    assert.equal(local.last.status, "retry");

    await drain(true);
    assert.equal(ports.length, 2);
    assert.deepEqual(ports[1].sent.map(m => m.op), ["ping"]);
    assert.equal(ports[1].disconnected, true);
    assert.equal(local.queue.length, 1);
    assert.equal(local.last.status, "retry");

    await drain(true);
    assert.equal(ports.length, 3);
    assert.deepEqual(ports[2].sent.map(m => m.op), ["ping", "capabilities", "save"]);
    assert.equal(ports[2].sent[1].target, "v4_receipt");
    assert.equal(local.queue.length, 0);
    assert.equal(local.last.status, "saved");
  } finally {
    for (const p of ports) p.simulateRemoteDisconnect();
    if (prevConnect === undefined) delete globalThis.chrome.runtime.connectNative;
    else globalThis.chrome.runtime.connectNative = prevConnect;
  }
});
