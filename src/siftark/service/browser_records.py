"""Pure browser clip inputs and active inbox projection, independent of writer and agents."""

from __future__ import annotations

import base64
import binascii
import json
import re
import sqlite3
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from siftark.export.public_text import contains_credentials, url_has_credentials
from siftark.export.redact import redact_credentials
from siftark.identity.parsers import x_status_url
from siftark.identity.public import public_link

CLIP_TAG = "浏览器剪藏"
BOOKMARK_TAG = "X 书签"
BOOKMARKS = ("bookmark", "bookmark_visible", "bookmark_rich")
POSTS = (*BOOKMARKS, "post", "post_visible", "post_rich")
RICH_MODES = ("bookmark_rich", "post_rich")

_TWEET_ID_RE = re.compile(r"^[1-9][0-9]{0,19}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_CODE_LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_+#.-]{1,24}$")
_ALLOWED_X_MEDIA_PREFIXES = (
    "/media/",
    "/card_img/",
    "/ext_tw_video_thumb/",
    "/amplify_video_thumb/",
    "/tweet_video_thumb/",
    "/profile_images/",
)


def _parse_x_status(url: str) -> tuple[str, str, str] | None:
    """Return ``(canonical_url, handle, post_id)`` for a valid X status permalink."""
    canonical = x_status_url(url)
    if not canonical:
        return None
    handle, post_id = canonical.removeprefix("https://x.com/").split("/status/")
    return canonical, handle, post_id


