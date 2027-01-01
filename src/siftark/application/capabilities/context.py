"""Shared caller, scope, and focus context for the unified capability layer."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

CallerKind = Literal["desktop", "desktop_human", "agent", "cli", "mcp"]


@dataclass(frozen=True)
class FocusRef:
    """Best-known object currently referenced by the user ("这个视频")."""

    resource_id: str | None = None
    capture_id: str | None = None
    job_id: str | None = None
    source: str = "unspecified"  # explicit|reader|session|recent_capture|candidate

    def to_dict(self) -> dict[str, str | None]:
        return {
            "resource_id": self.resource_id,
            "capture_id": self.capture_id,
            "job_id": self.job_id,
            "source": self.source,
        }


@dataclass(frozen=True)
class InteractionContext:
    """Execution context separating allowed scope from the focused object."""

    caller: CallerKind = "agent"
    scope_kind: str = "library"  # library|capture|topic
    capture_id: str | None = None
    topic_id: str | None = None
    session_id: str | None = None
    run_id: str | None = None
    focus: FocusRef | None = None
    include_notes: bool = False
    extra: dict[str, object] = field(default_factory=dict)

    @property
    def is_trusted_human(self) -> bool:
        """Only an explicit trusted desktop UI confirmation counts as human."""
        return self.caller == "desktop_human"
