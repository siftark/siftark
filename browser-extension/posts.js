// Shared in the extension's isolated world, the popup and the worker.
// No page messaging, cookies, Twitter endpoints or DOM writes.
globalThis.JianPosts = (() => {
  const article = 'article[data-testid="tweet"]';
  const quoted = '[data-testid="quoteTweet"],[data-testid="card.wrapper"],[role="link"]:not(a)';
  const X_HOSTS = new Set([
    "x.com", "www.x.com", "mobile.x.com", "pro.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com",
  ]);
  function isXHost(hostname) {
    return typeof hostname === "string" && X_HOSTS.has(hostname.toLowerCase().replace(/\.$/, ""));
  }

  const status = /^\/(?:(i\/web)|([A-Za-z0-9_]{1,15}))\/status\/([1-9][0-9]{0,19})(?:\/(?:photo|video)\/[1-9][0-9]*)?\/?$/;
  function permalink(input) {
    try {
      const url = new URL(input, "https://x.com");
      if (url.protocol !== "https:" || !isXHost(url.hostname) ||
          url.username || url.password || (url.port && url.port !== "443")) return "";
      const match = status.exec(url.pathname);
      if (!match) return "";
      const handle = match[1] ? "i" : match[2];
      return "https://x.com/" + handle + "/status/" + match[3];
    } catch { return ""; }
  }

  function belongs(node, card) {
    const quote = node.closest(quoted);
    return node.closest(article) === card && (!quote || !card.contains(quote));
  }

  function urlOf(card) {
    // A repost can contain other permalinks. The timestamp belongs to its owner.
    const urls = new Set();
    for (const time of card.querySelectorAll("a[href] time")) {
      if (!belongs(time, card)) continue;
      const url = permalink(time.closest("a").href);
      if (url) urls.add(url);
    }
    return urls.size === 1 ? [...urls][0] : "";
  }

  function button(card, id) {
    return [...card.querySelectorAll('[data-testid="' + id + '"]')]
      .find(el => belongs(el, card) && el.matches("button, [role=button]"));
  }

  function ownsText(card, node) {
    return belongs(node, card) && node.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
  }

  const readView = '[data-testid="twitterArticleReadView"]';
  const richText = '[data-testid="twitterArticleRichTextView"]';
  const longform = '[data-testid="longformRichTextComponent"]';

  // An X Article preview is not the source. Only read the expanded article
  // in this post, preserving its paragraphs and excluding embedded posts.
  function articleTextOf(card, view) {
    const own = el => ownsText(card, el) && el.closest(readView) === view;
    const title = [...view.querySelectorAll('[data-testid="twitter-article-title"]')].find(own);
    const container = [...view.querySelectorAll(richText)].find(own);
    if (!container) return "";
    const body = [...container.querySelectorAll(longform)].find(el => own(el) &&
      el.closest(richText) === container && !el.parentElement.closest(longform));
    if (!body) return "";
    const paragraphs = [];
    for (const block of body.querySelectorAll('[data-block="true"]')) {
      if (block.closest(longform) !== body || !own(block) ||
          block.parentElement.closest('[data-block="true"]')) continue;
      const line = visibleText(block);
      if (line) paragraphs.push(line);
    }
    if (!paragraphs.length) return "";
    const heading = title && visibleText(title);
    if (heading && heading !== paragraphs[0]) paragraphs.unshift(heading);
    return paragraphs.join("\n\n");
  }

  function textOf(card) {
    const view = [...card.querySelectorAll(readView)].find(el => ownsText(card, el));
    if (view) return articleTextOf(card, view);
    const text = [...card.querySelectorAll('[data-testid="tweetText"]')]
      .find(el => ownsText(card, el));
    return text ? visibleText(text) : "";
  }

  function visibleText(text) {
    // X renders some emoji as inline images. Keep their Unicode alt text only.
    // Filter hidden descendants and interactive chrome before assembling the text.
    const parts = [];
    function walk(node) {
      if (node.nodeType === Node.TEXT_NODE) {
        parts.push(node.data);
        return;
      }
      if (!(node instanceof HTMLElement) || node.matches(quoted) || node.matches(article) ||
          node.matches(readView) || node.matches(longform) ||
          node.matches("button,script,style,form,textarea,input,select,[hidden],[aria-hidden=true]," +
            "[data-testid=User-Name],[data-testid=UserName]," +
            "[role=button],[contenteditable=true],[data-testid=tweet-text-show-more-link]")) return;
      const style = getComputedStyle(node);
      if (style.display === "none" || style.visibility !== "visible" ||
          style.opacity === "0" || style.contentVisibility === "hidden") return;
      if (node.tagName === "BR") parts.push("\n");
      else if (node.tagName === "IMG") {
        if (node.alt.length <= 32 && /\p{Extended_Pictographic}|\p{Regional_Indicator}/u.test(node.alt)) {
          parts.push(node.alt);
        }
      } else {
        for (const child of node.childNodes) walk(child);
      }
    }
    walk(text);
    return parts.join("").trim();
  }

  // /i/history is shared by several X views. A URL alone cannot authorize a scan.
  function bookmarkRoute(href) {
    try {
      const url = new URL(href);
      if (url.protocol !== "https:" || !isXHost(url.hostname) ||
          url.username || url.password || (url.port && url.port !== "443")) return "";
      if (/^\/i\/bookmarks(?:\/\d+)?\/?$/.test(url.pathname)) return "bookmarks";
      return /^\/i\/history\/?$/.test(url.pathname) ? "history" : "";
    } catch { return ""; }
  }

  const BOOKMARK_LABEL_RE = /^(书签|書籤|Bookmarks|ブックマーク|북마크|Signets|Marcadores|Lesezeichen|Segnalibri|Favoritos|Закладки|Yer işaretleri|Penanda|Markah|Đánh dấu|บุ๊กมาร์ก|बुकमार्क|الإشارات المرجعية|סימניות|Zakładki|Bladwijzers|Bokmärken|Bogmærker|Kirjanmerkit|Σελιδοδείκτες)$/i;
  function onBookmarks() {
    const route = bookmarkRoute(location.href);
    if (route !== "history") return route === "bookmarks";
    const tab = document.querySelector('[role="tablist"] a[role="tab"][aria-selected="true"]');
    if (!tab) return false;
    const tabRoute = bookmarkRoute(tab.href || "about:blank");
    if (tabRoute !== "history" && tabRoute !== "bookmarks") return false;
    const textLabel = (tab.textContent || "").trim();
    const ariaLabel = (tab.getAttribute("aria-label") || "").trim();
    const matchedLabel = BOOKMARK_LABEL_RE.test(textLabel)
      ? textLabel
      : (BOOKMARK_LABEL_RE.test(ariaLabel) ? ariaLabel : "");
    if (!matchedLabel) {
      return tabRoute === "bookmarks" || tab.getAttribute("data-testid") === "bookmarks";
    }
    return [...document.querySelectorAll('h1[role="heading"]')].some(heading => {
      if (heading.closest('article, aside, [hidden], [aria-hidden="true"]')) return false;
      const hText = (heading.textContent || "").trim();
      const hAria = (heading.getAttribute("aria-label") || "").trim();
      return hText === matchedLabel || hAria === matchedLabel ||
        BOOKMARK_LABEL_RE.test(hText) || BOOKMARK_LABEL_RE.test(hAria);
    });
  }

  const tweetIdRe = /^[1-9][0-9]{0,19}$/;
  const handleRe = /^[A-Za-z0-9_]{1,15}$/;
  const mediaPrefixes = ["/media/", "/card_img/", "/ext_tw_video_thumb/",
    "/amplify_video_thumb/", "/tweet_video_thumb/", "/profile_images/"];

  function allowedMediaUrl(raw, {avatar = false} = {}) {
    try {
      const u = new URL(raw);
      if (u.protocol !== "https:" || u.hostname !== "pbs.twimg.com" ||
          u.username || u.password || (u.port && u.port !== "443") ||
          u.pathname.includes("..") || u.pathname.includes("\\")) return "";
      const ok = avatar
        ? u.pathname.startsWith("/profile_images/")
        : mediaPrefixes.slice(0, 5).some(p => u.pathname.startsWith(p));
      return ok ? u.href : "";
    } catch { return ""; }
  }

  function authorInfo(container, card) {
    let handle = "";
    let authorName = "";
    const userNode = [...container.querySelectorAll('[data-testid="User-Name"],[data-testid="UserName"]')]
      .find(el => container === card ? belongs(el, card) : el.closest(article) === card);
    if (userNode) {
      for (const a of userNode.querySelectorAll("a[href]")) {
        const m = /^\/([A-Za-z0-9_]{1,15})\/?$/.exec(new URL(a.href, "https://x.com").pathname);
        if (m && !["home", "explore", "notifications", "messages", "i", "search"].includes(m[1].toLowerCase())) {
          handle = m[1];
          break;
        }
      }
      const span = userNode.querySelector("span");
      if (span) authorName = (span.textContent || "").trim().slice(0, 120);
    }
    return {handle, authorName};
  }

  function isVisibleNode(node) {
    return Boolean(node && node.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}));
  }

  function findQuoteElement(card) {
    return [...card.querySelectorAll('[data-testid="quoteTweet"]')].find(el => el.closest(article) === card)
      || [...card.querySelectorAll('[role="link"]:not(a)')].find(el =>
        el.closest(article) === card &&
        el.querySelector('[data-testid="User-Name"],[data-testid="UserName"]') &&
        el.querySelector('[data-testid="tweetText"], [data-testid="tweetPhoto"] img[src]'))
      || null;
  }

  function parseQuote(card) {
    const q = findQuoteElement(card);
    if (!q || !isVisibleNode(q)) return null;
    const textEl = q.querySelector('[data-testid="tweetText"]');
    const rawText = textEl ? visibleText(textEl) : "";
    const photos = [];
    for (const img of q.querySelectorAll('[data-testid="tweetPhoto"] img[src]')) {
      if (!isVisibleNode(img)) continue;
      const src = allowedMediaUrl(img.src);
      if (src) photos.push(src);
    }
    const text = rawText || (photos.length ? "[图片]" : "");
    if (!text) return null;
    let url = "";
    let id = "";
    let urlHandle = "";
    for (const time of q.querySelectorAll("a[href] time")) {
      const candidate = permalink(time.closest("a")?.href || "");
      if (candidate) {
        url = candidate;
        const qParts = candidate.split("/");
        urlHandle = qParts[3] || "";
        id = qParts[5] || "";
        break;
      }
    }
    const {handle: domHandle, authorName} = authorInfo(q, card);
    const handle = handleRe.test(urlHandle) ? urlHandle : (handleRe.test(domHandle) ? domHandle : "");
    const truncated = text.length > 30000;
    return {
      quote: {id: tweetIdRe.test(id) ? id : "", url, handle: handleRe.test(handle) ? handle : "", author_name: authorName, text: text.slice(0, 30000)},
      photos,
      truncated,
    };
  }

  function mediaFromCard(card, owner, quoteEl) {
    const items = [];
    const seen = new Set();
    let hasVideo = false;
    function push(url, role) {
      if (!url || seen.has(url)) return;
      seen.add(url);
      items.push({owner, role, url});
    }
    const inQuote = el => quoteEl && quoteEl.contains(el);
    for (const img of card.querySelectorAll('[data-testid="tweetPhoto"] img[src], [data-testid="twitterArticleReadView"] img[src]')) {
      if (img.closest(article) !== card || inQuote(img) || !isVisibleNode(img)) continue;
      if (img.closest('[data-testid="Tweet-User-Avatar"]')) continue;
      const src = allowedMediaUrl(img.src);
      push(src, "photo");
    }
    for (const vp of card.querySelectorAll('[data-testid="videoPlayer"], [data-testid="previewInterstitial"]')) {
      if (vp.closest(article) !== card || inQuote(vp) || !isVisibleNode(vp)) continue;
      hasVideo = true;
      const video = vp.querySelector("video[poster]");
      if (video) push(allowedMediaUrl(video.getAttribute("poster") || ""), "video_poster");
      const posterImg = vp.querySelector("img[src]");
      if (posterImg && isVisibleNode(posterImg)) push(allowedMediaUrl(posterImg.src), "video_poster");
    }
    return {items, hasVideo};
  }

  function avatarFromCard(card) {
    const img = [...card.querySelectorAll('[data-testid="Tweet-User-Avatar"] img[src]')]
      .find(el => belongs(el, card) && isVisibleNode(el));
    return img ? allowedMediaUrl(img.src, {avatar: true}) : "";
  }

  function isThreadStop(node) {
    if (!node) return false;
    const stopRe = /^(Discover more|发现更多|More replies|更多回复|Show probable spam|显示可能垃圾内容|Show additional replies|显示更多回复)$/i;
    if (!node.querySelector?.(article)) {
      if (node.closest?.("button, [role=button], a, article")) return false;
      return stopRe.test((node.textContent || "").trim());
    }
    for (const el of node.querySelectorAll('[role="heading"], h2, h3')) {
      if (el.closest(article) || el.closest("button, [role=button], a")) continue;
      if (stopRe.test((el.textContent || "").trim())) return true;
    }
    return false;
  }

  function snapshotOf(card, {scope = "card"} = {}) {
    const url = urlOf(card);
    if (!url) return null;
    const id = url.split("/").pop();
    const parts = url.split("/");
    const urlHandle = parts[3] || "";
    const {handle: domHandle, authorName} = authorInfo(card, card);
    const handle = handleRe.test(urlHandle) ? urlHandle : (handleRe.test(domHandle) ? domHandle : "");
    if (!handle || !tweetIdRe.test(id)) return null;
    const expanded = !button(card, "tweet-text-show-more-link");
    const mainText = textOf(card);
    const quoteEl = findQuoteElement(card);
    const parsedQuote = parseQuote(card);
    const mainMedia = mediaFromCard(card, id, quoteEl);
    let hasVideo = mainMedia.hasVideo;
    const media = [];
    let truncated = mainText.length > 120000 || Boolean(parsedQuote?.truncated);
    const pushMedia = (owner, role, mUrl) => {
      if (!mUrl) return;
      if (media.length >= 24) { truncated = true; return; }
      if (media.some(m => m.url === mUrl && m.role === role)) return;
      media.push({owner, role, ordinal: media.length + 1, url: mUrl});
    };
    const avatar = avatarFromCard(card);
    if (avatar) pushMedia(id, "avatar", avatar);
    for (const item of mainMedia.items) pushMedia(item.owner, item.role, item.url);
    if (parsedQuote && parsedQuote.quote.id && parsedQuote.quote.id !== id) {
      for (const p of parsedQuote.photos) pushMedia(parsedQuote.quote.id, "photo", p);
    }

    const replies = [];
    const comments = [];
    const useDetail = scope === "detail" && permalink(location.href) === url;
    if (useDetail) {
      const column = document.querySelector('[data-testid="primaryColumn"]') || document;
      const startCell = card.closest('[data-testid="cellInnerDiv"]');
      const seen = new Set([id]);
      const isNestedArticle = el => el === card || card.contains(el) || Boolean(el.parentElement?.closest(article));
      let candidates = [];
      if (startCell && startCell.parentElement) {
        let sibling = startCell.nextElementSibling;
        while (sibling) {
          if (isThreadStop(sibling)) break;
          for (const other of sibling.querySelectorAll(article)) {
            if (!isNestedArticle(other)) candidates.push(other);
          }
          sibling = sibling.nextElementSibling;
        }
      } else {
        const walker = document.createTreeWalker(column, NodeFilter.SHOW_ELEMENT);
        let seenMain = false;
        let node = walker.nextNode();
        while (node) {
          if (node === card) {
            seenMain = true;
          } else if (seenMain && !card.contains(node) &&
                     !node.closest('aside,[role="complementary"],[data-testid="sidebarColumn"]')) {
            if (node.matches(article)) {
              if (!node.parentElement?.closest(article)) candidates.push(node);
            } else if (!node.closest(article) && !node.querySelector(article) && isThreadStop(node)) {
              break;
            }
          }
          node = walker.nextNode();
        }
      }
      for (const other of candidates) {
        if (other.closest('aside,[role="complementary"],[data-testid="sidebarColumn"]')) continue;
        if (!isVisibleNode(other)) continue;
        const rUrl = urlOf(other);
        if (!rUrl) continue;
        const rId = rUrl.split("/").pop();
        if (seen.has(rId) || !tweetIdRe.test(rId)) continue;
        const rHandle = rUrl.split("/")[3] || "";
        const {authorName: rName} = authorInfo(other, other);
        const rText = textOf(other);
        if (!rText || !handleRe.test(rHandle)) continue;
        seen.add(rId);
        if (rHandle.toLowerCase() === handle.toLowerCase()) {
          if (replies.length >= 40) { truncated = true; continue; }
          if (rText.length > 12000) truncated = true;
          replies.push({id: rId, url: rUrl, handle: rHandle, author_name: rName, text: rText.slice(0, 12000)});
          const rq = other.querySelector('[data-testid="quoteTweet"]');
          const rm = mediaFromCard(other, rId, rq && rq.closest(article) === other ? rq : null);
          hasVideo ||= rm.hasVideo;
          for (const item of rm.items.slice(0, 4)) pushMedia(item.owner, item.role, item.url);
        } else {
          if (comments.length >= 60) { truncated = true; continue; }
          if (rText.length > 6000) truncated = true;
          comments.push({id: rId, url: rUrl, handle: rHandle, author_name: rName, text: rText.slice(0, 6000)});
        }
      }
    }

    return {
      url,
      scope: useDetail ? "detail" : "card",
      main: {id, handle, author_name: authorName, text: mainText.slice(0, 120000), expanded},
      ...(parsedQuote ? {quote: parsedQuote.quote} : {}),
      replies,
      comments,
      media,
      has_video: hasVideo,
      truncated,
    };
  }

  function loadedBookmarks(pick) {
    if (!onBookmarks()) return [];
    const offset = Number.isInteger(pick?.offset) && pick.offset > 0 ? pick.offset : 0;
    const hasExplicitUrls = Array.isArray(pick?.urls) && pick.urls.length > 0;
    const limit = Number.isInteger(pick?.limit) && pick.limit > 0
      ? Math.min(200, pick.limit)
      : (hasExplicitUrls ? pick.urls.length : (pick?.idsOnly ? 20 : 100));
    const targetEnd = offset + limit;
    const posts = new Map();
    for (const card of document.querySelectorAll(article)) {
      if (card.closest('aside,[role="complementary"],[data-testid="sidebarColumn"]') ||
          !card.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) ||
          !button(card, "removeBookmark") || button(card, "bookmark")) continue;
      const url = urlOf(card);
      if (!url) continue;
      if (!pick || pick.idsOnly || pick.urls === undefined) {
        if (pick?.idsOnly) posts.set(url, {url});
        else posts.set(url, {url, preview: textOf(card).slice(0, 84)});
      } else if (pick.urls.includes(url)) {
        if (pick.rich) {
          const snapshot = snapshotOf(card, {scope: "card"});
          posts.set(url, snapshot ? {url, snapshot} : {url, text: pick.visibleOnly ? textOf(card) : ""});
        } else {
          posts.set(url, {url, text: pick.visibleOnly ? textOf(card) : ""});
        }
      }
      if (!hasExplicitUrls && posts.size >= targetEnd) break;
    }
    const items = [...posts.values()];
    return hasExplicitUrls ? items : items.slice(offset, targetEnd);
  }
  return { article, isXHost, permalink, urlOf, button, ownsText, textOf, snapshotOf, bookmarkRoute, onBookmarks, loadedBookmarks };
})();
