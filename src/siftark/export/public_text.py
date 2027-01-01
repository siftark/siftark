"""Sanitize externally visible text, excerpts and public links at the boundary."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from siftark.export.redact import (
    _HOME_PATH_RE,
    _TILDE_PATH_RE,
    API_SECRET_RE,
    CREDENTIAL_ASSIGNMENT_RE,
    CREDENTIAL_HEADER_RE,
    EXPORT_CREDENTIAL_PATTERNS,
    LIBRARY_ROOT_PLACEHOLDER,
    _library_root_variants,
    all_credential_spans,
    basic_auth_spans,
    has_encoded_credentials,
    redact_string,
)
from siftark.objects.manifest import bounded_unquote_layers

_CREDENTIAL_ASSIGNMENT = CREDENTIAL_ASSIGNMENT_RE
_CREDENTIAL_HEADER = CREDENTIAL_HEADER_RE
_CREDENTIAL_QUERY_KEY = re.compile(
    r"(?:authorization|api[-_]?key|access[-_]?key|access[-_]?token|refresh[-_]?token|"
    r"xsec_token|token|cookie|sessdata|pass_ticket|__biz|chksm|session[-_]?id|apikey|"
    r"password|passwd|secret|private[-_]?key|signature|sig)",
    re.IGNORECASE,
)
_TEXT_URL_RE = re.compile(r"https?://(?:[^\s<>\"']|'(?=[A-Za-z0-9_~/%+-]))+", re.IGNORECASE)
_URL_DELIM_PAIRS: tuple[tuple[str, str], ...] = (
    ("(", ")"),
    ("[", "]"),
    ("{", "}"),
    ("（", "）"),
    ("【", "】"),
    ("「", "」"),
    ("《", "》"),
)


def _trim_url_match(raw: str) -> tuple[str, str]:
    """Keep balanced ASCII/fullwidth brackets in URLs while trimming enclosing wrappers."""
    suffix = ""
    while raw:
        last = raw[-1]
        trimmed = False
        for opener, closer in _URL_DELIM_PAIRS:
            if last == closer and raw.count(closer) > raw.count(opener):
                suffix = last + suffix
                raw = raw[:-1]
                trimmed = True
                break
        if not trimmed:
            break
    return raw, suffix


#: Conservative fast-reject precheck covering every trigger in redact.py,
#: manifest.py, _TEXT_URL_RE, tilde paths, and home paths.
_SAFE_EXCERPT_SUSPECT_RE = re.compile(
    r"[:=%~]|://|/(?:Users|home)/|set-cookie|bearer|basic|private key|"
    r"sk-|gh[pousr]_|AKIA|ASIA|AIza|xox|github_pat_|hf_|eyJ",
    re.IGNORECASE,
)


def _clean_url_match(match: re.Match[str]) -> str:
    raw, suffix = _trim_url_match(match.group(0))
    return (sanitize_url_for_display(raw) or "") + suffix


def _apply_path_redactions(text: str, library_root: str | Path | None = None) -> str:
    if not text:
        return ""
    if library_root is not None:
        for variant in _library_root_variants(library_root):
            if len(variant) > 1 and variant in text:
                text = text.replace(variant, LIBRARY_ROOT_PLACEHOLDER)
    if "~" in text:
        text = _TILDE_PATH_RE.sub(LIBRARY_ROOT_PLACEHOLDER, text)
    if "/Users/" in text or "/home/" in text:
        text = _HOME_PATH_RE.sub(LIBRARY_ROOT_PLACEHOLDER, text)
    return text


def _collect_url_secret_spans(
    value: str, begin: int, end: int
) -> tuple[list[tuple[int, int, str]], bool]:
    """Return ``(spans, had_deleted_url)`` for URL userinfo/query/fragment."""
    spans: list[tuple[int, int, str]] = []
    had_deleted_url = False
    for match in _TEXT_URL_RE.finditer(value):
        url_raw, _ = _trim_url_match(match.group(0))
        raw_start = match.start()
        raw_end = raw_start + len(url_raw)
        if raw_end <= begin or raw_start >= end:
            continue
        cleaned = sanitize_url_for_display(url_raw)
        if cleaned == url_raw:
            continue
        if cleaned is None:
            spans.append((max(begin, raw_start), min(end, raw_end), ""))
            had_deleted_url = True
            continue
        try:
            parsed = urlsplit(url_raw)
        except ValueError:
            spans.append((max(begin, raw_start), min(end, raw_end), ""))
            had_deleted_url = True
            continue
        if parsed.username or parsed.password:
            scheme_end = url_raw.find("://") + 3
            authority_stop = len(url_raw)
            for delim in ("/", "?", "#"):
                pos = url_raw.find(delim, scheme_end)
                if pos != -1 and pos < authority_stop:
                    authority_stop = pos
            at_idx = url_raw.rfind("@", scheme_end, authority_stop)
            if at_idx != -1:
                u_start = raw_start + scheme_end
                u_stop = raw_start + at_idx + 1
                if u_start < end and u_stop > begin:
                    spans.append((max(begin, u_start), min(end, u_stop), ""))
        q_positions = [pos for pos in (url_raw.find("?"), url_raw.find("#")) if pos != -1]
        if q_positions:
            q_start = raw_start + min(q_positions)
            if q_start < end and raw_end > begin:
                spans.append((max(begin, q_start), min(end, raw_end), ""))
    return spans, had_deleted_url


def _iter_url_secret_spans(value: str, begin: int, end: int) -> list[tuple[int, int, str]]:
    """Return ``(start, stop, replacement)`` spans for URL userinfo/query/fragment."""
    return _collect_url_secret_spans(value, begin, end)[0]


def sanitize_url_for_display(value: str | None) -> str | None:
    """Strip userinfo, query, and fragment when ``value`` is an HTTP(S) URL."""
    if not isinstance(value, str) or not value:
        return value
    lowered = value.lower()
    if not (lowered.startswith("http://") or lowered.startswith("https://")):
        return value
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return None
    port_part = f":{port}" if port is not None else ""
    return f"{parsed.scheme.lower()}://{host}{port_part}{parsed.path}"


def sanitize_urls_in_text(text: str | None, library_root: str | Path | None = None) -> str:
    """Strip userinfo, query, and fragment from URLs embedded in text, then redact credentials."""
    if not text:
        return ""
    cleaned = _TEXT_URL_RE.sub(_clean_url_match, str(text))
    return safe_text(cleaned, library_root)


def sanitize_urls_in_object(value: Any, library_root: str | Path | None = None) -> Any:
    if isinstance(value, str):
        return sanitize_urls_in_text(value, library_root)
    if isinstance(value, Mapping):
        return {
            sanitize_urls_in_object(key, library_root): sanitize_urls_in_object(item, library_root)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_urls_in_object(item, library_root) for item in value]
    return value


_API_SECRET = API_SECRET_RE
_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    _CREDENTIAL_HEADER,
    _CREDENTIAL_ASSIGNMENT,
    *EXPORT_CREDENTIAL_PATTERNS,
)


def contains_credentials(value: str) -> bool:
    """Check private import text without applying export-only path substitutions."""
    return (
        any(p.search(value) for p in _CREDENTIAL_PATTERNS)
        or bool(basic_auth_spans(value))
        or has_encoded_credentials(value)
    )


def safe_text(value: str, library_root: str | Path | None = None) -> str:
    """Redact all plaintext and percent-encoded credentials in one merged-span pass.

    Identifying all spans on the unmodified input before replacing prevents a sensitive
    first assignment (e.g. ``Cookie%3A session_id=...; extra=...``) from mutating the
    line and breaking outer encoded-header detection. Never reads actual credentials.
    """
    return redact_string(value, library_root)


def safe_excerpt(value: str, begin: int, end: int, library_root: str | Path | None = None) -> str:
    """Redact credential and signed-URL spans before a long document is split into reading units.

    A credential or URL query crossing a chunk boundary must not reappear in the
    next chunk merely because its prefix was in the previous chunk.
    """
    if not value:
        return ""
    if _SAFE_EXCERPT_SUSPECT_RE.search(value) is None:
        slice_text = value[begin:end]
        if library_root is not None:
            for variant in _library_root_variants(library_root):
                if len(variant) > 1 and variant in slice_text:
                    slice_text = slice_text.replace(variant, LIBRARY_ROOT_PLACEHOLDER)
        return slice_text
    cred_spans = [
        (max(begin, c_start), min(end, c_end), "<redacted>")
        for c_start, c_end in credential_spans(value)
        if c_start < end and c_end > begin
    ]
    url_spans, had_deleted_url = (
        _collect_url_secret_spans(value, begin, end) if "://" in value else ([], False)
    )
    if not cred_spans and not url_spans:
        joined = value[begin:end]
    else:
        spans = sorted((*cred_spans, *url_spans), key=lambda item: (item[0], -item[1]))
        pieces: list[str] = []
        cursor = begin
        for start, stop, repl in spans:
            if stop <= cursor:
                continue
            pieces.extend((value[cursor : max(cursor, start)], repl))
            cursor = stop
        pieces.append(value[cursor:end])
        joined = "".join(pieces)
    lo = max(0, min(begin, len(value)))
    hi = max(lo, min(end, len(value)))
    is_sliced = lo > 0 or hi < len(value)
    if had_deleted_url or (is_sliced and _SAFE_EXCERPT_SUSPECT_RE.search(joined) is not None):
        # A malformed URL deletion or chunk slice can expose a new credential
        # boundary (e.g. "SESSION_" | "TOKEN=..."). Re-run full sanitization on the
        # cut slice while keeping unsliced and suspect-free paths fast.
        return sanitize_urls_in_text(joined, library_root)
    if "://" in joined:
        joined = _TEXT_URL_RE.sub(_clean_url_match, joined)
    return _apply_path_redactions(joined, library_root)


def credential_spans(value: str) -> list[tuple[int, int]]:
    """Return merged ``(start, end)`` spans of credential headers/assignments/tokens."""
    return all_credential_spans(value, include_url_userinfo=False)


def secret_and_url_spans(value: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans of all credentials and HTTP(S) URLs in ``value``."""
    if not value:
        return []
    spans = credential_spans(value)
    for match in _TEXT_URL_RE.finditer(value):
        url_raw, _ = _trim_url_match(match.group(0))
        if url_raw:
            spans.append((match.start(), match.start() + len(url_raw)))
    spans.sort(key=lambda item: (item[0], -item[1]))
    return spans


