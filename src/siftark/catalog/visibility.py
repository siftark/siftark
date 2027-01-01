"""Centralized visibility predicate hiding zero-capture embedded video stubs."""

from __future__ import annotations

import re

from siftark.plugins import iter_platform_plugins

__all__ = ["VISIBLE_RESOURCE_SQL", "visible_where"]

_SAFE_PLATFORM_RE = re.compile(r"^[a-z0-9_]+$")
_VALID_ALIASES = frozenset({"r", "resources"})

#: Static OSS default predicate (no embedded-hidden platforms built in).
VISIBLE_RESOURCE_SQL = "1=1"


def visible_where(alias: str = "r") -> str:
    """Return a SQL predicate hiding zero-capture embedded stubs for opted-in plugin platforms."""
    if alias not in _VALID_ALIASES:
        raise ValueError(f"unsupported resources alias: {alias!r}")
    hidden = tuple(
        p.id
        for p in iter_platform_plugins()
        if p.hide_when_embedded and _SAFE_PLATFORM_RE.fullmatch(p.id)
    )
    if not hidden:
        return "1=1"
    in_clause = ", ".join(f"'{pid}'" for pid in hidden)
    return (
        f"NOT ({alias}.platform IN ({in_clause}) "
        f"AND EXISTS (SELECT 1 FROM relations e "
        f"WHERE e.src_resource_id = {alias}.resource_id AND e.type = 'embedded_in') "
        f"AND NOT EXISTS (SELECT 1 FROM captures c WHERE c.resource_id = {alias}.resource_id) "
        f"AND NOT EXISTS (SELECT 1 FROM user_notes un "
        f"WHERE un.resource_id = {alias}.resource_id AND un.kind = 'note'))"
    )
