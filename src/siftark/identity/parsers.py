"""URL identity parsing: ``submitted_url -> canonical_identity + resolved_page_url``.

Pure function with injectable short-link expander. Built-in OSS platforms are
``web`` (including X status permalinks) and ``youtube``; optional platforms and
short-link hosts register declaratively through ``siftark.plugins``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit

from siftark.identity.normalize import canonical_path, is_tracking_param
from siftark.identity.routes import classify_fragment, normalize_route_fragment
from siftark.identity.types import ROUTE_FRAGMENT, CanonicalIdentity, UrlIdentity
from siftark.plugins import get_platform_plugin, iter_platform_plugins

__all__ = [
    "IdentityError",
    "SHORT_LINK_HOSTS",
    "ShortLinkUnresolved",
    "detect_platform",
    "extract_first_url",
    "parse",
    "short_link_hosts",
    "x_status_label",
    "x_status_url",
]


class IdentityError(Exception):
    """Unable to parse platform identity from URL. Message never leaks query params or tokens."""


class ShortLinkUnresolved(IdentityError):
    """Short link requires expansion but no expander was provided; ``.url`` carries the raw URL."""

    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__(
            "short link needs an expander but none was injected: "
            f"{_redact_url_for_message(url)!r}"
        )


def _redact_url_for_message(url: str) -> str:
    """Redacted URL for exception messages: drops query and fragment."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


#: Built-in OSS short-link hosts (plugins extend via PlatformPlugin.short_link_hosts).
SHORT_LINK_HOSTS: frozenset[str] = frozenset({"t.co", "bit.ly", "tinyurl.com"})


def short_link_hosts() -> frozenset[str]:
    """Return built-in plus plugin-registered short-link hosts."""
    plugin_hosts = {h.lower() for p in iter_platform_plugins() for h in p.short_link_hosts}
    return SHORT_LINK_HOSTS | frozenset(plugin_hosts)


_YOUTUBE_HOSTS = frozenset({"youtube.com", "youtu.be"})

#: Maximum short-link redirect hops.
_MAX_EXPANSIONS = 5

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_PUNCT_TAIL = "\"'`*>|" + ",.!?:;" + "。，、．！？；：…—》〉〕〗»›"
_PAREN_PAIRS = {"(": ")", "[": "]", "（": "）", "【": "】"}


def extract_first_url(text: str) -> str:
    """Extract the first explicit http(s) URL from pasted text."""
    match = _URL_RE.search(text)
    if match is None:
        raise IdentityError("input contains no http(s) URL")
    url = match.group(0).rstrip(_PUNCT_TAIL)
    changed = True
    while changed and url:
        changed = False
        for opener, closer in _PAREN_PAIRS.items():
            if url.endswith(closer) and url.count(opener) < url.count(closer):
                url = url[:-1]
                changed = True
    if _URL_RE.fullmatch(url) is None:
        raise IdentityError("input contains no http(s) URL")
    return url


def _matches_plugin_host(host: str, hosts: frozenset[str], suffixes: frozenset[str]) -> bool:
    if host in hosts:
        return True
    for suffix in suffixes:
        norm = suffix.lower()
        if norm.startswith("."):
            if host.endswith(norm):
                return True
        elif host == norm or host.endswith(f".{norm}"):
            return True
    return False


def detect_platform(host: str) -> str:
    """Lowercase host -> platform ID; defaults to ``'web'``."""
    lowered = host.lower()
    if lowered in _YOUTUBE_HOSTS or lowered.endswith(".youtube.com"):
        return "youtube"
    for plugin in iter_platform_plugins():
        if _matches_plugin_host(lowered, plugin.hosts, plugin.host_suffixes):
            return plugin.id
    return "web"


