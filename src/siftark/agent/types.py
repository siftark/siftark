"""Public, credential-free contracts for the embedded knowledge Agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

from siftark.export.public_text import (
    safe_excerpt as safe_excerpt,
)
from siftark.export.public_text import (
    safe_object as safe_object,
)
from siftark.export.public_text import (
    safe_text as safe_text,
)
from siftark.export.public_text import (
    sanitize_url_for_display as sanitize_url_for_display,
)
from siftark.export.public_text import (
    sanitize_urls_in_object as sanitize_urls_in_object,
)
from siftark.export.public_text import (
    sanitize_urls_in_text as sanitize_urls_in_text,
)
from siftark.export.public_text import (
    url_has_credentials as url_has_credentials,
)


@dataclass(frozen=True, slots=True)
class AgentSource:
    ref: str
    origin: Literal["library", "user_note", "web", "calculation", "x_vault"]
    title: str
    text: str
    resource_id: str | None = None
    capture_id: str | None = None
    doc_id: str | None = None
    ord: int | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    url: str | None = None
    # A merged reading source remains anchored at its first real doc_id. All
    # contributing IDs are retained for validation and later source navigation.
    doc_ids: tuple[str, ...] = ()
    # Text provenance is not a claim that the words were checked against media.
    # Adding this to the read source also gives the reviewer the same boundary.
    transcription_unverified: bool = False
    x_ref: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class AgentPoint:
    text: str
    source_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AgentResult:
    answer_md: str
    sources: tuple[AgentSource, ...] = ()
    overview: str = ""
    points: tuple[AgentPoint, ...] = ()
    takeaway: str = ""
    missing: tuple[str, ...] = ()
    history_json: str = ""
    model_calls: int = 0
    tool_calls: int = 0
    coverage: dict[str, Any] = field(default_factory=dict)


class AgentError(Exception):
    """A fixed public failure; raw SDK/HTTP/process exceptions never reach the UI."""

    def __init__(
        self,
        category: str,
        message: str,
        *,
        sources: tuple[AgentSource, ...] = (),
        model_calls: int = 0,
        tool_calls: int = 0,
        coverage: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.sources = sources
        self.model_calls = model_calls
        self.tool_calls = tool_calls
        self.coverage = coverage or {}


class AgentCancelled(AgentError):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__("cancelled", "已停止处理，已读资料和前文仍然保留。", **kwargs)


class DraftPoint(BaseModel):
    text: str = Field(min_length=1, max_length=1800)
    source_refs: list[str] = Field(default_factory=list, max_length=12)


class DraftAnswer(BaseModel):
    """The model supplies content; the runtime alone supplies sources and coverage."""

    answer_md: str = Field(min_length=1, max_length=14000)
    overview: str = Field(default="", max_length=2400)
    points: list[DraftPoint] = Field(default_factory=list, max_length=6)
    takeaway: str = Field(default="", max_length=2400)
    missing: list[str] = Field(default_factory=list, max_length=12)


class SemanticReview(BaseModel):
    valid: bool
    issues: list[str] = Field(default_factory=list, max_length=8)