def is_allowed_x_media_url(url: str) -> bool:
    """Allow only official static HTTPS image paths on pbs.twimg.com without credentials."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        return False
    if "\x00" in url or any(ch.isspace() for ch in url):
        return False
    if not public_link(url) or url_has_credentials(url):
        return False
    try:
        parts = urlsplit(url)
        if (
            parts.scheme.lower() != "https"
            or (parts.hostname or "").lower() != "pbs.twimg.com"
            or parts.username is not None
            or parts.password is not None
            or parts.port not in (None, 443)
        ):
            return False
    except ValueError:
        return False
    if ".." in parts.path or "\\" in parts.path:
        return False
    return parts.path.startswith(_ALLOWED_X_MEDIA_PREFIXES)


class Clip(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    v: Literal[1]
    op: Literal["save"]
    mode: Literal[
        "bookmark", "bookmark_visible", "post", "post_visible", "page", "selection", "link"
    ]
    url: str = Field(min_length=1, max_length=4096)
    title: str = Field(default="", max_length=300)
    text: str = Field(default="", max_length=120_000)
    note: str = Field(default="", max_length=2000)
    tags: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list, max_length=5
    )

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if not public_link(self.url) or contains_credentials(self.url):
            raise ValueError("public link required")
        if self.mode in POSTS and not x_status_url(self.url):
            raise ValueError("X permalink required")
        if self.mode in BOOKMARKS and (self.note or self.title or self.tags):
            raise ValueError("unexpected bookmark metadata")
        if self.mode != "bookmark_visible" and (
            (self.mode in ("page", "selection", "post_visible")) != bool(self.text)
        ):
            raise ValueError("invalid text mode")
        if self.mode == "selection" and len(self.text) > 8000:
            raise ValueError("selection too long")
        for value in (self.title, self.text, self.note, *self.tags):
            if "\x00" in value or contains_credentials(value):
                raise ValueError("unsafe text")
        return self


def _check_safe_text(*values: str) -> None:
    for value in values:
        if "\x00" in value or contains_credentials(value):
            raise ValueError("unsafe text")


class XMainPart(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=_TWEET_ID_RE.pattern)
    handle: str = Field(pattern=_HANDLE_RE.pattern)
    author_name: str = Field(default="", max_length=120)
    text: str = Field(default="", max_length=120_000)
    expanded: bool = True

    @model_validator(mode="after")
    def validate_fields(self) -> Self:
        _check_safe_text(self.handle, self.author_name, self.text)
        return self


class XQuotedPart(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    id: str = Field(default="", max_length=20)
    url: str = Field(default="", max_length=4096)
    handle: str = Field(default="", max_length=32)
    author_name: str = Field(default="", max_length=120)
    text: str = Field(min_length=1, max_length=30_000)

    @model_validator(mode="after")
    def validate_fields(self) -> Self:
        if self.id and not _TWEET_ID_RE.fullmatch(self.id):
            raise ValueError("invalid quote id")
        if self.url:
            parsed = _parse_x_status(self.url)
            if not parsed:
                raise ValueError("invalid quote permalink")
            _, url_handle, url_id = parsed
            if self.id != url_id:
                raise ValueError("quote id mismatch")
            if self.handle and url_handle.lower() != self.handle.lstrip("@").lower():
                raise ValueError("quote handle mismatch")
        elif self.id:
            raise ValueError("quote permalink required for quote id")
        if self.handle and not _HANDLE_RE.fullmatch(self.handle.lstrip("@")):
            raise ValueError("invalid quote handle")
        _check_safe_text(self.url, self.handle, self.author_name, self.text)
        return self


class XReplyItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=_TWEET_ID_RE.pattern)
    url: str = Field(min_length=1, max_length=4096)
    handle: str = Field(pattern=_HANDLE_RE.pattern)
    author_name: str = Field(default="", max_length=120)
    text: str = Field(min_length=1, max_length=12_000)

    @model_validator(mode="after")
    def validate_fields(self) -> Self:
        parsed = _parse_x_status(self.url)
        if not parsed or parsed[2] != self.id or parsed[1].lower() != self.handle.lower():
            raise ValueError("reply permalink mismatch")
        _check_safe_text(self.url, self.handle, self.author_name, self.text)
        return self


class XCommentItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=_TWEET_ID_RE.pattern)
    url: str = Field(min_length=1, max_length=4096)
    handle: str = Field(pattern=_HANDLE_RE.pattern)
    author_name: str = Field(default="", max_length=120)
    text: str = Field(min_length=1, max_length=6_000)

    @model_validator(mode="after")
    def validate_fields(self) -> Self:
        parsed = _parse_x_status(self.url)
        if not parsed or parsed[2] != self.id or parsed[1].lower() != self.handle.lower():
            raise ValueError("comment permalink mismatch")
        _check_safe_text(self.url, self.handle, self.author_name, self.text)
        return self


class XMediaCandidate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    owner: str = Field(pattern=_TWEET_ID_RE.pattern)
    role: Literal["photo", "video_poster", "avatar"]
    ordinal: int = Field(ge=1, le=24)
    url: str = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def validate_fields(self) -> Self:
        if not is_allowed_x_media_url(self.url):
            raise ValueError("disallowed x media url")
        if self.role == "avatar" and not urlsplit(self.url).path.startswith("/profile_images/"):
            raise ValueError("invalid avatar path")
        if self.role != "avatar" and urlsplit(self.url).path.startswith("/profile_images/"):
            raise ValueError("avatar path cannot be content media")
        return self


class RichXClip(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    v: Literal[2]
    op: Literal["save"]
    mode: Literal["bookmark_rich", "post_rich"]
    url: str = Field(min_length=1, max_length=4096)
    scope: Literal["card", "detail"]
    main: XMainPart
    quote: XQuotedPart | None = None
    replies: list[XReplyItem] = Field(default_factory=list, max_length=40)
    comments: list[XCommentItem] = Field(default_factory=list, max_length=60)
    media: list[XMediaCandidate] = Field(default_factory=list, max_length=24)
    has_video: bool = False
    truncated: bool = False
    note: str = Field(default="", max_length=2000)
    tags: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list, max_length=5
    )

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        parsed = _parse_x_status(self.url)
        if not parsed or contains_credentials(self.url):
            raise ValueError("X permalink required")
        _, url_handle, url_id = parsed
        if url_id != self.main.id:
            raise ValueError("main id does not match permalink")
        if url_handle.lower() != self.main.handle.lower():
            raise ValueError("main handle does not match permalink")
        if self.mode == "bookmark_rich" and (self.note or self.tags):
            raise ValueError("unexpected bookmark metadata")
        _check_safe_text(self.url, self.note, *self.tags)

        reply_ids: set[str] = set()
        for reply in self.replies:
            if reply.handle.lower() != self.main.handle.lower():
                raise ValueError("reply author mismatch")
            if reply.id == self.main.id or reply.id in reply_ids:
                raise ValueError("duplicate reply id")
            reply_ids.add(reply.id)

        comment_ids: set[str] = set()
        for comment in self.comments:
            if comment.id == self.main.id or comment.id in reply_ids or comment.id in comment_ids:
                raise ValueError("duplicate comment id")
            comment_ids.add(comment.id)

        valid_owners = {self.main.id, *reply_ids}
        if self.quote:
            if self.quote.id == self.main.id:
                raise ValueError("self-quoting loop rejected")
            if self.quote.url:
                q_parsed = _parse_x_status(self.quote.url)
                if not q_parsed or q_parsed[2] == self.main.id:
                    raise ValueError("self-quoting loop rejected")
            if self.quote.id:
                valid_owners.add(self.quote.id)
        avatar_count = 0
        for item in self.media:
            if item.role == "avatar":
                avatar_count += 1
                if item.owner != self.main.id or avatar_count > 1:
                    raise ValueError("invalid avatar owner or count")
            elif item.owner not in valid_owners:
                raise ValueError("invalid media owner")

        has_non_avatar_media = any(item.role != "avatar" for item in self.media)
        if self.mode == "post_rich" and not (
            self.main.text or self.quote or has_non_avatar_media or self.has_video
        ):
            raise ValueError("empty post_rich payload")
        return self


MAX_V3_CHARTS = 6
MAX_V3_REMOTE_IMAGES = 48
MAX_V3_RAW_PNG_TOTAL = 288 * 1024


def canonicalize_clip_url(url: str) -> str:
    """Delegate platform-specific clip URL canonicalization to installed plugins."""
    if not isinstance(url, str) or not url:
        return url
    import logging

    from siftark.plugins import iter_platform_plugins

    log = logging.getLogger(__name__)
    for plugin in iter_platform_plugins():
        if plugin.canonicalize_clip_url is not None:
            try:
                cand = plugin.canonicalize_clip_url(url)
            except Exception:
                log.warning(
                    "Plugin %r canonicalize_clip_url raised; skipping",
                    plugin.id,
                    exc_info=True,
                )
                continue
            if isinstance(cand, str) and cand:
                return cand
    return url


class PageTextBlock(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    type: Literal["heading", "paragraph", "quote", "code", "list_item", "table_row", "table"]
    text: str = Field(min_length=1, max_length=16_000)
    level: int | None = Field(default=None, ge=1, le=6)
    language: str | None = Field(default=None, max_length=24)

    @model_validator(mode="after")
    def validate_text(self) -> Self:
        _check_safe_text(self.text)
        if self.type != "heading" and self.level is not None:
            raise ValueError("level only allowed on heading")
        if self.language == "":
            self.language = None
        if self.language is not None:
            if self.type != "code":
                raise ValueError("language only allowed on code")
            if not _CODE_LANGUAGE_RE.fullmatch(self.language):
                raise ValueError("invalid code language")
            self.language = self.language.lower()
        return self


class PageFigureBlock(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    type: Literal["figure"]
    ref: int = Field(ge=1, le=64)
    alt: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def validate_alt(self) -> Self:
        _check_safe_text(self.alt)
        return self


class PageRemoteImage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    ordinal: int = Field(ge=1, le=64)
    role: Literal["remote_image"]
    url: str = Field(min_length=1, max_length=2048)
    alt: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def validate_url(self) -> Self:
        if not public_link(self.url) or url_has_credentials(self.url):
            raise ValueError("unsafe remote image url")
        _check_safe_text(self.alt)
        return self


class PageInlineChart(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    ordinal: int = Field(ge=1, le=64)
    role: Literal["chart"]
    png_b64: str = Field(min_length=4, max_length=400_000)
    alt: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def validate_b64(self) -> Self:
        try:
            raw = base64.b64decode(self.png_b64, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("invalid chart base64") from None
        if not raw or len(raw) > MAX_V3_RAW_PNG_TOTAL:
            raise ValueError("invalid chart size")
        _check_safe_text(self.alt)
        return self


class PageChartUnavailable(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    ordinal: int = Field(ge=1, le=64)
    reason: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_:-]+$")


class PageCommentItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=64)
    author_name: str = Field(default="用户", max_length=120)
    handle: str = Field(default="", max_length=64)
    url: str = Field(default="", max_length=2048)
    text: str = Field(min_length=1, max_length=6000)

    @model_validator(mode="after")
    def validate_comment(self) -> Self:
        _check_safe_text(self.id, self.author_name, self.handle, self.url, self.text)
        if self.url and (not public_link(self.url) or url_has_credentials(self.url)):
            raise ValueError("unsafe comment url")
        if not self.author_name:
            self.author_name = f"@{self.handle}" if self.handle else "用户"
        return self


class RichPageClip(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    v: Literal[3]
    op: Literal["save"]
    mode: Literal["page_rich"]
    url: str = Field(min_length=1, max_length=4096)
    title: str = Field(default="", max_length=300)
    author: str = Field(default="", max_length=120)
    published_at: str = Field(default="", max_length=64)
    blocks: list[Annotated[PageTextBlock | PageFigureBlock, Field(discriminator="type")]] = Field(
        default_factory=list, max_length=600
    )
    media: list[Annotated[PageRemoteImage | PageInlineChart, Field(discriminator="role")]] = Field(
        default_factory=list, max_length=64
    )
    comments: list[PageCommentItem] = Field(default_factory=list, max_length=60)
    has_video: bool = False
    unavailable: list[PageChartUnavailable] = Field(default_factory=list, max_length=128)
    truncated: bool = False
    note: str = Field(default="", max_length=2000)
    tags: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list, max_length=5
    )

    @model_validator(mode="before")
    @classmethod
    def _normalize_rich_page_inputs(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        raw_truncated = data.get("truncated", False)
        truncated = raw_truncated is True
        truncated_valid = "truncated" not in data or isinstance(raw_truncated, bool)

        raw_blocks = data.get("blocks")
        if isinstance(raw_blocks, list):
            text_types = (
                "heading",
                "paragraph",
                "quote",
                "code",
                "list_item",
                "table_row",
                "table",
            )
            block_keys = {"type", "text", "level", "language"}
            clean_blocks: list[Any] = []
            for b in raw_blocks:
                if isinstance(b, dict):
                    btype = b.get("type")
                    if btype == "figure" and isinstance(b.get("alt"), str):
                        alt = b["alt"]
                        if "\x00" in alt or contains_credentials(alt):
                            b = {**b, "alt": ""}
                    elif (
                        btype in text_types
                        and isinstance(b.get("text"), str)
                        and set(b.keys()).issubset(block_keys)
                    ):
                        raw_text = b["text"]
                        if "\x00" in raw_text:
                            truncated = True
                            continue
                        if contains_credentials(raw_text):
                            cleaned = redact_credentials(raw_text)
                            if (
                                contains_credentials(cleaned)
                                or not cleaned.replace("<redacted>", "").strip()
                            ):
                                truncated = True
                                continue
                            b = {**b, "text": cleaned}
                clean_blocks.append(b)
            out["blocks"] = clean_blocks
            if truncated and truncated_valid:
                out["truncated"] = True

        raw_comments = data.get("comments")
        if isinstance(raw_comments, list):
            clean_comments: list[Any] = []
            for item in raw_comments[:60]:
                if not isinstance(item, dict):
                    truncated = True
                    continue
                c_text = item.get("text")
                c_author = item.get("author_name", "")
                c_handle = item.get("handle", "")
                c_url = item.get("url", "")
                if (
                    not isinstance(c_text, str)
                    or not c_text.strip()
                    or "\x00" in c_text
                    or contains_credentials(c_text)
                    or (
                        isinstance(c_author, str)
                        and ("\x00" in c_author or contains_credentials(c_author))
                    )
                    or (
                        isinstance(c_handle, str)
                        and ("\x00" in c_handle or contains_credentials(c_handle))
                    )
                    or (
                        isinstance(c_url, str)
                        and c_url
                        and (not public_link(c_url) or url_has_credentials(c_url))
                    )
                ):
                    truncated = True
                    continue
                clean_comments.append(item)
            if len(raw_comments) > 60:
                truncated = True
            out["comments"] = clean_comments
            if truncated and truncated_valid:
                out["truncated"] = True

        raw_media = data.get("media")
        if not isinstance(raw_media, list):
            return out
        if "unavailable" in data and not isinstance(data["unavailable"], list):
            return out
        raw_unavail = data.get("unavailable") or []
        ord_counts: Counter[int] = Counter()
        for item in raw_media:
            if isinstance(item, dict):
                ordinal = item.get("ordinal")
                if isinstance(ordinal, int) and not isinstance(ordinal, bool):
                    ord_counts[ordinal] += 1
        clean_unavailable = list(raw_unavail)
        seen_unavail_ords = {
            u["ordinal"]
            for u in raw_unavail
            if isinstance(u, dict)
            and isinstance(u.get("ordinal"), int)
            and not isinstance(u.get("ordinal"), bool)
        }
        allowed_keys = {"ordinal", "role", "url", "alt"}
        clean_media: list[Any] = []
        for item in raw_media:
            if (
                isinstance(item, dict)
                and item.get("role") == "remote_image"
                and set(item.keys()).issubset(allowed_keys)
                and isinstance(item.get("ordinal"), int)
                and not isinstance(item.get("ordinal"), bool)
                and 1 <= item["ordinal"] <= 64
                and ord_counts[item["ordinal"]] == 1
                and isinstance(item.get("url"), str)
                and isinstance(item.get("alt", ""), str)
            ):
                raw_url = item["url"].strip()
                if (
                    not raw_url
                    or len(raw_url) > 2048
                    or not public_link(raw_url)
                    or url_has_credentials(raw_url)
                ):
                    if item["ordinal"] not in seen_unavail_ords:
                        clean_unavailable.append({"ordinal": item["ordinal"], "reason": "filtered"})
                        seen_unavail_ords.add(item["ordinal"])
                    continue
                alt = item.get("alt", "")
                if alt and ("\x00" in alt or contains_credentials(alt)):
                    item = {**item, "alt": ""}
            clean_media.append(item)
        out["media"] = clean_media
        out["unavailable"] = clean_unavailable
        return out

    @model_validator(mode="after")
    def validate_page(self) -> Self:
        norm_url = canonicalize_clip_url(self.url)
        if not public_link(norm_url) or contains_credentials(norm_url):
            raise ValueError("public link required")
        self.url = norm_url
        _check_safe_text(self.title, self.author, self.published_at, self.note, *self.tags)
        total_text = sum(
            len(b.text) for b in self.blocks if isinstance(b, PageTextBlock)
        )
        if total_text > 120_000:
            raise ValueError("page text too long")
        remote_n = 0
        chart_n = 0
        png_total = 0
        seen_ordinals: set[int] = set()
        for item in self.media:
            if item.ordinal in seen_ordinals:
                raise ValueError("duplicate media ordinal")
            seen_ordinals.add(item.ordinal)
            if isinstance(item, PageRemoteImage):
                remote_n += 1
                if remote_n > MAX_V3_REMOTE_IMAGES:
                    raise ValueError("too many remote images")
            else:
                chart_n += 1
                if chart_n > MAX_V3_CHARTS:
                    raise ValueError("too many charts")
                raw_len = len(base64.b64decode(item.png_b64, validate=True))
                png_total += raw_len
                if png_total > MAX_V3_RAW_PNG_TOTAL:
                    raise ValueError("chart byte budget exceeded")
        if (
            not any(isinstance(b, PageTextBlock) for b in self.blocks)
            and not self.media
            and not self.unavailable
            and not self.comments
            and not (self.has_video and self.title)
        ):
            raise ValueError("empty page_rich payload")
        return self


def _is_safe_cover_preview_url(url: str) -> bool:
    if not isinstance(url, str) or not url or len(url) > 2048:
        return False
    if "\x00" in url or any(ch.isspace() for ch in url):
        return False
    if not public_link(url) or url_has_credentials(url) or contains_credentials(url):
        return False
    from siftark.policy.network import literal_is_internal

    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port
    except ValueError:
        return False
    if (
        parts.scheme.lower() != "https"
        or not host
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
    ):
        return False
    return not literal_is_internal(host)


class VideoIngestClip(BaseModel):
    """Native Messaging v4 lightweight video ingest request (no DOM scrape or media)."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    v: Literal[4]
    op: Literal["save"]
    mode: Literal["video_ingest"]
    delivery_id: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=1, max_length=4096)
    title: str = Field(default="", max_length=300)
    cover_preview_url: str | None = Field(default=None, max_length=2048)
    note: str = Field(default="", max_length=2000)
    tags: list[Annotated[str, Field(min_length=1, max_length=40)]] = Field(
        default_factory=list, max_length=5
    )

    @model_validator(mode="after")
    def validate_video_ingest(self) -> Self:
        try:
            parsed_uuid = uuid.UUID(self.delivery_id)
        except (ValueError, AttributeError):
            raise ValueError("invalid delivery_id uuid") from None
        self.delivery_id = str(parsed_uuid)
        norm_url = canonicalize_clip_url(self.url)
        if not public_link(norm_url) or contains_credentials(norm_url):
            raise ValueError("public link required")
        self.url = norm_url
        if self.cover_preview_url is not None and (
            not self.cover_preview_url
            or not _is_safe_cover_preview_url(self.cover_preview_url)
        ):
            # Drop invalid optional preview URLs instead of failing the whole clip.
            self.cover_preview_url = None
        _check_safe_text(self.title, self.note, *self.tags)
        return self