_ENCODED_CRED_RE = re.compile(
    r"(?:"
    r"(?<![a-z0-9_])(?:xsec_token|access[-_]?token|refresh[-_]?token|api[-_]?key|apikey|"
    r"access[-_]?key|private[-_]?key|pass_ticket|sessdata|__biz|chksm|session[-_]?id|"
    r"sessionid|password|passwd|secret|signature|authorization|cookie|token)"
    r"(?:[\"']|\\[\"'])?\s*[:=]"
    r"|https?://[^\s/?#\"'<>\\{}]+@"
    r"|\b(?:sk-[\w-]{16,}|gh[pousr]_[\w-]{20,}|bearer\s+[A-Za-z0-9._+/=~-]{8,}"
    r"|eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,})"
    r")",
    re.IGNORECASE,
)
_STRIP_QUERY_KEYS = frozenset({"xsec_token", "session_id", "sessionid"})


def _strip_xsec_params(url: str) -> str:
    """Strip userinfo, session tokens, and nested encoded credentials from URL query/fragment."""
    from urllib.parse import unquote

    def _has_encoded_cred(text: str) -> bool:
        d1 = unquote(text)
        d2 = unquote(d1)
        return any(_ENCODED_CRED_RE.search(cand) for cand in (text, d1, d2))

    def _is_stripped_key(key: str) -> bool:
        d1 = unquote(key)
        d2 = unquote(d1)
        return any(k.strip().lower() in _STRIP_QUERY_KEYS for k in (key, d1, d2))

    try:
        split = urlsplit(url)
    except ValueError:
        return url
    changed = False
    netloc = split.netloc
    if split.username is not None or split.password is not None:
        host = split.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        try:
            port = split.port
        except ValueError:
            port = None
        netloc = f"{host}:{port}" if port is not None else host
        changed = True
    query = split.query
    if query:
        kept: list[tuple[str, str]] = []
        q_changed = False
        for key, value in parse_qsl(query, keep_blank_values=True):
            if _is_stripped_key(key) or _has_encoded_cred(value):
                q_changed = True
                continue
            kept.append((key, value))
        if q_changed:
            query = urlencode(kept, doseq=True)
            changed = True
    fragment = split.fragment
    if fragment:
        if "?" in fragment:
            frag_path, frag_query = fragment.split("?", 1)
            kept_fq: list[tuple[str, str]] = []
            fq_changed = False
            for key, value in parse_qsl(frag_query, keep_blank_values=True):
                if _is_stripped_key(key) or _has_encoded_cred(value):
                    fq_changed = True
                    continue
                kept_fq.append((key, value))
            if fq_changed:
                new_fq = urlencode(kept_fq, doseq=True)
                fragment = f"{frag_path}?{new_fq}" if new_fq else frag_path
                changed = True
            if _has_encoded_cred(fragment):
                fragment = ""
                changed = True
        elif _has_encoded_cred(fragment):
            fragment = ""
            changed = True
    if not changed:
        return url
    return urlunsplit((split.scheme, netloc, split.path, query, fragment))


def parse(url: str, expander: Callable[[str], str] | None = None) -> UrlIdentity:
    """Parse submitted URL into ``UrlIdentity``."""
    submitted = extract_first_url(url)
    current = submitted
    resolved: str | None = None
    expansions = 0
    active_short_hosts = short_link_hosts()
    while True:
        split = urlsplit(current)
        scheme = split.scheme.lower()
        host = (split.hostname or "").lower()
        if scheme not in ("http", "https") or not host:
            raise IdentityError("URL scheme must be http(s) and host must be present")
        if host in active_short_hosts:
            if expander is None:
                raise ShortLinkUnresolved(current)
            if expansions >= _MAX_EXPANSIONS:
                raise IdentityError("short link expansion did not terminate (too many hops)")
            current = expander(current)
            resolved = current
            expansions += 1
            continue
        break
    detected = detect_platform(host)
    current = _strip_xsec_params(current)
    split = urlsplit(current)
    if detected == "youtube":
        identity = _parse_youtube(split)
    elif detected == "web":
        identity = _parse_web(split)
    else:
        plugin = get_platform_plugin(detected)
        if plugin is not None and plugin.parse_url is not None:
            parsed_plugin = plugin.parse_url(split)
            identity = parsed_plugin if parsed_plugin is not None else _parse_web(split)
        else:
            identity = _parse_web(split)
    route_basis = classify_fragment(split.fragment)
    return UrlIdentity(
        submitted_url=_strip_xsec_params(submitted),
        resolved_page_url=_strip_xsec_params(resolved) if resolved is not None else None,
        identity=identity,
        route_basis=route_basis,
        needs_review=(identity.platform == "web" and route_basis == ROUTE_FRAGMENT),
    )


