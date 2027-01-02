(() => {
  const posts = globalThis.JianPosts;
  const pending = new Map();

  // A trusted click is necessary but not sufficient. Wait for the same post's
  // rendered state to settle. The page can recycle nodes as the user scrolls.
  function track(card, url) {
    const generation = Symbol();
    pending.set(url, generation);
    const started = performance.now();
    let stableSince = 0;
    let armed;
    chrome.runtime.sendMessage({kind: "arm"}).then(result => {
      armed = result?.ticket ? result : false;
    }).catch(() => { armed = false; });

    function finish() {
      if (pending.get(url) === generation) pending.delete(url);
    }
    function check() {
      if (pending.get(url) !== generation) return;
      const now = performance.now();
      if (armed === false || now - started > 10000) return finish();
      if (!card?.isConnected || posts.urlOf(card) !== url) {
        card = [...document.querySelectorAll(posts.article)].find(item => posts.urlOf(item) === url);
      }
      if (card && posts.button(card, "removeBookmark") && !posts.button(card, "bookmark")) {
        stableSince ||= now;
        if (armed && now - stableSince >= 1800) {
          finish();
          const message = {kind: "bookmark", url, ticket: armed.ticket};
          if (armed.richCapture) {
            const scope = posts.permalink(location.href) === url ? "detail" : "card";
            const snapshot = posts.snapshotOf(card, {scope});
            if (!snapshot) return;
            message.snapshot = snapshot;
          } else if (armed.visibleOnly) {
            message.text = posts.textOf(card);
          }
          chrome.runtime.sendMessage(message).catch(() => {});
          return;
        }
      } else if (stableSince && card && posts.button(card, "bookmark")) {
        return finish();
      } else {
        stableSince = 0;
      }
      setTimeout(check, 125);
    }
    setTimeout(check, 50);
  }

  document.addEventListener("click", event => {
    if (!event.isTrusted || event.button !== 0 || !(event.target instanceof Element)) return;
    const button = event.target.closest('[data-testid="bookmark"],[data-testid="removeBookmark"]');
    const card = button?.closest(posts.article);
    if (!card || posts.button(card, button.dataset.testid) !== button) return;
    const url = posts.urlOf(card);
    if (!url) return;
    if (button.dataset.testid === "removeBookmark") pending.delete(url);
    else track(card, url);
  }, true);

  // X is a single-page app. Observe route changes without intercepting page traffic.
  // Catch up once per visit, on two matching snapshots of user-loaded bookmarks.
  // No scrolling, tab creation, background navigation or private X APIs.
  let visit = 0;
  let timer;
  function watchBookmarks() {
    const myVisit = ++visit;
    clearTimeout(timer);
    const route = posts.bookmarkRoute(location.href);
    const detail = posts.permalink(location.href);
    if ((!route && !detail) || document.hidden) return;
    const page = location.href;
    const active = () => myVisit === visit && !document.hidden && location.href === page;
    const started = performance.now();
    // Some saved X Articles have a cover but no text on the bookmarks page.
    // Fill only the exact missing item when the user opens it in this session.
    if (detail) {
      timer = setTimeout(async () => {
        if (!active()) return;
        const setting = await chrome.runtime.sendMessage({kind: "arm", detail}).catch(() => null);
        if (!active() || !setting?.ticket || !setting.catchUp ||
            (!setting.richCapture && !setting.visibleOnly)) return;
        let previous = "";
        function read() {
          if (!active() || performance.now() - started > 20000) return;
          const card = [...document.querySelectorAll(posts.article)].find(c => posts.urlOf(c) === detail);
          if (setting.richCapture) {
            const snapshot = card && posts.button(card, "removeBookmark") && !posts.button(card, "bookmark")
              ? posts.snapshotOf(card, {scope: "detail"}) : null;
            const sig = snapshot ? JSON.stringify([
              snapshot.main.text,
              snapshot.main.expanded,
              snapshot.quote?.url || "",
              snapshot.quote?.id || "",
              snapshot.quote?.text || "",
              snapshot.replies.map(r => [r.id, r.text]),
              snapshot.comments.map(c => [c.id, c.text]),
              snapshot.media.map(m => [m.owner, m.role, m.url]),
              snapshot.has_video,
            ]) : "";
            if (snapshot && sig && sig === previous) {
              chrome.runtime.sendMessage({
                kind: "bookmark", url: detail, snapshot, detailEnrich: true, ticket: setting.ticket
              }).catch(() => {});
              return;
            }
            previous = sig;
          } else {
            const text = card && posts.button(card, "removeBookmark") && !posts.button(card, "bookmark")
              ? posts.textOf(card) : "";
            if (text && text === previous) {
              chrome.runtime.sendMessage({
                kind: "bookmark", url: detail, text, detailEnrich: true, ticket: setting.ticket
              }).catch(() => {});
              return;
            }
            previous = text;
          }
          timer = setTimeout(read, 1450);
        }
        read();
      }, 1250);
      return;
    }
    async function sample() {
      if (!active() || performance.now() - started > 20000) return;
      const setting = await chrome.runtime.sendMessage({kind: "arm"}).catch(() => null);
      if (!active() || !setting?.ticket || !setting.catchUp) return;
      const urls = posts.loadedBookmarks({idsOnly: true}).map(p => p.url);
      if (!urls.length) {
        timer = setTimeout(sample, 1000);
        return;
      }
      timer = setTimeout(() => {
        if (!active()) return;
        const picked = posts.loadedBookmarks({
          urls,
          visibleOnly: Boolean(setting.visibleOnly || setting.richCapture),
          rich: Boolean(setting.richCapture),
        });
        if (picked.length) {
          chrome.runtime.sendMessage({kind: "catchUp", route, picked, ticket: setting.ticket,
            visibleOnly: Boolean(setting.visibleOnly), rich: Boolean(setting.richCapture)})
            .catch(() => {});
        }
      }, 1450);
    }
    timer = setTimeout(sample, 950);
  }
  window.navigation?.addEventListener("currententrychange", watchBookmarks);
  window.addEventListener("pageshow", watchBookmarks);
  document.addEventListener("visibilitychange", watchBookmarks);

  chrome.runtime.onMessage.addListener((message, sender, reply) => {
    const isExtensionOrigin = sender.id === chrome.runtime.id && !sender.tab && (
      sender.url === chrome.runtime.getURL("popup.html") ||
      sender.url === chrome.runtime.getURL("background.js") ||
      sender.url === undefined
    );
    if (!isExtensionOrigin) return;
    if (message.kind === "refreshWatch") {
      watchBookmarks();
      reply(true);
    }
    if (message.kind === "onBookmarks") reply(posts.onBookmarks());
    if (message.kind === "scan") reply(posts.loadedBookmarks());
    if (message.kind === "picked") reply(posts.loadedBookmarks(message));
    if (message.kind === "postText") {
      const url = posts.permalink(location.href);
      const card = url && [...document.querySelectorAll(posts.article)]
        .find(item => posts.urlOf(item) === url);
      reply({url, text: card ? posts.textOf(card) : ""});
    }
    if (message.kind === "postSnapshot") {
      const url = posts.permalink(location.href);
      const card = url && [...document.querySelectorAll(posts.article)]
        .find(item => posts.urlOf(item) === url);
      reply({url, snapshot: card ? posts.snapshotOf(card, {scope: "detail"}) : null});
    }
  });
})();
