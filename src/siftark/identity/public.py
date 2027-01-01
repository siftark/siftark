"""Offline admission of public links. Every outbound request still crosses NetworkGuard."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from siftark.export.public_text import url_has_credentials
from siftark.policy.network import literal_is_internal

_UNSAFE = re.compile(r'[\x00-\x20\x7f\\<>"\u202a-\u202e\u2066-\u2069\s]')


def public_link(url: str) -> bool:
    if not 1 <= len(url) <= 4096 or _UNSAFE.search(url):
        return False
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.port == 0 or "@" in parts.netloc:
            return False
        host = (parts.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
        return bool(
            host
            and "." in host
            and "%" not in host
            and not host.endswith((".local", ".internal"))
            and not literal_is_internal(host)
            and not url_has_credentials(url)
        )
    except ValueError:
        return False
