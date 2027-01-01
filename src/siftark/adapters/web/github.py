"""GitHub repository profile capture (root repo URLs only; never clones or downloads ZIP)."""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import sqlite3
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree
from lxml import html as lxml_html

from siftark.adapters.capture import (
    CaptureOutcome,
    capture_timestamp,
    record_capture_failure,
)
from siftark.adapters.web.article import (
    COVERAGE_FULL_TEXT,
    article_source_text,
    manifest_published_at,
    missing_images,
    register_article_capture,
    sanitize_submitted_url,
)
from siftark.adapters.web.extract import ExtractedArticle
from siftark.adapters.web.images import ImageOutcome, localize_images
from siftark.extract import markdown_to_blocks
from siftark.jobs import JobQueue, JobState
from siftark.jobs.ulid import new_ulid
from siftark.objects.manifest import ManifestInvalid, manifest_permissions
from siftark.objects.writer import CaptureIntegrityError, CaptureWriter
from siftark.policy.network import (
    FETCH_EXTERNAL,
    NetworkForbidden,
    NetworkGuard,
    ResponseTooLarge,
    make_pinned_client,
    read_bounded_bytes,
)

_log = logging.getLogger(__name__)
_MAX_REDIRECTS = 5
_BADGE_HOSTS = frozenset(
    {
        "shields.io",
        "img.shields.io",
        "badgen.net",
        "badge.fury.io",
        "codecov.io",
        "coveralls.io",
        "travis-ci.org",
        "travis-ci.com",
        "circleci.com",
        "api.securityscorecards.dev",
    }
)

__all__ = [
    "MAX_GITHUB_BYTES",
    "REPO_PROFILE_FILENAME",
    "REPO_PROFILE_KIND",
    "capture_github_repo",
    "parse_github_repo",
    "rewrite_readme_relative_urls",
    "sanitize_readme_markdown",
]

REPO_PROFILE_KIND = "repository_profile"
REPO_PROFILE_FILENAME = "repository-profile.json"
MAX_GITHUB_BYTES = 2 * 1024 * 1024
_TIMEOUT_S = 10.0
_ADAPTER_REVISION = "github-repo-v1"
_USER_AGENT = "Siftark/0.1 (+https://localhost)"

_RESERVED_OWNERS = frozenset(
    {
        "about",
        "actions",
        "advisories",
        "apps",
        "codespaces",
        "collections",
        "contact",
        "copilot",
        "customer-stories",
        "enterprise",
        "events",
        "explore",
        "features",
        "issues",
        "join",
        "login",
        "logout",
        "marketplace",
        "new",
        "notifications",
        "organizations",
        "orgs",
        "packages",
        "pricing",
        "pulls",
        "readme",
        "search",
        "security",
        "settings",
        "signup",
        "site",
        "sponsors",
        "topics",
        "trending",
        "users",
        "watching",
    }
)
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")

_STRIP_TAG_BLOCK_RE = re.compile(
    r"<\s*(script|style|iframe|object|form|noscript)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_STRIP_VOID_TAG_RE = re.compile(
    r"<\s*(?:embed|script|iframe|object)\b[^>]*?/?>",
    re.IGNORECASE | re.DOTALL,
)
_EVENT_ATTR_RE = re.compile(
    r"""\s+on[a-zA-Z0-9_-]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""",
    re.IGNORECASE,
)
_JS_SCHEME_RE = re.compile(r"(?i)\b(?:javascript|vbscript)\s*:")
_MD_CODE_FENCE_RE = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)")
_HTML_IMG_SRC_RE = re.compile(
    r"""(<img\b[^>]*?\bsrc\s*=\s*)(["'])([^"']+)\2""",
    re.IGNORECASE,
)
_HTML_IMG_TAG_RE = re.compile(r"<img\b([^>]*)>", re.IGNORECASE)
_HTML_ATTR_RE = re.compile(
    r"""\b([a-zA-Z_:][a-zA-Z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))"""
)