def leading_cross_boundary_secret_end(prefix: str, text: str) -> int:
    """Return end index in ``text`` of any URL/credential spanning from ``prefix`` into ``text``."""
    if not prefix or not text:
        return 0
    combined = prefix + text
    boundary = len(prefix)
    end_bound = len(combined)
    max_stop = boundary
    for match in _TEXT_URL_RE.finditer(combined):
        url_raw, _ = _trim_url_match(match.group(0))
        raw_start = match.start()
        raw_end = raw_start + len(url_raw)
        if raw_start < boundary < raw_end:
            max_stop = max(max_stop, raw_end)
    for c_start, c_end in credential_spans(combined):
        if c_start < boundary < c_end:
            max_stop = max(max_stop, c_end)
    for start, stop, _repl in _iter_url_secret_spans(combined, boundary, end_bound):
        if start <= boundary < stop:
            max_stop = max(max_stop, stop)
    return max(0, min(len(text), max_stop - boundary))


def safe_object(value: Any, library_root: str | Path | None = None) -> Any:
    if isinstance(value, str):
        return safe_text(value, library_root)
    if isinstance(value, Mapping):
        return {
            safe_object(key, library_root): safe_object(item, library_root)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [safe_object(item, library_root) for item in value]
    return value


def url_has_credentials(value: str) -> bool:
    """Reject credentials before either presenting or requesting a public URL.

    Query keys, values, fragments, and nested percent-encoded redirect URLs are
    inspected across bounded unquote passes, while the original URL is never
    rewritten so normal percent-encoded public paths keep their meaning.
    """
    parsed = urlsplit(value)
    if parsed.username or parsed.password or safe_text(value) != value:
        return True
    for layer in bounded_unquote_layers(value):
        if safe_text(layer) != layer:
            return True
    for raw_key, raw_item in parse_qsl(parsed.query, keep_blank_values=True):
        keys = [raw_key, *bounded_unquote_layers(raw_key)]
        items = [raw_item, *bounded_unquote_layers(raw_item)]
        for key in keys:
            if _CREDENTIAL_QUERY_KEY.fullmatch(key.strip()):
                return True
        for item in items:
            if safe_text(item) != item:
                return True
        for key, item in zip(keys, items, strict=False):
            assignment = f"{key}={item}"
            if safe_text(assignment) != assignment:
                return True
    for decoded_fragment in bounded_unquote_layers(parsed.fragment):
        if safe_text(decoded_fragment) != decoded_fragment:
            return True
    return False