_V1_MODES = frozenset(
    {"bookmark", "bookmark_visible", "post", "post_visible", "page", "selection", "link"}
)
_V2_MODES = frozenset({"bookmark_rich", "post_rich"})
_V3_MODES = frozenset({"page_rich"})

_V4_STATUS_MAP: dict[str, str] = {
    "saved": "saved",
    "updated": "updated",
    "excerpt": "excerpt",
    "linked": "linked",
    "file_registered": "file_registered",
    "exists": "exists",
    "kept": "kept",
    "annotated": "annotated",
    "not_ready": "not_ready",
    "retry": "retry",
    "needs_content": "needs_content",
    "blocked": "blocked",
    "removed": "removed",
}


def saved_as_for_mode(mode: str | None) -> str:
    """Map clip request mode onto the pinned v4 receipt ``saved_as`` enum."""
    if mode == "video_ingest":
        return "video_ingest"
    if mode in ("page_rich", "page"):
        return "page_rich"
    if mode in (*_V2_MODES, "bookmark", "bookmark_visible", "post", "post_visible"):
        return "post_rich"
    if mode == "selection":
        return "selection"
    return "link"


def validate_v4_save_request(
    request: dict[str, Any],
) -> tuple[VideoIngestClip | RichPageClip | RichXClip | Clip, int]:
    """Validate a ``v: 4`` save packet or wrapper around v1/v2/v3 save modes."""
    mode = request.get("mode")
    if mode == "video_ingest":
        return VideoIngestClip.model_validate(request), 4
    if mode in _V3_MODES:
        return RichPageClip.model_validate({**request, "v": 3}), 3
    if mode in _V2_MODES:
        return RichXClip.model_validate({**request, "v": 2}), 2
    if mode in _V1_MODES:
        return Clip.model_validate({**request, "v": 1}), 1
    raise ValueError("unsupported v4 mode")