def _strip_dot_slash_prefix(target: str) -> str:
    cleaned = target
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _is_svg_badge_outcome(outcome: ImageOutcome) -> bool:
    if outcome.status == "saved" or outcome.reason != "not_image":
        return False
    try:
        parts = urlsplit(outcome.source_url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    path = (parts.path or "").lower()
    if host in _BADGE_HOSTS or any(host.endswith(f".{bh}") for bh in _BADGE_HOSTS):
        return True
    if path.endswith("badge.svg"):
        return True
    return host == "github.com" and "/workflows/" in path and path.endswith(".svg")


def _convert_html_imgs_to_md(markdown: str) -> str:
    """Convert raw HTML ``<img>`` tags outside code fences to Markdown for localization."""

    def _to_md(match: re.Match[str]) -> str:
        attrs: dict[str, str] = {}
        for attr in _HTML_ATTR_RE.finditer(match.group(1)):
            name = attr.group(1).lower()
            value = attr.group(2) if attr.group(2) is not None else (
                attr.group(3) if attr.group(3) is not None else (attr.group(4) or "")
            )
            attrs[name] = value
        src = attrs.get("src", "").strip()
        if not src or not src.lower().startswith(("http://", "https://", "data:")):
            return match.group(0)
        alt = attrs.get("alt", "").strip().replace("[", "(").replace("]", ")")
        target = f"<{src}>" if any(c in src for c in (" ", "\t", "(", ")")) else src
        return f"![{alt}]({target})"

    parts = _MD_CODE_FENCE_RE.split(markdown)
    for idx in range(0, len(parts), 2):
        parts[idx] = _HTML_IMG_TAG_RE.sub(_to_md, parts[idx])
    return "".join(parts)


def parse_github_repo(url: str) -> tuple[str, str] | None:
    """Return ``(owner, repo)`` only for clean GitHub repository root URLs."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() != "github.com":
        return None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) != 2:
        return None
    owner, repo = segments
    if repo.endswith(".git") and len(repo) > 4:
        repo = repo[:-4]
    if owner.lower() in _RESERVED_OWNERS:
        return None
    if not _OWNER_RE.fullmatch(owner):
        return None
    if repo in (".", "..") or not _REPO_RE.fullmatch(repo):
        return None
    return owner, repo


def _is_relative_ref(target: str) -> bool:
    t = target.strip()
    if not t or t.startswith(("#", "//")):
        return False
    lowered = t.lower()
    return not lowered.startswith(
        ("http://", "https://", "mailto:", "data:", "javascript:", "vbscript:")
    )


def rewrite_readme_relative_urls(
    markdown: str, *, owner: str, repo: str, branch: str
) -> str:
    """Rewrite relative image and file links in README markdown to raw/blob GitHub URLs."""
    raw_base = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/"
    blob_base = f"https://github.com/{owner}/{repo}/blob/{branch}/"

    def _rewrite_segment(segment: str) -> str:
        def _rewrite_md_links(text: str) -> str:
            out: list[str] = []
            pos = 0
            length = len(text)
            while pos < length:
                bracket = text.find("[", pos)
                if bracket == -1:
                    out.append(text[pos:])
                    break
                bang = text[bracket - 1] if bracket > pos and text[bracket - 1] == "!" else ""
                start = bracket - 1 if bang else bracket
                out.append(text[pos:start])
                label_end = text.find("]", bracket + 1)
                if label_end == -1 or label_end + 1 >= length or text[label_end + 1] != "(":
                    out.append(text[start : bracket + 1])
                    pos = bracket + 1
                    continue
                label = text[bracket + 1 : label_end]
                cursor = label_end + 2
                while cursor < length and text[cursor].isspace():
                    cursor += 1
                if cursor >= length:
                    out.append(text[start:])
                    break
                if text[cursor] == "<":
                    url_end = text.find(">", cursor + 1)
                    if url_end == -1:
                        out.append(text[start : cursor + 1])
                        pos = cursor + 1
                        continue
                    raw_target = text[cursor : url_end + 1]
                    cursor = url_end + 1
                else:
                    url_start = cursor
                    depth = 0
                    while cursor < length:
                        ch = text[cursor]
                        if ch == "\\" and cursor + 1 < length:
                            cursor += 2
                            continue
                        if ch == "(":
                            depth += 1
                        elif ch == ")":
                            if depth == 0:
                                break
                            depth -= 1
                        elif ch.isspace():
                            break
                        cursor += 1
                    raw_target = text[url_start:cursor]
                    if not raw_target:
                        out.append(text[start:cursor])
                        pos = cursor
                        continue
                title_start = cursor
                while cursor < length and text[cursor].isspace():
                    cursor += 1
                title_part = ""
                if cursor < length and text[cursor] == '"':
                    title_end = text.find('"', cursor + 1)
                    if title_end == -1:
                        out.append(text[start : cursor + 1])
                        pos = cursor + 1
                        continue
                    title_part = text[title_start : title_end + 1]
                    cursor = title_end + 1
                    while cursor < length and text[cursor].isspace():
                        cursor += 1
                if cursor < length and text[cursor] == ")":
                    target = raw_target.strip("<>")
                    if not _is_relative_ref(target):
                        out.append(text[start : cursor + 1])
                    else:
                        cleaned = _strip_dot_slash_prefix(target)
                        base = raw_base if bang else blob_base
                        rewritten = urljoin(base, cleaned)
                        if not rewritten.startswith(base):
                            out.append(text[start : cursor + 1])
                        else:
                            wrapped = (
                                f"<{rewritten}>"
                                if any(c in rewritten for c in (" ", "\t", "(", ")"))
                                and raw_target.startswith("<")
                                else rewritten
                            )
                            out.append(f"{bang}[{label}]({wrapped}{title_part})")
                    pos = cursor + 1
                else:
                    out.append(text[start : label_end + 2])
                    pos = label_end + 2
            return "".join(out)

        def _replace_html_img(match: re.Match[str]) -> str:
            prefix, quote, src = match.groups()
            if not _is_relative_ref(src):
                return match.group(0)
            cleaned = _strip_dot_slash_prefix(src)
            rewritten = urljoin(raw_base, cleaned)
            if not rewritten.startswith(raw_base):
                return match.group(0)
            return f"{prefix}{quote}{rewritten}{quote}"

        segment = _rewrite_md_links(segment)
        return _HTML_IMG_SRC_RE.sub(_replace_html_img, segment)

    parts = _MD_CODE_FENCE_RE.split(markdown)
    for idx in range(0, len(parts), 2):
        parts[idx] = _rewrite_segment(parts[idx])
    return "".join(parts)


def sanitize_readme_markdown(markdown: str) -> str:
    """Remove executable HTML tags, event handlers, and script URLs outside code spans."""

    def _clean_tag(match: re.Match[str]) -> str:
        return _EVENT_ATTR_RE.sub("", match.group(0))

    parts = _MD_CODE_FENCE_RE.split(markdown)
    for idx in range(0, len(parts), 2):
        seg = _STRIP_TAG_BLOCK_RE.sub("", parts[idx])
        seg = _STRIP_VOID_TAG_RE.sub("", seg)
        seg = re.sub(r"<[^>]+>", _clean_tag, seg)
        parts[idx] = _JS_SCHEME_RE.sub("", seg)
    return "".join(parts)


def _limited_get(
    client: httpx.Client,
    guard: NetworkGuard,
    url: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int | None, bytes, str | None]:
    current = url
    req_headers = {"Accept-Encoding": "identity", **(headers or {})}
    for hop in range(_MAX_REDIRECTS + 1):
        try:
            guard.check_url(str(httpx.URL(current)), FETCH_EXTERNAL)
        except NetworkForbidden:
            return None, b"", "forbidden"
        except (httpx.InvalidURL, OSError, ValueError):
            return None, b"", "network_error"
        try:
            with client.stream(
                "GET", current, headers=req_headers, follow_redirects=False
            ) as response:
                status = response.status_code
                location = response.headers.get("location")
                if status in (301, 302, 303, 307, 308) and location:
                    if hop >= _MAX_REDIRECTS:
                        return status, b"", "network_error"
                    current = urljoin(str(response.url), location)
                    continue
                if status != 200:
                    return status, b"", None
                if response.headers.get("content-encoding", "identity").strip().lower() not in (
                    "",
                    "identity",
                ):
                    return status, b"", "network_error"
                try:
                    body = read_bounded_bytes(response, MAX_GITHUB_BYTES, label="github")
                    return status, body, None
                except ResponseTooLarge:
                    return status, b"", "too_large"
        except (httpx.HTTPError, OSError):
            return None, b"", "network_error"
    return None, b"", "network_error"


def _backtick_fence(content: str, *, min_len: int) -> str:
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", content)), default=0)
    return "`" * max(min_len, longest + 1)


def _inline_html_to_md(node: Any) -> str:
    tag = node.tag.lower() if isinstance(node.tag, str) else ""
    if tag in ("script", "style", "noscript"):
        return ""
    if tag == "code":
        code_text = node.text_content()
        fence = _backtick_fence(code_text, min_len=1)
        if code_text.startswith("`") or code_text.endswith("`"):
            return f"{fence} {code_text} {fence}"
        return f"{fence}{code_text}{fence}"
    if tag == "pre":
        code_el = node.find(".//code")
        raw_code = code_el.text_content() if code_el is not None else node.text_content()
        fence = _backtick_fence(raw_code, min_len=3)
        body = raw_code.rstrip("\n")
        return f"\n{fence}\n{body}\n{fence}\n"
    if tag == "br":
        return "\n"
    if tag == "img":
        src = (node.get("src") or "").strip()
        alt = (node.get("alt") or "").strip()
        return f"![{alt}]({src})" if src else ""
    parts: list[str] = [node.text or ""]
    for child in node:
        parts.append(_inline_html_to_md(child))
        parts.append(child.tail or "")
    inner = "".join(parts)
    if tag == "a":
        href = (node.get("href") or "").strip()
        if href:
            return f"[{inner.strip() or href}]({href})"
    return inner


def _direct_table_rows_gh(table_el: Any) -> list[Any]:
    rows: list[Any] = []
    for child in table_el:
        tag = child.tag.lower() if isinstance(child.tag, str) else ""
        if tag == "tr":
            rows.append(child)
        elif tag in ("thead", "tbody", "tfoot"):
            for sub in child:
                if isinstance(sub.tag, str) and sub.tag.lower() == "tr":
                    rows.append(sub)
    return rows


def _table_to_markdown(table_el: Any) -> str:
    rows: list[list[str]] = []
    for tr in _direct_table_rows_gh(table_el):
        cells: list[str] = []
        for cell in tr:
            if isinstance(cell.tag, str) and cell.tag.lower() in ("th", "td"):
                text = " ".join(_inline_html_to_md(cell).split()).replace("|", "\\|")
                cells.append(text)
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    for row in rows:
        row.extend([""] * (width - len(row)))
    lines = [
        "| " + " | ".join(rows[0]) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for row in rows[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _list_to_markdown(list_el: Any, *, ordered: bool, depth: int = 0) -> str:
    lines: list[str] = []
    indent = "  " * depth
    index = 0
    for child in list_el:
        if not (isinstance(child.tag, str) and child.tag.lower() == "li"):
            continue
        index += 1
        marker = f"{index}. " if ordered else "- "
        inline_parts: list[str] = [child.text or ""]
        nested_blocks: list[str] = []
        for sub in child:
            stag = sub.tag.lower() if isinstance(sub.tag, str) else ""
            if stag == "ul":
                nested = _list_to_markdown(sub, ordered=False, depth=depth + 1)
                if nested:
                    nested_blocks.append(nested)
            elif stag == "ol":
                nested = _list_to_markdown(sub, ordered=True, depth=depth + 1)
                if nested:
                    nested_blocks.append(nested)
            else:
                inline_parts.append(_inline_html_to_md(sub))
            if sub.tail:
                inline_parts.append(sub.tail)
        item_text = "".join(inline_parts).strip()
        lines.append(f"{indent}{marker}{item_text}".rstrip())
        lines.extend(nested_blocks)
    return "\n".join(lines)


def _html_node_to_markdown(node: Any) -> str:
    blocks: list[str] = []

    def _emit_inline(chunks: list[str]) -> None:
        text = "".join(chunks).strip()
        if text:
            blocks.append(text)
        chunks.clear()

    def _walk(el: Any) -> None:
        inline_buf: list[str] = []
        if el.text:
            inline_buf.append(el.text)
        for child in el:
            tag = child.tag.lower() if isinstance(child.tag, str) else ""
            if tag in ("script", "style", "noscript"):
                if child.tail:
                    inline_buf.append(child.tail)
                continue
            if tag == "pre":
                _emit_inline(inline_buf)
                code_el = child.find(".//code")
                raw_code = (
                    code_el.text_content() if code_el is not None else child.text_content()
                )
                lang = ""
                cls_src = (code_el.get("class") if code_el is not None else None) or ""
                if not cls_src:
                    cls_src = child.get("class") or ""
                lang_match = re.search(r"language-([A-Za-z0-9_+-]+)", cls_src)
                if lang_match:
                    lang = lang_match.group(1)
                fence = _backtick_fence(raw_code, min_len=3)
                body = raw_code.rstrip("\n")
                blocks.append(f"{fence}{lang}\n{body}\n{fence}")
            elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                _emit_inline(inline_buf)
                level = int(tag[1])
                heading_text = _inline_html_to_md(child).strip()
                if heading_text:
                    blocks.append(f"{'#' * level} {heading_text}")
            elif tag == "ul":
                _emit_inline(inline_buf)
                rendered = _list_to_markdown(child, ordered=False)
                if rendered:
                    blocks.append(rendered)
            elif tag == "ol":
                _emit_inline(inline_buf)
                rendered = _list_to_markdown(child, ordered=True)
                if rendered:
                    blocks.append(rendered)
            elif tag == "table":
                _emit_inline(inline_buf)
                rendered = _table_to_markdown(child)
                if rendered:
                    blocks.append(rendered)
            elif tag == "li":
                _emit_inline(inline_buf)
                item_text = _inline_html_to_md(child).strip()
                if item_text:
                    blocks.append(f"- {item_text}")
            elif tag == "blockquote":
                _emit_inline(inline_buf)
                quote_md = _html_node_to_markdown(child)
                if quote_md:
                    quoted = "\n".join(f"> {line}" for line in quote_md.splitlines())
                    blocks.append(quoted)
            elif tag == "p":
                _emit_inline(inline_buf)
                para = _inline_html_to_md(child).strip()
                if para:
                    blocks.append(para)
            elif tag in ("div", "section", "article", "thead", "tbody"):
                _emit_inline(inline_buf)
                nested = _html_node_to_markdown(child)
                if nested:
                    blocks.append(nested)
            else:
                inline_buf.append(_inline_html_to_md(child))
            if child.tail:
                inline_buf.append(child.tail)
        _emit_inline(inline_buf)

    _walk(node)
    return "\n\n".join(b for b in blocks if b.strip())


def _parse_html_fallback(
    html: str, *, owner: str, repo: str
) -> tuple[dict[str, Any] | None, str]:
    if not html or not html.strip():
        return None, ""
    try:
        root = lxml_html.fromstring(html)
    except (TypeError, ValueError, etree.ParserError):
        return None, ""
    has_login = bool(root.xpath(".//input[@name='login']"))
    if has_login and "sign in" in root.text_content().lower()[:500]:
        return None, ""
    articles = root.xpath(".//article[contains(@class,'markdown-body')]")
    readme_md = _html_node_to_markdown(articles[0]).strip() if articles else ""
    og_descs = root.xpath(".//meta[@property='og:description']/@content")
    desc = str(og_descs[0]).strip() if og_descs else ""
    if not readme_md and not desc:
        return None, ""
    profile: dict[str, Any] = {
        "full_name": f"{owner}/{repo}",
        "description": desc,
        "homepage": None,
        "language": None,
        "license": None,
        "default_branch": None,
        "stars": None,
        "forks": None,
        "open_issues": None,
        "topics": [],
        "pushed_at": None,
        "archived": None,
        "source": "html_fallback",
    }
    return profile, readme_md


def _profile_from_api(data: dict[str, Any], *, owner: str, repo: str) -> dict[str, Any]:
    lic = data.get("license")
    license_name = None
    if isinstance(lic, dict):
        spdx = lic.get("spdx_id")
        if isinstance(spdx, str) and spdx and spdx != "NOASSERTION":
            license_name = spdx
        elif isinstance(lic.get("name"), str) and lic["name"]:
            license_name = lic["name"]
    topics_raw = data.get("topics")
    topics = (
        [t for t in topics_raw if isinstance(t, str) and t.strip()]
        if isinstance(topics_raw, list)
        else []
    )
    homepage_raw = data.get("homepage")
    homepage = (
        homepage_raw.strip()
        if isinstance(homepage_raw, str) and homepage_raw.strip()
        else None
    )
    if homepage and not homepage.lower().startswith(("http://", "https://")):
        homepage = None
    return {
        "full_name": str(data.get("full_name") or f"{owner}/{repo}"),
        "description": str(data.get("description") or "").strip(),
        "homepage": homepage,
        "language": data.get("language") if isinstance(data.get("language"), str) else None,
        "license": license_name,
        "default_branch": (
            data.get("default_branch")
            if isinstance(data.get("default_branch"), str) and data["default_branch"]
            else "main"
        ),
        "stars": (
            int(data["stargazers_count"])
            if isinstance(data.get("stargazers_count"), int)
            else None
        ),
        "forks": (
            int(data["forks_count"]) if isinstance(data.get("forks_count"), int) else None
        ),
        "open_issues": (
            int(data["open_issues_count"])
            if isinstance(data.get("open_issues_count"), int)
            else None
        ),
        "topics": topics[:20],
        "pushed_at": data.get("pushed_at") if isinstance(data.get("pushed_at"), str) else None,
        "archived": bool(data["archived"]) if isinstance(data.get("archived"), bool) else None,
        "source": "github_api",
    }


def _build_manifest(
    *,
    resource_id: str,
    capture_id: str,
    submitted_url: str,
    resolved_page_url: str,
    fetch_url: str,
    captured_at: str,
    published_at: str | None,
    method: str,
    coverage_complete: bool,
    missing: list[str],
    permissions_json: str,
    writer: CaptureWriter,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "resource_id": resource_id,
        "capture_id": capture_id,
        "submitted_url": submitted_url,
        "resolved_page_url": resolved_page_url,
        "canonical_identity": {
            "platform": "web",
            "native_id": fetch_url,
            "part_id": None,
        },
        "content_type": "article",
        "access_state": "public",
        "captured_at": captured_at,
        "published_at": published_at,
        "provenance": {
            "adapter": "web",
            "adapter_revision": _ADAPTER_REVISION,
            "method": method,
        },
        "coverage": {
            "mode": COVERAGE_FULL_TEXT,
            "complete": coverage_complete,
            "missing": missing,
        },
        "permissions": manifest_permissions(permissions_json),
        "artifacts": [dataclasses.asdict(record) for record in writer.artifacts],
        "relations": [],
    }


def capture_github_repo(
    conn: sqlite3.Connection,
    queue: JobQueue,
    job_id: str,
    *,
    resource_id: str,
    library_root: str | Path,
    fetch_url: str,
    submitted_url: str,
    resolved_page_url: str | None,
    permissions_json: str,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None = None,
) -> CaptureOutcome | None:
    """Capture a GitHub repository root into ``repository-profile.json`` + README blocks.

    Returns ``None`` when ``fetch_url`` is not a clean GitHub repository root so the
    caller falls through to normal web page capture.
    """
    parsed_repo = parse_github_repo(fetch_url)
    if parsed_repo is None:
        return None
    owner, repo = parsed_repo
    archive_submitted_url = sanitize_submitted_url(submitted_url)
    repo_url = f"https://github.com/{owner}/{repo}"
    api_url = f"https://api.github.com/repos/{owner}/{repo}"
    readme_url = f"https://api.github.com/repos/{owner}/{repo}/readme"

    profile: dict[str, Any] | None = None
    readme_md = ""
    readme_raw_bytes: bytes | None = None
    readme_obtained = False
    missing: list[str] = []
    source_html: str | None = None
    source_html_bytes: bytes | None = None

    client_headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/vnd.github+json",
        "Accept-Encoding": "identity",
    }
    client = (
        make_pinned_client(
            guard, timeout=_TIMEOUT_S, headers=client_headers, follow_redirects=False
        )
        if transport is None
        else httpx.Client(
            follow_redirects=False,
            trust_env=False,
            timeout=_TIMEOUT_S,
            transport=transport,
            headers=client_headers,
        )
    )
    with client:
        status, body, err = _limited_get(client, guard, api_url)
        if err == "forbidden":
            return record_capture_failure(
                queue, job_id, JobState.UNAVAILABLE, "policy_refused",
                resource_id=resource_id, capture_dir=None,
            )
        if status == 404:
            return record_capture_failure(
                queue, job_id, JobState.UNAVAILABLE, "upstream_gone",
                resource_id=resource_id, capture_dir=None,
            )
        if status == 200 and body:
            try:
                api_data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                api_data = None
            if isinstance(api_data, dict):
                profile = _profile_from_api(api_data, owner=owner, repo=repo)
                r_status, r_body, r_err = _limited_get(
                    client,
                    guard,
                    readme_url,
                    headers={"Accept": "application/vnd.github.raw+json"},
                )
                decoded_readme = (
                    r_body.decode("utf-8", errors="replace") if r_status == 200 and r_body else ""
                )
                if decoded_readme.strip():
                    readme_md = decoded_readme
                    readme_raw_bytes = r_body
                    readme_obtained = True
                else:
                    h_status, h_body, _h_err = _limited_get(
                        client, guard, repo_url, headers={"Accept": "text/html"}
                    )
                    if h_status == 200 and h_body:
                        html_text = h_body.decode("utf-8", errors="replace")
                        _fb_prof, fb_md = _parse_html_fallback(html_text, owner=owner, repo=repo)
                        if fb_md.strip():
                            readme_md = fb_md
                            source_html = html_text
                            source_html_bytes = h_body
                            readme_obtained = True
                    if not readme_obtained:
                        if r_status == 404:
                            missing.append("readme_missing")
                        elif r_status == 429:
                            missing.append("readme_rate_limited")
                        elif r_status in (401, 403):
                            missing.append("readme_restricted")
                        else:
                            missing.append("readme_unavailable")

        if profile is None:
            h_status, h_body, h_err = _limited_get(
                client, guard, repo_url, headers={"Accept": "text/html"}
            )
            if h_err == "forbidden":
                return record_capture_failure(
                    queue, job_id, JobState.UNAVAILABLE, "policy_refused",
                    resource_id=resource_id, capture_dir=None,
                )
            if h_status == 404:
                return record_capture_failure(
                    queue, job_id, JobState.UNAVAILABLE, "upstream_gone",
                    resource_id=resource_id, capture_dir=None,
                )
            if h_status == 429:
                return record_capture_failure(
                    queue, job_id, JobState.RETRYABLE_FAILURE, "rate_limited",
                    resource_id=resource_id, capture_dir=None,
                )
            if h_status in (401, 403):
                return record_capture_failure(
                    queue, job_id, JobState.NEEDS_CLIENT, "needs_client",
                    resource_id=resource_id, capture_dir=None,
                )
            if h_status == 200 and h_body:
                html_text = h_body.decode("utf-8", errors="replace")
                fb_prof, fb_md = _parse_html_fallback(html_text, owner=owner, repo=repo)
                if fb_prof is not None:
                    profile = fb_prof
                    readme_md = fb_md
                    source_html = html_text
                    source_html_bytes = h_body
                    if fb_md.strip():
                        readme_obtained = True
                    else:
                        missing.append("readme_missing")

        if profile is None:
            if status == 429:
                return record_capture_failure(
                    queue, job_id, JobState.RETRYABLE_FAILURE, "rate_limited",
                    resource_id=resource_id, capture_dir=None,
                )
            if status in (401, 403):
                return record_capture_failure(
                    queue, job_id, JobState.NEEDS_CLIENT, "needs_client",
                    resource_id=resource_id, capture_dir=None,
                )
            return record_capture_failure(
                queue, job_id, JobState.RETRYABLE_FAILURE, "network_error",
                resource_id=resource_id, capture_dir=None,
            )

    queue.transition(job_id, JobState.METADATA_SAVED)
    capture_id = new_ulid()
    writer = CaptureWriter(library_root, resource_id, capture_id)
    captured_at = capture_timestamp()
    profile["captured_at"] = captured_at
    raw_branch = profile.get("default_branch")
    branch = raw_branch if isinstance(raw_branch, str) and raw_branch.strip() else None
    method = "github_repo_api" if profile.get("source") == "github_api" else "github_repo_html"
    pub_at = manifest_published_at(profile.get("pushed_at"))
    final_page_url = resolved_page_url or repo_url

    try:
        if source_html_bytes:
            writer.write_artifact(
                kind="source_html",
                filename="source.html",
                data=source_html_bytes,
                mime="text/html",
            )
        if readme_raw_bytes:
            writer.write_artifact(
                kind="readme_raw",
                filename="readme-raw.md",
                data=readme_raw_bytes,
                mime="text/markdown",
            )
        writer.write_artifact(
            kind=REPO_PROFILE_KIND,
            filename=REPO_PROFILE_FILENAME,
            data=json.dumps(profile, ensure_ascii=False, indent=2),
            mime="application/json",
        )
        sanitized = sanitize_readme_markdown(readme_md)
        rewritten = (
            rewrite_readme_relative_urls(sanitized, owner=owner, repo=repo, branch=branch)
            if branch is not None
            else sanitized
        )
        rewritten = _convert_html_imgs_to_md(rewritten)
        localized_md, img_outcomes = localize_images(
            rewritten,
            final_page_url,
            writer=writer,
            guard=guard,
            transport=transport,
        )
        non_badge_outcomes = [o for o in img_outcomes if not _is_svg_badge_outcome(o)]
        missing.extend(missing_images(non_badge_outcomes))
        body_for_doc = localized_md.strip() or profile.get("description") or profile["full_name"]
        extracted = ExtractedArticle(
            title=profile["full_name"],
            author=owner,
            published_at=profile.get("pushed_at"),
            content_html=source_html or "",
            content_md=body_for_doc,
        )
        source_text = article_source_text(extracted, final_page_url, captured_at, body_for_doc)
        writer.write_artifact(
            kind="source_text",
            filename="source-text.md",
            data=source_text,
            mime="text/markdown",
        )
        doc_result = markdown_to_blocks(body_for_doc)
        if doc_result.truncated:
            missing.append("blocks_truncated")
        manifest = _build_manifest(
            resource_id=resource_id,
            capture_id=capture_id,
            submitted_url=archive_submitted_url,
            resolved_page_url=final_page_url,
            fetch_url=fetch_url,
            captured_at=captured_at,
            published_at=pub_at,
            method=method,
            coverage_complete=not missing,
            missing=missing,
            permissions_json=permissions_json,
            writer=writer,
        )
        from siftark.objects.layout import reject_symlinked_ancestors
        from siftark.service.backup import browser_write_window
        from siftark.service.capture_journal import (
            ARTICLE_PUBLISH_PENDING_DIR,
            capture_publish_lock,
            recover_pending_journal,
            write_pending_journal,
        )

        lib_root = Path(library_root)
        with browser_write_window(lib_root, timeout=10), capture_publish_lock(lib_root):
            reject_symlinked_ancestors(lib_root, writer.capture_dir)
            reject_symlinked_ancestors(lib_root, writer.manifest_path)
            old_manifest_bytes = (
                writer.manifest_path.read_bytes() if writer.manifest_path.exists() else None
            )
            prev_cid: str | None = None
            if old_manifest_bytes:
                with suppress(ValueError, json.JSONDecodeError):
                    loaded = json.loads(old_manifest_bytes)
                    if isinstance(loaded, dict) and isinstance(loaded.get("capture_id"), str):
                        prev_cid = loaded["capture_id"]
            pending_file = write_pending_journal(
                lib_root,
                ARTICLE_PUBLISH_PENDING_DIR,
                resource_id=resource_id,
                capture_id=capture_id,
                previous_capture_id=prev_cid,
                created_resource=False,
                old_manifest_bytes=old_manifest_bytes,
            )
            try:
                writer.write_manifest(manifest)
                writer.finish()
                register_article_capture(
                    conn,
                    adapter="web",
                    job_id=job_id,
                    resource_id=resource_id,
                    capture_id=capture_id,
                    submitted_url=archive_submitted_url,
                    resolved_page_url=final_page_url,
                    captured_at=captured_at,
                    published_at=pub_at,
                    adapter_revision=_ADAPTER_REVISION,
                    coverage_complete=not missing,
                    missing=missing,
                    capture_rel_dir=f"objects/{resource_id}/captures/{capture_id}",
                    writer=writer,
                    article=extracted,
                    doc_result=doc_result,
                )
            except BaseException as exc:
                try:
                    recover_pending_journal(
                        conn,
                        lib_root,
                        ARTICLE_PUBLISH_PENDING_DIR,
                        capture_id=capture_id,
                    )
                except Exception as rec_exc:
                    _log.warning(
                        "github capture journal recovery failed (%s after %s)",
                        type(rec_exc).__name__,
                        type(exc).__name__,
                    )
                raise
            pending_file.unlink(missing_ok=True)
    except ManifestInvalid:
        return record_capture_failure(
            queue, job_id, JobState.UNAVAILABLE, "schema_mismatch",
            resource_id=resource_id, capture_dir=writer.capture_dir,
        )
    except (CaptureIntegrityError, Exception) as exc:
        _log.warning("github repo capture failed (%s)", type(exc).__name__)
        return record_capture_failure(
            queue, job_id, JobState.RETRYABLE_FAILURE, "internal_error",
            resource_id=resource_id, capture_dir=writer.capture_dir,
        )

    queue.transition(job_id, JobState.CONTENT_SAVED)
    final = queue.transition(job_id, JobState.COMPLETED)
    return CaptureOutcome(
        job_id=job_id,
        resource_id=resource_id,
        capture_id=capture_id,
        state=final.state,
        coverage_mode=COVERAGE_FULL_TEXT,
        capture_dir=writer.capture_dir,
        error_category=None,
    )