def _segments(path: str) -> list[str]:
    return [segment for segment in path.split("/") if segment]


def _param_map(query: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, value in parse_qsl(query, keep_blank_values=True):
        out.setdefault(name, value)
    return out


def _parse_youtube(split: SplitResult) -> CanonicalIdentity:
    """YouTube: native_id=v; list/index in extra. Pure playlist -> native_id=list."""
    host = (split.hostname or "").lower()
    params = _param_map(split.query)
    segments = _segments(split.path)

    video_id: str | None = None
    if params.get("v"):
        video_id = params["v"]
    elif host == "youtu.be" and segments:
        video_id = segments[0]
    elif "shorts" in segments and segments.index("shorts") + 1 < len(segments):
        video_id = segments[segments.index("shorts") + 1]
    elif "embed" in segments and segments.index("embed") + 1 < len(segments):
        video_id = segments[segments.index("embed") + 1]
    elif "live" in segments and segments.index("live") + 1 < len(segments):
        video_id = segments[segments.index("live") + 1]

    if video_id:
        extra: dict[str, str] = {}
        if params.get("list"):
            extra["list"] = params["list"]
        if params.get("index"):
            extra["index"] = params["index"]
        return CanonicalIdentity("youtube", video_id, None, extra)
    if params.get("list"):
        return CanonicalIdentity("youtube", params["list"], None, {})
    raise IdentityError("youtube URL carries no video id (watch?v=/youtu.be/shorts) and no list")


def _canonical_netloc(split: SplitResult) -> str:
    host = split.hostname
    if not host:
        return split.netloc
    if ":" in host:
        host = f"[{host}]"
    try:
        port = split.port
    except ValueError:
        return split.netloc
    if port is None:
        return host
    default_port = 80 if split.scheme.lower() == "http" else 443
    return host if port == default_port else f"{host}:{port}"


_X_STATUS = re.compile(
    r"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com"
    r"/(?:(i/web)|([a-zA-Z0-9_]{1,15}))/status/([1-9][0-9]{0,19})"
    r"(?:/(?:photo|video)/[1-9][0-9]*)?/?(?:[?#].*)?"
)


def x_status_url(url: str) -> str | None:
    """Only a public status permalink has a post ID independent of its share query."""
    match = _X_STATUS.fullmatch(url)
    if not match:
        return None
    handle = "i" if match[1] else match[2].lower()
    return f"https://x.com/{handle}/status/{match[3]}"


def x_status_label(url: str) -> str | None:
    """A useful fallback for inaccessible posts without guessing their body or byline."""
    canonical = x_status_url(url)
    if not canonical:
        return None
    handle, post_id = canonical.removeprefix("https://x.com/").split("/status/")
    return f"@{handle} · 帖子 {post_id}"


def _parse_web(split: SplitResult) -> CanonicalIdentity:
    """Generic web page: canonicalized URL is native_id (with SPA route fragments preserved)."""
    kept = [
        (name, value)
        for name, value in parse_qsl(split.query, keep_blank_values=True)
        if not is_tracking_param(name)
    ]
    query = urlencode(kept) if kept else ""
    path = canonical_path(split.path or "/")
    fragment = ""
    if classify_fragment(split.fragment) == ROUTE_FRAGMENT:
        fragment = normalize_route_fragment(split.fragment)
    native_id = urlunsplit((split.scheme.lower(), _canonical_netloc(split), path, query, fragment))
    return CanonicalIdentity("web", x_status_url(native_id) or native_id, None, {})