def v4_receipt(
    status: str,
    *,
    saved_as: str,
    queued_capture: bool = False,
    images_saved: int = 0,
    images_failed: int = 0,
) -> dict[str, Any]:
    """Build a strictly allowlisted v4 Native Messaging receipt (zero PII/paths)."""
    norm_status = _V4_STATUS_MAP.get(status, "blocked")
    norm_saved_as = (
        saved_as
        if saved_as in ("video_ingest", "page_rich", "post_rich", "selection", "link")
        else "link"
    )
    return {
        "v": 4,
        "status": norm_status,
        "saved_as": norm_saved_as,
        "queued_capture": bool(queued_capture),
        "images_saved": max(0, int(images_saved)),
        "images_failed": max(0, int(images_failed)),
    }


# A manual X clip is not an X bookmark. Classify by import tags, not host.
# Reuse existing captures and titles when a bookmark lands on a saved article.
CLIPS = """
WITH tagged AS (
    SELECT n.resource_id AS rid, max(n.created_at) AS added, max(n.body=:x) AS bookmarked
    FROM user_notes n WHERE n.kind='tag' AND n.author='user' AND n.status='active'
        AND n.body IN (:x,:browser) GROUP BY n.resource_id
), recent AS (
    SELECT r.resource_id AS id, coalesce(s.title_override,r.title) AS title, r.native_id,
           r.platform, r.content_type, t.bookmarked, t.added,
           (SELECT capture_id FROM captures WHERE resource_id=r.resource_id
            ORDER BY coalesce(coverage_mode='metadata_only',1), captured_at DESC,
                     capture_id DESC LIMIT 1) AS cid
    FROM tagged t JOIN resources r ON r.resource_id=t.rid
    LEFT JOIN resource_user_state s ON s.resource_id=r.resource_id WHERE s.removed_at IS NULL
), clips AS (
    SELECT recent.*, c.missing, max(added,coalesce(c.captured_at,'')) AS received,
           coalesce(c.coverage_mode='metadata_only',1) AS link_only,
           coalesce(c.coverage_mode='metadata_only' AND c.access_state='client_required'
                    AND (c.adapter IN ('browser_clip','social_bookmark')
                         OR c.adapter LIKE '%_bookmark'),0)
               AS waiting
    FROM recent LEFT JOIN captures c ON c.capture_id=recent.cid
)
"""


