"""Public status text from X's official embed endpoint, never the surrounding page."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

import httpx
from lxml import etree, html
from pydantic import BaseModel, ValidationError

from siftark.adapters.web.extract import ExtractedArticle
from siftark.adapters.web.fetch import fetch_page
from siftark.extract.result import ExtractResult, RawBlock, finalize_blocks
from siftark.identity.parsers import x_status_url
from siftark.policy.network import FETCH_EXTERNAL, NetworkGuard


class _Embed(BaseModel):
    type: str
    provider_name: str
    url: str
    author_url: str
    html: str


@dataclass(frozen=True)
class PublicPost:
    url: str
    article: ExtractedArticle
    documents: ExtractResult


def _parse_embed_date(text: str) -> str | None:
    cleaned = " ".join((text or "").split())
    if not cleaned:
        return None
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def fetch_public_post(
    url: str, canonical: str, *, guard: NetworkGuard, transport: httpx.BaseTransport | None
) -> PublicPost | None:
    guard.check_url(url, FETCH_EXTERNAL)
    query = urlencode({"url": canonical, "omit_script": "true"})
    reply = fetch_page(
        f"https://publish.x.com/oembed?{query}",
        guard=guard,
        transport=transport,
        max_article_bytes=256 * 1024,
        follow_redirects=False,
    )
    content_type = reply.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if reply.truncated or content_type != "application/json":
        return None
    try:
        data = _Embed.model_validate_json(reply.html)
    except ValidationError:
        return None
    profile = canonical.split("/status/")[0]
    if (
        data.type != "rich"
        or data.provider_name not in ("X", "Twitter")
        or (x_status_url(data.url) or "").lower() != canonical.lower()
        or data.author_url.lower().replace("https://twitter.com/", "https://x.com/")
        != profile.lower()
    ):
        return None

    # The paragraph belongs to the post. The separate footer is attribution,
    # not source prose. Never interpret an author-written URL or Markdown image.
    try:
        tree = html.fromstring(data.html)
    except (etree.ParserError, ValueError):
        return None
    if (
        tree.tag != "blockquote"
        or "twitter-tweet" not in tree.classes
        or [child.tag for child in tree] != ["p", "a"]
        or (x_status_url(tree[1].get("href", "")) or "").lower() != canonical.lower()
    ):
        return None
    paragraph = tree[0]
    if any(el.tag not in ("a", "br", "span") for el in paragraph.iterdescendants()):
        return None
    for br in paragraph.iter("br"):
        br.tail = "\n" + (br.tail or "")
    text = paragraph.text_content().strip()
    prose = re.sub(r"https?://\S+|pic\.twitter\.com/\S+", "", text).strip()
    if not prose:
        # Media-only oEmbed carries no pixel bytes; keep returning None so the
        # job routes to NEEDS_CLIENT (browser clip) per existing contract.
        return None

    published_at = _parse_embed_date(tree[1].text_content())
    author = "@" + profile.rsplit("/", 1)[1]
    headline = " ".join(prose.split())
    article = ExtractedArticle(
        title=f"{author} · {headline[:54]}" + ("…" if len(headline) > 54 else ""),
        author=author,
        published_at=published_at,
        content_html=data.html,
        content_md=text,
        paragraphs=[text],
    )
    blocks, dropped = finalize_blocks(
        [RawBlock(text, "paragraph", meta={"provenance_detail": "x_oembed"})]
    )
    return PublicPost(canonical, article, ExtractResult(blocks, dropped))