def register_social_bookmark(
    db: sqlite3.Connection,
    resource_id: str,
    url: str,
    *,
    platform: str,
    title: str | None = None,
    content_type_hint: str | None = None,
    capture_id: str | None = None,
    captured_at: str | None = None,
) -> str:
    """Register a Tier 3 client-required bookmark for a plugin platform."""
    from siftark.jobs import new_ulid
    from siftark.plugins import get_platform_plugin

    cid = capture_id or new_ulid()
    stamp = captured_at or datetime.now(UTC).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )
    clean_url = canonicalize_clip_url(url).split("?", 1)[0].split("#", 1)[0]
    plugin = get_platform_plugin(platform)
    default_title = f"{plugin.label}书签" if plugin is not None else f"{platform} 书签"
    is_video = bool(plugin.is_video) if plugin is not None else False
    ctype = "video" if is_video and content_type_hint != "images" else "article"
    db.execute(
        "UPDATE resources SET content_type=CASE WHEN content_type='unknown' THEN ? "
        "ELSE content_type END, title=COALESCE(title, ?) WHERE resource_id=?",
        (ctype, title or default_title, resource_id),
    )
    db.execute(
        """INSERT INTO captures(
               capture_id,resource_id,submitted_url,captured_at,
               access_state,adapter,adapter_revision,coverage_mode,
               coverage_complete,missing,dir
           ) VALUES (?,?,?,?,?,?,?,?,0,?,?)""",
        (
            cid,
            resource_id,
            clean_url,
            stamp,
            "client_required",
            "social_bookmark",
            "1",
            "metadata_only",
            json.dumps([f"{platform}_browser_required"]),
            "",
        ),
    )
    return cid
